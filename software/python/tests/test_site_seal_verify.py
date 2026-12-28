"""#1956 PR C: the Site Worker verifies a sealed Site by itself, at most 3 times.

A Site opens only on a SAFE_OFF proof of the adapter that drove it, durable
before the seal goes. Everything else leaves it sealed, with the exact reason.
Simulated adapters only; never touches Z2, FPGA or a DUT.
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import sys
import threading
from types import SimpleNamespace

import pytest

from pl.hil import fpga_image_guard as guard
from plasma_core import job_logging
from plasma_core.errors import PlasmaError
from plasma_server.package_actions import PackageActionRuntime

from . import test_ppu_stage_c3_site_worker as c3
from .ppu_control_plane_fixture import staged_control_plane
from .test_reservation_worker_proof import CLEAN, acquire, isolate, log, state
from .test_runtime_activation import _m3_b3_refused, _m3_manager, _m3_outcome

worker = c3.worker
pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux") or os.geteuid() == 0,
                                reason="Linux SO_PEERCRED, non-root")


class Adapter(c3.MockAdapter):
    def __init__(self):
        super().__init__()
        self.answer, self.verified = None, []
        self.running, self.leftover = False, []

    def _openocd_running(self):
        return self.running

    def revoke_leftover(self, site):
        self.leftover.append(site)

    def verify_safe_off(self, site, *, deadline):
        self.verified.append(site)
        if callable(self.answer):
            self.answer()
        elif self.answer is not None:
            raise self.answer
        return {"result": "SAFE_OFF_VERIFIED", "log_sha256": "a" * 64}


@pytest.fixture
def rig(tmp_path):
    rig = c3.Rig(tmp_path, Adapter())
    yield rig
    rig.close()


def seal(rig, code="unknown", restart=True):
    """An operation of the Worker's own adapter whose SAFE_OFF was not proven."""
    rig.adapter.behaviour = code
    child = rig.package(c3.PROBE2)
    session = rig.open(child)
    assert "OUTCOME_UNKNOWN_SITE_SEALED" in rig.go(child)[0]["error"]
    rig.client.close_session(session["session_id"])
    rig.adapter.behaviour = "pass"
    if restart:
        rig.restart()
    assert sealed(rig) == [2]


def sealed(rig):
    return rig.client.call("status")["sealed_sites"]


def verify(rig, site=2):
    return rig.client.call("verify_site", site=site)


def refused(rig, code, site=2):
    with pytest.raises(worker.SiteWorkerDenied) as caught:
        verify(rig, site)
    assert caught.value.code == code


def files(rig, kind=""):
    folder = rig.tmp / "recovery"
    return sorted(name for name in (os.listdir(folder) if folder.exists() else ()) if kind in name)


def probe(rig):
    child = rig.package(c3.PROBE2)
    session = rig.open(child)
    reply = rig.go(child)[0]
    rig.client.close_session(session["session_id"])
    return reply


UNKNOWN = worker.TransportUnknown("SAFE_OFF_NOT_VERIFIED")
DENIED = worker.TransportDenied("PS_OWNER_PL_IMAGE_NOT_LOADED")


@pytest.mark.parametrize("restart", [False, True])
def test_a_proof_opens_the_site_and_the_next_job_runs(rig, restart):
    seal(rig, restart=restart)
    assert verify(rig) == {"site": 2, "result": "SAFE_OFF_VERIFIED", "attempt": 1}
    assert sealed(rig) == [] and not (rig.seals / "site2.sealed").exists()
    [record] = files(rig, "-recovered")
    record = json.loads((rig.tmp / "recovery" / record).read_text())
    assert (record["operator"], record["checks"]["marker"]["site"]) == ("site-worker", 2)
    assert record["checks"]["marker"]["adapter"] == rig.adapter.name
    assert probe(rig)["ok"] is True
    rig.restart()
    assert sealed(rig) == []


def test_three_failures_are_a_stable_fault_across_restarts(rig):
    seal(rig)
    rig.adapter.answer = UNKNOWN
    for _ in range(3):
        refused(rig, "SAFE_OFF_NOT_VERIFIED")
        rig.restart()
    rig.adapter.answer = None  # it would pass now: nobody asks the hardware again
    before = files(rig)
    for _ in range(3):
        refused(rig, "SAFE_OFF_ATTEMPTS_USED:SAFE_OFF_NOT_VERIFIED")
    assert rig.adapter.verified == [2, 2, 2] and sealed(rig) == [2] and files(rig) == before


def test_a_new_seal_has_its_own_attempts(rig):
    seal(rig)
    rig.adapter.answer = UNKNOWN
    refused(rig, "SAFE_OFF_NOT_VERIFIED")
    refused(rig, "SAFE_OFF_NOT_VERIFIED")
    rig.adapter.answer = None
    assert verify(rig)["attempt"] == 3
    seal(rig)
    assert verify(rig)["attempt"] == 1


def test_a_verification_that_dies_counts(rig):
    seal(rig)

    def die():
        raise SystemExit  # no handler of the procedure runs
    rig.adapter.answer = die
    for _ in range(3):
        with pytest.raises((worker.SiteWorkerDenied, ValueError)):
            verify(rig)
        rig.restart()
    refused(rig, "SAFE_OFF_ATTEMPTS_USED:VERIFICATION_INTERRUPTED")
    assert rig.adapter.verified == [2, 2, 2] and sealed(rig) == [2]


def test_a_refusal_before_the_hardware_uses_no_attempt_and_leaves_no_file(rig):
    seal(rig)
    rig.adapter.answer = DENIED
    for _ in range(5):
        refused(rig, "PS_OWNER_PL_IMAGE_NOT_LOADED")
    assert files(rig) == [] and sealed(rig) == [2]
    rig.adapter.answer = None
    assert verify(rig)["attempt"] == 1


@pytest.mark.parametrize("case,code", [
    ("openocd", "SITE_OWNER_PRESENT"), ("record", "SITE_OWNER_PRESENT"),
    ("unreadable", "SEAL_ADAPTER_UNKNOWN"), ("gone", "SEAL_ADAPTER_UNKNOWN"),
    ("old-worker-seal", "SEAL_ADAPTER_UNKNOWN"), ("other-adapter", "SEAL_ADAPTER_UNKNOWN"),
    ("other-site", "SEAL_UNREADABLE"), ("not-ready", "ENGINE_NOT_READY"),
    ("no-verifier", "SAFE_OFF_VERIFY_NOT_SUPPORTED"), ("observer", "SITE_VERIFY_FAILED:OSError")])
def test_an_unproven_condition_keeps_the_seal_and_the_hardware_untouched(rig, monkeypatch, case, code):
    seal(rig)
    marker = rig.seals / "site2.sealed"
    content = json.loads(marker.read_text())
    if case == "openocd":
        rig.adapter.running = True
    elif case == "record":
        rig.adapter.startup = {2}
    elif case == "unreadable":
        marker.write_text("{")
    elif case == "gone":
        marker.unlink()
    elif case == "old-worker-seal":
        marker.write_text(json.dumps({k: v for k, v in content.items() if k != "adapter"}))
    elif case == "other-adapter":
        marker.write_text(json.dumps({**content, "adapter": "z2-iic"}))
    elif case == "other-site":
        marker.write_text(json.dumps({**content, "site": 1}))
    elif case == "not-ready":
        rig.adapter.not_ready = "MISSING"
    elif case == "no-verifier":
        rig.adapter.verify_safe_off = None
    else:
        monkeypatch.setattr(rig.adapter, "_openocd_running",
                            lambda: (_ for _ in ()).throw(OSError()))
    refused(rig, code)
    assert rig.adapter.verified == [] and sealed(rig) == [2]
    assert (rig.adapter.leftover == [2]) == (case == "record")


def test_only_a_sealed_supported_free_site_is_verified(rig):
    refused(rig, "SITE_NOT_SEALED")
    refused(rig, "SITE_NOT_SUPPORTED", site=9)
    child = rig.package(c3.PROBE2.replace("))\n", "), flush=True)\n") + "sys.stdin.read()\n")
    rig.adapter.behaviour = "unknown"
    session = rig.open(child)
    child.stdin.write("go\n"); child.stdin.flush()
    assert "SEALED" in child.stdout.readline()
    refused(rig, "SITE_OWNER_PRESENT")  # its Session is still open
    rig.client.close_session(session["session_id"])
    rig.reap(child)
    assert rig.adapter.verified == []
    assert verify(rig)["attempt"] == 1


def test_a_package_cannot_ask_for_a_verification(rig):
    seal(rig)
    child = rig.package("print(json.dumps(call({'op':'verify_site','site':2})))\n")
    assert rig.go(child) == [{"ok": False, "error": "CONTROL_PEER_DENIED"}]
    reply = rig.core.handle({"protocol": worker.PROTOCOL, "op": "verify_site", "site": 2},
                            (os.getpid(), os.getuid(), os.getgid()), role="transport")
    assert reply["error"] == "CONTROL_PEER_DENIED" and rig.adapter.verified == []


def test_the_site_stays_closed_and_the_other_one_usable_meanwhile(rig):
    seal(rig)
    entered, go, out = threading.Event(), threading.Event(), []

    def slow():
        entered.set()
        assert go.wait(20)
        rig.adapter.running = True  # Site 1's own OpenOCD: not an owner of Site 2
    rig.adapter.answer = slow
    thread = threading.Thread(target=lambda: out.append(verify(rig)))
    thread.start()
    assert entered.wait(20)
    refused(rig, "SITE_BUSY")
    assert sealed(rig) == [2] and (rig.seals / "site2.sealed").exists()
    child = rig.package("print(json.dumps(call({'op':'probe','site':1})))\n")
    with pytest.raises(worker.SiteWorkerDenied, match="SITE_SEALED"):
        rig.open(child, sites=(2,))
    rig.open(child, sites=(1,))
    assert rig.go(child)[0]["ok"] is True
    go.set()
    thread.join(20)
    assert out == [{"site": 2, "result": "SAFE_OFF_VERIFIED", "attempt": 1}] and sealed(rig) == []


@pytest.mark.parametrize("change", ["record", "marker"])
def test_a_change_during_the_verification_keeps_the_seal(rig, change):
    seal(rig)
    marker = rig.seals / "site2.sealed"

    def during():
        if change == "record":
            rig.adapter.startup = {2}
        else:
            marker.write_text(json.dumps({**json.loads(marker.read_text()), "epoch": "new"}))
    rig.adapter.answer = during
    with pytest.raises(worker.SiteWorkerDenied):
        verify(rig)
    assert sealed(rig) == [2] and marker.exists() and len(files(rig, "-denied")) == 1


def test_no_hardware_access_without_a_written_attempt(rig, monkeypatch):
    seal(rig)
    import ppu_site_recovery as recovery
    with monkeypatch.context() as patch:
        real = os.open
        patch.setattr(recovery.os, "open", lambda path, flags, *mode: real(path, flags, *mode)
                      if not flags & os.O_CREAT else (_ for _ in ()).throw(OSError(28, "full")))
        with pytest.raises(worker.SiteWorkerDenied):
            verify(rig)
    assert rig.adapter.verified == [] and sealed(rig) == [2]


@pytest.mark.parametrize("case", ["free", "never-locked", "locked", "openocd"])
def test_a_leftover_admission_is_revoked_only_if_nobody_can_use_it(tmp_path, case):
    adapter, calls, _ = c3.make_abi5(tmp_path, openocd=case == "openocd")
    adapter.reload_fence = tmp_path / "plasma-mmio.lock"
    path = tmp_path / "plasma-mmio.lock.site-2"
    owner = None
    if case != "never-locked":
        path.touch()
    if case == "locked":
        owner = os.open(path, os.O_RDONLY)
        fcntl.flock(owner, fcntl.LOCK_EX)
    allowed = case in ("free", "never-locked")
    assert adapter.revoke_leftover(2) is allowed
    assert calls["run"] == ([["revoke", "2"]] if allowed else [])
    if owner is not None:
        os.close(owner)


def test_the_adapter_reads_the_native_site_lock(tmp_path):
    adapter = c3.abi5.Abi5OpenocdAdapter(openocd_root=tmp_path, python=tmp_path, adapter_khz=1)
    assert f"{adapter.reload_fence}.site-2" == str(guard.site_lock_path(2))


# ------------------------------------------------- the Runtime asks, the Worker judges


def wire(manager, rig):
    for site in manager._site_configs.values():
        site.interface = "openocd"
    manager._site_worker_status_reader = lambda timeout_s: rig.client.call(
        "status", _socket_timeout_s=timeout_s)
    manager._site_worker_verifier = lambda site, timeout_s: rig.client.call(
        "verify_site", site=site, _socket_timeout_s=timeout_s)


def one_round(manager):
    manager.verify_sealed_sites()
    manager.settle_expired_reservation()


def test_a_worker_crash_during_a_job_ends_without_a_person(tmp_path):
    manager, _identity, _expected = isolate(tmp_path / "ppu")
    rig = c3.Rig(tmp_path, Adapter())
    try:
        rig.core._begin_operation_guard(2, type("S", (), {"adapter": rig.adapter}))
        rig.restart()  # the Worker died with its marker on disk
        wire(manager, rig)
        manager.settle_expired_reservation()
        assert state(manager) == "NONE" and sealed(rig) == [2]  # only that Site is closed
        before = manager.registry._jobs["job-bad"].result
        one_round(manager)
        assert state(manager) == "NONE" and sealed(rig) == []
        assert manager.registry._jobs["job-bad"].result == before
        assert manager.ppu_snapshot()["sealed_sites"] == {}
        assert "ppu_site_seal_verified" in log(manager)
        assert probe(rig)["ok"] is True
    finally:
        rig.close()


def test_an_evidence_ack_opens_nothing_and_a_verification_acknowledges_nothing(tmp_path):
    """#1987: custody of the evidence and safety of the Site are separate."""
    manager, _identity, expected = isolate(tmp_path / "ppu")
    rig = c3.Rig(tmp_path, Adapter())
    try:
        seal(rig)
        output, other = manager.output, "job-other"
        for job_id in ("job-bad", other):
            job = {"job_id": job_id, "site_id": 1, "operation": "programming", "state": "failed",
                   "job_binding": {"ppu_id": manager.config.ppu.id}}
            output.write_state(job_id, job)
            job_logging.atomic_write_json(output.root / job_id / "result.json", job)

        def seen():
            return (manager.resource_reservation_snapshot(), sealed(rig), _m3_b3_refused(manager),
                    manager._job_safe_off_proven("job-bad"), manager.registry.get("job-bad").result)
        before = seen()
        assert before[0]["state"] == "RECOVERY_REQUIRED" and before[1:4] == ([2], True, False)
        assert asyncio.run(manager.acknowledge_evidence(
            manager.config.ppu.id, 1, "job-bad", verified_outcome="FAIL", safe_off_verified=False,
            debug_evidence_sha256="a" * 64)) == "ACKNOWLEDGED"
        assert seen() == before
        with pytest.raises(PlasmaError, match="RECOVERY_REQUIRED"):
            acquire(manager, expected, "batch-2")
        wire(manager, rig)
        manager.settle_expired_reservation()  # the Worker's proof ends the isolation, not the ACK
        assert state(manager) == "NONE" and sealed(rig) == [2]
        one_round(manager)
        assert sealed(rig) == [] and output.measure_receipts().names == {other}
    finally:
        rig.close()


def test_an_evidence_ack_does_not_admit_the_next_job_of_an_unproven_site(tmp_path):
    manager, _identity, expected = _m3_manager(tmp_path)
    token = acquire(manager, expected)
    _m3_outcome(manager, "job-bad", "outcome_unknown")
    manager._site_jobs[1] = "job-bad"
    job = {"job_id": "job-bad", "site_id": 1, "operation": "programming", "state": "failed",
           "job_binding": {"ppu_id": manager.config.ppu.id}}
    manager.output.write_state("job-bad", job)
    job_logging.atomic_write_json(manager.output.root / "job-bad" / "result.json", job)
    with manager._execution_lock:
        reservation = manager._reservation_now()
        assert reservation["token"] == token
    for acknowledged in (False, True):
        if acknowledged:
            asyncio.run(manager.acknowledge_evidence(
                manager.config.ppu.id, 1, "job-bad", verified_outcome="FAIL",
                safe_off_verified=False, debug_evidence_sha256="a" * 64))
        with pytest.raises(PlasmaError, match="SAFE_OFF of its last Job is not proven"):
            manager._require_site_released(1, reservation)


def test_a_failed_verification_keeps_only_its_site_closed_with_its_reason(tmp_path):
    manager, _identity, _expected = isolate(tmp_path / "ppu")
    rig = c3.Rig(tmp_path, Adapter())
    try:
        seal(rig)
        wire(manager, rig)
        rig.adapter.answer = UNKNOWN
        for _ in range(6):
            one_round(manager)
        assert len(rig.adapter.verified) == 3 and state(manager) == "NONE" and sealed(rig) == [2]
        assert manager.ppu_snapshot()["sealed_sites"] == {
            "2": "SAFE_OFF_ATTEMPTS_USED:SAFE_OFF_NOT_VERIFIED"}
        assert log(manager).count("ppu_site_seal_kept") == 2  # once per reason, not per round
    finally:
        rig.close()


@pytest.mark.parametrize("busy", ["reservation", "lease", "quiesce", "old-worker", "unreachable"])
def test_the_runtime_asks_only_at_rest_and_an_error_changes_nothing(tmp_path, busy):
    manager, _identity, expected = (_m3_manager if busy == "reservation" else isolate)(tmp_path)
    asked = []
    manager._site_worker_status_reader = lambda _t: {**CLEAN, "sealed_sites": [2]}
    manager._site_worker_verifier = lambda site, _t: asked.append(site)
    if busy == "reservation":
        acquire(manager, expected)
    elif busy == "lease":
        manager._execution_lease = object()
    elif busy == "quiesce":
        manager._runtime_quiesce.acquire(30)
    elif busy == "old-worker":
        def old(site, _t):
            raise worker.SiteWorkerDenied("OPERATION_DENIED_ON_CONTROL_SOCKET")
        manager._site_worker_verifier = old
    else:
        manager._site_worker_status_reader = lambda _t: (_ for _ in ()).throw(OSError())
    manager.verify_sealed_sites()
    assert asked == []
    manager._execution_lease = None
    if busy == "old-worker":
        assert manager._site_faults == {2: "OPERATION_DENIED_ON_CONTROL_SOCKET"}
        one_round(manager)
        assert manager._site_faults == {2: "OPERATION_DENIED_ON_CONTROL_SOCKET"}


@pytest.mark.asyncio
async def test_the_existing_maintenance_round_does_it_at_runtime_start(tmp_path):
    manager, _identity, _expected = isolate(tmp_path / "ppu")
    rig = c3.Rig(tmp_path, Adapter())
    try:
        seal(rig)
        wire(manager, rig)
        await manager.start()
        for _ in range(100):
            if state(manager) == "NONE":
                break
            await asyncio.sleep(0.05)
        assert state(manager) == "NONE" and sealed(rig) == []
    finally:
        await manager.shutdown()
        rig.close()


def test_the_package_runtime_connects_the_worker(tmp_path):
    calls = []

    class Client:
        def call(self, op, **fields):
            calls.append((op, fields))
    manager = SimpleNamespace(_site_worker_status_reader=None, provider_interfaces={})
    PackageActionRuntime(manager, control_plane=staged_control_plane(), product_root=tmp_path,
                         state_root=tmp_path, owner_credential=None, spawner=None,
                         python_executable=tmp_path, site_worker=Client())
    manager._site_worker_verifier(2, 10.0)
    assert calls == [("verify_site", {"site": 2, "_socket_timeout_s": 10.0})]
