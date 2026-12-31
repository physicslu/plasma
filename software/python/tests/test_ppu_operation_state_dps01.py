"""DPS-01 Host-only acceptance: one PPU Operation State, atomic admission.

The Bootstrap side is the real Bootstrap service/Coordinator code; the Runtime
side is the real SiteManager behind the real Runtime control socket. Nothing
here touches Z2, SD card, FPGA or Site electrical state: those acceptance
items are NOT_RUN by design (T15/T17 physical parts).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from plasma_core.enums import JobState
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_server.site_manager import PPUExecutionLease

from . import ppu_operation_state
from .ppu_control_plane_fixture import control_plane_or_script
from .test_c3_rest_flash_cycle import worker as site_worker
from .test_runtime_activation import _m3_job, _m3_manager


def _load(name: str, file_name: str):
    spec = importlib.util.spec_from_file_location(name, control_plane_or_script(file_name))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


service = _load("dps01_bootstrap_service", "ppu-bootstrap-service.py")
coordinator = _load("dps01_bootstrap_deployment", "ppu-bootstrap-deployment.py")
controller = _load("dps01_ppu_controller", "ppu_controller.py")


def _bootstrap(tmp_path: Path, *, runtime_socket: Path | None = None, post=None):
    paths = service.ServicePaths(
        state_root=tmp_path / "state", seal_dir=tmp_path / "seals",
        reload_fence=tmp_path / "mmio.lock",
        runtime_control_socket=runtime_socket or tmp_path / "no-runtime.sock")
    server = object.__new__(service.BootstrapHTTPServer)
    server.bootstrap_paths = paths
    server.deployment_thread = None
    server.mutation_lock = threading.RLock()
    server.post_runner = post or ppu_operation_state.passing_post
    return server, paths


def _post(result="PASS", failed=()):
    return lambda: {"schema": "plasma.ppu.post.v1", "result": result, "failed": list(failed)}


@contextmanager
def _runtime(tmp_path: Path, gate: Path, sites=(1, 2)):
    """The real Runtime admission authority and control socket, on its own loop."""
    manager, identity, expected = _m3_manager(tmp_path, sites=sites)
    manager.operation_state_path = gate
    from plasma_server.runtime_control import RuntimeControlServer
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    control = RuntimeControlServer(manager, tmp_path / "rt.sock")
    run = lambda coro: asyncio.run_coroutine_threadsafe(coro, loop).result(10)  # noqa: E731
    run(manager.start())
    run(control.start())
    try:
        yield SimpleNamespace(manager=manager, identity=identity, expected=expected,
                              socket=tmp_path / "rt.sock", run=run, loop=loop)
    finally:
        run(control.close())
        run(manager.shutdown())
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)


def _acquire(rt, owner="batch-1"):
    return rt.manager.resource_reservation("acquire", owner_id=owner, expected=rt.expected)


def _release(rt, reservation, owner="batch-1"):
    return rt.manager.resource_reservation("release", owner_id=owner, token=reservation["token"])


# --- T01 / T02 / T12: BOOTING and POST -------------------------------------------

def test_t01_boot_post_pass_reaches_idle(tmp_path):
    server, paths = _bootstrap(tmp_path)
    server.monitor_stop.set()                  # rebuild only; no background loop
    server.start_operation_monitor()
    assert ppu_operation_state.state(paths) == "BOOTING"
    server.reconcile_operation_state()
    assert ppu_operation_state.state(paths) == "IDLE"


@pytest.mark.parametrize("post", [_post("FAIL", ["software_identity"]),
                                  lambda: (_ for _ in ()).throw(TimeoutError("post"))])
def test_t02_post_fail_or_crash_is_recovery(tmp_path, post):
    server, paths = _bootstrap(tmp_path, post=post)
    ppu_operation_state.publish(paths, "BOOTING")
    server.reconcile_operation_state()
    assert ppu_operation_state.state(paths) == "RECOVERY"


def test_t02_starting_services_wait_until_the_booting_timeout(tmp_path):
    server, paths = _bootstrap(tmp_path, post=_post("FAIL", ["service_readiness"]))
    ppu_operation_state.publish(paths, "BOOTING")
    server.reconcile_operation_state()
    assert ppu_operation_state.state(paths) == "BOOTING"        # still starting
    record = json.loads(paths.operation_state.read_text())
    record["since_epoch_s"] -= service.BOOTING_TIMEOUT_S + 1
    paths.operation_state.write_text(json.dumps(record))
    server.reconcile_operation_state()
    assert ppu_operation_state.state(paths) == "RECOVERY"       # POST TIMEOUT


def test_t02_scheduled_restart_cannot_hold_booting_forever(tmp_path, monkeypatch):
    server, paths = _bootstrap(tmp_path, post=_post("FAIL", ["software_identity"]))
    ppu_operation_state.publish(paths, "BOOTING")
    monkeypatch.setattr(service, "_restart_receipt", lambda _paths: {"state": "scheduled"})
    server.reconcile_operation_state()
    assert ppu_operation_state.state(paths) == "BOOTING"      # the restart re-enters BOOTING
    record = json.loads(paths.operation_state.read_text())
    record["since_epoch_s"] -= service.BOOTING_TIMEOUT_S + 1
    paths.operation_state.write_text(json.dumps(record))
    server.reconcile_operation_state()
    assert ppu_operation_state.state(paths) == "RECOVERY"


def test_t12_bootstrap_restart_rebuilds_state_from_evidence(tmp_path):
    server, paths = _bootstrap(tmp_path)
    server.monitor_stop.set()
    gate = coordinator.OperationGate(paths.operation_state)
    paths.operation_state.parent.mkdir(parents=True)
    # A DEPLOYMENT held by a process that no longer exists is not kept.
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    gate._write("DEPLOYMENT", reason="test", owner={
        "kind": "api", "id": "gone", "pid": dead.pid, "process_start": "1"})
    server.start_operation_monitor()
    assert ppu_operation_state.state(paths) == "BOOTING"
    # A live device-local repair keeps its DEPLOYMENT across a Bootstrap restart.
    owner = coordinator.operation_owner("local", "rescue", force=True)
    gate._write("DEPLOYMENT", reason="local", owner=owner)
    server.start_operation_monitor()
    assert ppu_operation_state.state(paths) == "DEPLOYMENT"
    # An unreadable gate is never IDLE for the Runtime.
    paths.operation_state.write_text("{")
    assert gate.state() == "BOOTING"


# --- T03 / T04 / T06 / T07 / T13 / T18: mutual exclusion with the real Runtime ----

def test_t03_t13_programming_holds_through_idle_gaps_and_returns_to_idle(tmp_path):
    server, paths = _bootstrap(tmp_path, runtime_socket=tmp_path / "rt.sock")
    ppu_operation_state.publish(paths)
    with _runtime(tmp_path, paths.operation_state) as rt:
        reservation = _acquire(rt)
        server.reconcile_operation_state()
        assert server.operation_status()["operation_state"] == "PROGRAMMING"
        # T13: no Job is running between two Jobs of the Batch - still not IDLE.
        assert rt.manager.execution_lease_snapshot()["active_job_count"] == 0
        with pytest.raises(service.OperationStateRefused) as refused:
            server.admit_operation()
        assert refused.value.code == "PROGRAMMING_ACTIVE"
        assert ppu_operation_state.state(paths) == "IDLE"   # refusal reverted the claim
        _release(rt, reservation)
        server.reconcile_operation_state()
        assert server.operation_status()["operation_state"] == "IDLE"


def test_t04_upload_during_programming_is_refused_before_any_effect(tmp_path):
    server, paths = _bootstrap(tmp_path, runtime_socket=tmp_path / "rt.sock")
    ppu_operation_state.publish(paths)
    with _runtime(tmp_path, paths.operation_state) as rt:
        _acquire(rt)
        with pytest.raises(service.OperationStateRefused) as refused:
            server.admit_operation(force=False)
        assert refused.value.code == "PROGRAMMING_ACTIVE"
        assert not paths.uploads_root.exists() or not any(paths.uploads_root.iterdir())


def test_t06_programming_during_deployment_is_refused(tmp_path):
    server, paths = _bootstrap(tmp_path, runtime_socket=tmp_path / "rt.sock")
    ppu_operation_state.publish(paths)
    with _runtime(tmp_path, paths.operation_state) as rt:
        owner = server.admit_operation()
        assert ppu_operation_state.state(paths) == "DEPLOYMENT"
        with pytest.raises(PlasmaError) as busy:
            _acquire(rt)
        assert busy.value.code is ErrorCode.PPU_BUSY
        assert busy.value.context["operation_state"] == "DEPLOYMENT"
        server.operation_gate.release(owner["id"])
        assert _acquire(rt)["state"] == "ACTIVE"


def test_t07_simultaneous_programming_and_deployment_admit_exactly_one(tmp_path):
    server, paths = _bootstrap(tmp_path, runtime_socket=tmp_path / "rt.sock")
    ppu_operation_state.publish(paths)
    outcomes = {"both": 0, "deployment": 0, "programming": 0, "neither": 0}
    with _runtime(tmp_path, paths.operation_state) as rt:
        for _ in range(60):
            start, results = threading.Barrier(2), {}

            def deploy():
                start.wait()
                try:
                    results["deployment"] = server.admit_operation()
                except service.OperationStateRefused:
                    results["deployment"] = None

            def program():
                start.wait()
                try:
                    results["programming"] = _acquire(rt)
                except PlasmaError:
                    results["programming"] = None

            threads = [threading.Thread(target=deploy), threading.Thread(target=program)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            won = (results["deployment"] is not None, results["programming"] is not None)
            outcomes[{(True, True): "both", (True, False): "deployment",
                      (False, True): "programming", (False, False): "neither"}[won]] += 1
            if results["deployment"] is not None:
                server.operation_gate.release(results["deployment"]["id"])
            if results["programming"] is not None:
                _release(rt, results["programming"])
            assert ppu_operation_state.state(paths) == "IDLE"
    assert outcomes["both"] == 0, outcomes
    assert outcomes["deployment"] + outcomes["programming"] + outcomes["neither"] == 60


def test_t18_all_sites_of_one_reservation_still_run_in_parallel(tmp_path):
    paths = SimpleNamespace(operation_state=ppu_operation_state.publish(tmp_path / "gate"))
    with _runtime(tmp_path, paths.operation_state, sites=tuple(range(1, 9))) as rt:
        token = _acquire(rt)["token"]

        async def batch():
            futures = [rt.manager.enqueue(_m3_job(rt.identity, site, token=token))
                       for site in range(1, 9)]
            assert rt.manager.execution_lease_snapshot()["active_job_count"] == 8
            return await asyncio.gather(*futures)

        results = rt.run(batch())
        assert {result.state.value for result in results} == {"success"}


# --- T05 / T08 / T14: deployment lifecycle, interruption and bounded ownership ----

def test_t05_normal_deployment_deployment_booting_idle(tmp_path):
    from .test_ppu_single_deployment_entry_gate1 import (
        _active_runtime_journal, _host_only_server, _submit_host_only_runtime, bootstrap)
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap")
    seen = []

    def runner(paths, upload_id, request):
        seen.append(ppu_operation_state.state(paths))
        _active_runtime_journal(paths, api_id=request["api_transaction_id"])
        return {"result": "PASS", "kit_release_id": "0.4.0-abcdef123456"}

    server = _host_only_server(paths, runner)
    _initial, completed = _submit_host_only_runtime(server, paths)
    assert seen == ["DEPLOYMENT"] and completed["state"] == "succeeded"
    assert ppu_operation_state.state(paths) == "IDLE"       # via BOOTING + POST PASS


def test_t05_post_after_success_judges_the_finished_record_not_the_in_flight_journal(tmp_path):
    """A succeeded deployment re-POSTs before its terminal record is published:
    the Journal check must see that record, or every success ends in RECOVERY."""
    server, paths = _bootstrap(tmp_path)
    server.post_runner = None
    judged = []

    def post(finished=None):
        judged.append(finished)
        state = (finished or {}).get("state", "running")
        return {"result": "PASS" if state == "succeeded" else "FAIL",
                "failed": [] if state == "succeeded" else ["deployment_journal"]}

    server.power_on_self_test = post
    ppu_operation_state.publish(paths)
    owner = server.admit_operation()
    server._finish_deployment({"state": "succeeded"}, owner["id"])
    assert judged == [{"state": "succeeded"}]
    assert ppu_operation_state.state(paths) == "IDLE"


def test_t08_interrupted_deployment_is_recovery_then_recoverable(tmp_path):
    server, paths = _bootstrap(tmp_path)
    ppu_operation_state.publish(paths)
    owner = server.admit_operation()
    crashed = threading.Event()

    def worker():
        crashed.set()
        raise RuntimeError("process crash inside the transaction")

    server._start_worker(worker, owner["id"], "a" * 32)
    server.deployment_thread.join(5)
    assert crashed.is_set() and ppu_operation_state.state(paths) == "RECOVERY"
    server._last_recovery_post = 0.0
    server.reconcile_operation_state()                     # automatic recovery: POST PASS
    assert ppu_operation_state.state(paths) == "IDLE"


def test_t14_bounded_ownership_never_permanently_locks(tmp_path):
    server, paths = _bootstrap(tmp_path)
    ppu_operation_state.publish(paths)
    owner = server.admit_operation(upload_id="a" * 32)
    record = json.loads(paths.operation_state.read_text())
    record["progress_epoch_s"] -= service.DEPLOYMENT_IDLE_EXPIRY_S + 1
    paths.operation_state.write_text(json.dumps(record))
    server.reconcile_operation_state()
    # Nothing executed: expiry rechecks the PPU (BOOTING + POST) instead of trusting it.
    assert ppu_operation_state.state(paths) == "BOOTING"
    server.reconcile_operation_state()
    assert ppu_operation_state.state(paths) == "IDLE"
    assert server.operation_gate.release(owner["id"]) is None   # stale owner changes nothing


@pytest.mark.parametrize("runtime_state", ["UNKNOWN", "RECOVERY_REQUIRED"])
def test_t14_unknown_or_unresolved_runtime_never_bypasses_admission(tmp_path, monkeypatch, runtime_state):
    server, paths = _bootstrap(tmp_path)
    ppu_operation_state.publish(paths)
    monkeypatch.setattr(server.operations, "runtime_admission",
                        lambda _socket: {"state": runtime_state})
    with pytest.raises(service.OperationStateRefused) as refused:
        server.admit_operation()
    assert refused.value.code == "RUNTIME_ADMISSION_" + runtime_state
    assert ppu_operation_state.state(paths) == "IDLE"
    server.reconcile_operation_state()                     # IDLE that cannot be observed
    assert ppu_operation_state.state(paths) == "RECOVERY"
    with pytest.raises(service.OperationStateRefused):     # even Force needs a safe Runtime
        server.admit_operation(force=True)


# --- T09 / T11 / T16: Force Deployment and authorization ---------------------------

def test_t09_t11_force_deployment_from_recovery_with_runtime_and_gateway_down(tmp_path):
    post = _post("FAIL", ["runtime_admission", "service_readiness"])
    server, paths = _bootstrap(tmp_path, post=post)        # no Runtime, no Gateway
    ppu_operation_state.publish(paths, "BOOTING")
    record = json.loads(paths.operation_state.read_text())
    record["since_epoch_s"] -= service.BOOTING_TIMEOUT_S + 1
    paths.operation_state.write_text(json.dumps(record))
    server.reconcile_operation_state()
    assert ppu_operation_state.state(paths) == "RECOVERY"
    with pytest.raises(service.OperationStateRefused) as normal:
        server.admit_operation()
    assert normal.value.code == "OPERATION_STATE_RECOVERY"
    owner = server.admit_operation(force=True)
    assert owner["force"] is True and ppu_operation_state.state(paths) == "DEPLOYMENT"
    # Force is not admitted from IDLE: it is a repair, not a second path.
    server.operation_gate.release(owner["id"])
    ppu_operation_state.publish(paths)
    with pytest.raises(service.OperationStateRefused):
        server.admit_operation(force=True)


def test_t16_force_is_a_named_recovery_action_not_open_writes():
    assert "runtime.force_deploy" in controller.RECOVERY_ACTIONS
    assert "runtime.deploy" not in controller.RECOVERY_ACTIONS
    assert "deployment.start" not in controller.RECOVERY_ACTIONS


# --- T15 / T17 / T19 ---------------------------------------------------------------

def test_t15_local_rescue_claims_the_same_gate_without_any_plasma_service(tmp_path):
    gate = coordinator.OperationGate(tmp_path / "operation-state.json")
    gate._write("RECOVERY", reason="POST FAIL")
    owner = coordinator.operation_owner("local", "rescue")
    claimed = gate.claim_deployment(owner, runtime_control_socket=tmp_path / "absent.sock",
                                    local=True)
    assert claimed["owner"]["force"] is True and gate.state() == "DEPLOYMENT"
    # A second engineer cannot take it while the first process lives.
    with pytest.raises(coordinator.OperationRefused):
        gate.claim_deployment(coordinator.operation_owner("local", "second"),
                              runtime_control_socket=tmp_path / "absent.sock", local=True)
    # A dead holder (crashed rescue) never locks out the next one.
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    gate._write("DEPLOYMENT", reason="crashed", owner={"kind": "local", "id": "x",
                                                       "pid": dead.pid, "process_start": "1"})
    assert gate.claim_deployment(coordinator.operation_owner("local", "next"),
                                 runtime_control_socket=tmp_path / "absent.sock",
                                 local=True)["operation_state"] == "DEPLOYMENT"
    # Physical SSH, SD card and electrical rescue: NOT_RUN (Host-only).


@pytest.mark.parametrize("content", ["{", '{"site": 1, "code": "OPERATION_IN_PROGRESS"}'])
def test_t17_a_sealed_site_does_not_stop_the_ppu_and_is_never_cleared(fenced, tmp_path, monkeypatch, content):
    """#1956 PR E: the Site Worker refuses that Site; monitor and POST judge shared hardware only."""
    paths = fenced.paths
    paths.seal_dir.mkdir()
    seal = paths.seal_dir / "site1.sealed"
    seal.write_text(content)
    fenced.blockers.clear()
    assert fenced.retry()[0] == "IDLE"                      # the real POST passes
    (tmp_path / "rt").mkdir(mode=0o700)      # the control socket's directory must be trusted
    with _runtime(tmp_path / "rt", paths.operation_state) as rt:
        monkeypatch.setattr(fenced.server.operations, "runtime_admission",
                            lambda _socket: coordinator.runtime_admission(rt.socket))
        reservation = _acquire(rt)
        for _ in range(3):
            fenced.server.reconcile_operation_state()       # monitor, from IDLE
        assert fenced.server.operation_status()["operation_state"] == "PROGRAMMING"
        _release(rt, reservation)
    assert fenced.server._safety_probe().seals() == [1]     # a controller takeover still sees it
    assert seal.read_text() == content


@pytest.mark.parametrize("state", ["DOWN", "UNKNOWN", "RECOVERY_REQUIRED"])
def test_a_runtime_that_proves_nothing_still_stops_the_ppu(tmp_path, state):
    server, paths = _bootstrap(tmp_path)
    ppu_operation_state.publish(paths)
    server._runtime_admission = lambda: {"state": state}
    server.reconcile_operation_state()
    assert ppu_operation_state.state(paths) == "RECOVERY"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_an_unreadable_seal_directory_still_stops_the_ppu(fenced, monkeypatch):
    fenced.unpatch()
    fenced.paths.seal_dir.mkdir(mode=0)
    try:
        assert fenced.retry()[0] == "RECOVERY"
        assert "SITE_SEAL_STATE_UNKNOWN" in fenced.server.last_post["checks"][-1]["detail"]["blockers"]
    finally:
        fenced.paths.seal_dir.chmod(0o700)


@pytest.fixture
def fenced(tmp_path, monkeypatch):
    """RECOVERY behind the real POST: one shared hardware blocker, everything else healthy."""
    server, paths = _bootstrap(tmp_path)
    server.post_runner, server.server_address = None, ("127.0.0.1", 9)
    server.controller_module = controller
    server.engine = SimpleNamespace(public_status=lambda _clock: {"controller_state": "NORMAL"})
    monkeypatch.setattr(server.operations, "runtime_admission", lambda _socket: {"state": "IDLE"})
    monkeypatch.setattr(service, "_readiness_module", lambda: SimpleNamespace(
        check=lambda *_a, **_k: {"g13": "PASS"}))
    blockers, real = ["FPGA_RELOAD_FENCE_UNKNOWN"], controller.PPUSafetyProbe.extra_blockers
    monkeypatch.setattr(controller.PPUSafetyProbe, "extra_blockers", lambda _self: list(blockers))
    release = {"id": "runtime-release", "installed": True, "integrity": "VERIFIED"}
    inventories = []
    monkeypatch.setattr(service, "_platform_inventory", lambda *_a: inventories.append(1) or {
        "components": [dict(release)]})
    ppu_operation_state.publish(paths, "RECOVERY")

    def retry(times=1):
        for _ in range(times):
            server._last_recovery_post = 0.0
            server.reconcile_operation_state()
        return ppu_operation_state.state(paths), len(inventories)

    return SimpleNamespace(server=server, paths=paths, blockers=blockers, retry=retry, release=release,
                           unpatch=lambda: monkeypatch.setattr(
                               controller.PPUSafetyProbe, "extra_blockers", real))


def test_unchanged_recovery_repeats_no_inventory_and_still_recovers_by_itself(fenced):
    assert fenced.retry(5) == ("RECOVERY", 1)
    assert fenced.server.last_post["failed"] == ["site_safety"]
    fenced.blockers.clear()
    assert fenced.retry() == ("IDLE", 2)                   # PASS only from a full POST


def test_a_changed_recovery_observation_is_judged_again(fenced, monkeypatch):
    fenced.retry(2)
    fenced.blockers.append("SITE_SEAL_STATE_UNKNOWN")
    assert fenced.retry(2) == ("RECOVERY", 2)
    assert fenced.server.last_post["checks"][-1]["detail"]["blockers"] == fenced.blockers
    monkeypatch.setattr(fenced.server.operations, "runtime_admission",
                        lambda _socket: {"state": "RECOVERY_REQUIRED"})
    assert fenced.retry(2) == ("RECOVERY", 3)
    ppu_operation_state.publish(fenced.paths, "RECOVERY")  # a new RECOVERY, same reason
    assert fenced.retry(2) == ("RECOVERY", 4)


def test_a_failure_only_the_inventory_can_see_is_always_rechecked(fenced):
    fenced.blockers.clear()
    fenced.release["integrity"] = "FAILED"
    assert fenced.retry(3) == ("RECOVERY", 3)
    fenced.release["integrity"] = "VERIFIED"
    assert fenced.retry() == ("IDLE", 4)


def test_a_crashed_recheck_is_never_kept_as_the_result(fenced, monkeypatch):
    fenced.retry(2)
    with monkeypatch.context() as broken:
        broken.setattr(controller.PPUSafetyProbe, "extra_blockers", lambda _self: 1 / 0)
        assert fenced.retry() == ("RECOVERY", 1)
    assert fenced.server.last_post["failed"] == ["post_execution"]
    assert fenced.retry() == ("RECOVERY", 2)
    assert fenced.server.last_post["failed"] == ["site_safety"]


@pytest.fixture
def booting(fenced, monkeypatch):
    """BOOTING behind the real POST: healthy content, services still starting."""
    fenced.blockers.clear()
    fenced.up = []

    def check(*_a, **_k):
        if not fenced.up:
            raise RuntimeError("starting")
        return {"g13": "PASS"}
    monkeypatch.setattr(service, "_readiness_module", lambda: SimpleNamespace(check=check))
    monkeypatch.setattr(fenced.server.operations, "runtime_admission",
                        lambda _socket: {"state": "IDLE" if fenced.up else "UNKNOWN"})
    ppu_operation_state.publish(fenced.paths, "BOOTING")
    return fenced


def test_booting_fails_first_then_recovers_and_leaves_only_by_a_full_post(booting):
    assert booting.retry(10) == ("BOOTING", 1)             # the same failure is kept
    assert set(booting.server.last_post["failed"]) <= service.POST_STARTING_CHECKS
    booting.up.append(1)
    assert booting.retry() == ("IDLE", 2)                  # released by a full POST
    post = booting.server.last_post
    assert post["result"] == "PASS"
    assert {"software_identity", "control_plane_integrity", "programming_engine",
            "site_safety", "service_readiness"} <= {item["check"] for item in post["checks"]}


def test_content_damaged_while_booting_waits_is_refused_by_the_release_post(booting):
    assert booting.retry(3) == ("BOOTING", 1)
    booting.release["integrity"] = "FAILED"
    booting.up.append(1)
    assert booting.retry() == ("RECOVERY", 2)
    booting.release["integrity"] = "VERIFIED"
    assert booting.retry() == ("IDLE", 3)


def test_damaged_content_is_recovery_at_once_even_while_services_start(booting):
    booting.release["integrity"] = "FAILED"
    assert booting.retry() == ("RECOVERY", 1)


def test_a_changed_booting_failure_is_judged_again(booting):
    assert booting.retry(2) == ("BOOTING", 1)
    booting.blockers.append("SITE_SEAL_STATE_UNKNOWN")
    assert booting.retry() == ("RECOVERY", 2)
    assert "site_safety" in booting.server.last_post["failed"]


def test_booting_that_never_starts_still_ends_in_recovery_and_can_recover(booting):
    booting.retry(3)
    record = json.loads(booting.paths.operation_state.read_text())
    record["since_epoch_s"] -= service.BOOTING_TIMEOUT_S + 1
    booting.paths.operation_state.write_text(json.dumps(record))
    assert booting.retry()[0] == "RECOVERY"
    booting.up.append(1)
    before = booting.retry(0)[1]
    assert booting.retry() == ("IDLE", before + 1)


def test_t19_each_ppu_has_its_own_state_and_failure(tmp_path):
    a, paths_a = _bootstrap(tmp_path / "a")
    b, paths_b = _bootstrap(tmp_path / "b")
    ppu_operation_state.publish(paths_a)
    ppu_operation_state.publish(paths_b)
    held = a.admit_operation()
    assert ppu_operation_state.state(paths_a) == "DEPLOYMENT"
    assert b.admit_operation()["id"] != held["id"]
    b._finish_deployment({"state": "failed"}, b.operation_gate.read()["owner"]["id"])
    assert ppu_operation_state.state(paths_b) == "RECOVERY"
    assert ppu_operation_state.state(paths_a) == "DEPLOYMENT"


def test_dps02_stale_post_queued_behind_a_transition_is_neither_run_nor_published(tmp_path):
    """Physical DPS-02 D5: a monitor POST (expect BOOTING) queued behind the
    deployment's own POST read the in-flight Journal, its transition was refused,
    yet it overwrote last_post: status showed IDLE "POST PASS" with a FAIL POST."""
    server, paths = _bootstrap(tmp_path)
    ppu_operation_state.publish(paths, "BOOTING")
    server.reconcile_operation_state()
    assert ppu_operation_state.state(paths) == "IDLE"
    published = server.last_post
    assert published["result"] == "PASS"
    stale = []
    server.post_runner = lambda: stale.append(1) or {"result": "FAIL", "failed": ["deployment_journal"]}
    assert server.run_post_transition(expect="BOOTING", starting=True) is None
    assert stale == [] and server.last_post is published
    assert ppu_operation_state.state(paths) == "IDLE"
    # The same POST for the current state still runs and is published.
    ppu_operation_state.publish(paths, "BOOTING")
    server.run_post_transition(expect="BOOTING")
    assert stale == [1] and server.last_post["failed"] == ["deployment_journal"]
    assert ppu_operation_state.state(paths) == "RECOVERY"


def test_f2_monitor_post_ahead_of_the_finished_deployment_is_not_recovery(fenced):
    """#2024 F2: the monitor saw BOOTING before the deployment ran its own POST and
    published its record. It read the in-flight copy and put a healthy PPU into
    RECOVERY, so the Batch that had just activated its Resources was refused."""
    server, paths, gate = fenced.server, fenced.paths, fenced.server.operation_gate
    fenced.blockers.clear()
    ppu_operation_state.publish(paths)
    owner = coordinator.operation_owner("api", "deployment-1")
    gate.claim_deployment(owner, runtime_control_socket=None)
    record = {"schema_version": 1, "transaction_id": "a" * 32, "upload_id": "b" * 32, "state": "running"}
    service._atomic_json(paths.deployment_record, record)
    seen, real = [], gate.transition

    def transition(state, **kwargs):
        done = real(state, **kwargs)
        if state == "BOOTING":                             # the monitor's turn, exactly here
            monitor = threading.Thread(target=server.reconcile_operation_state)
            monitor.start()
            monitor.join(10)
            seen.append(ppu_operation_state.state(paths))
        return done

    gate.transition = transition
    server.deployment_thread = threading.Thread(
        target=server._finish_deployment, args=({**record, "state": "succeeded"}, "deployment-1"))
    server.deployment_thread.start()
    server.deployment_thread.join(20)
    assert seen == ["BOOTING"]                             # not decided by the monitor
    assert ppu_operation_state.state(paths) == "IDLE"
    assert server.last_post["result"] == "PASS"
    # Without a live worker the monitor decides again, and an unfinished record still fails.
    service._atomic_json(paths.deployment_record, record)
    gate.transition = real
    ppu_operation_state.publish(paths, "BOOTING")
    server.reconcile_operation_state()
    assert ppu_operation_state.state(paths) == "RECOVERY"
    assert server.last_post["failed"] == ["deployment_journal"]
