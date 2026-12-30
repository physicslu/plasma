"""One Batch per FPGA-bearing Bundle, through both real sides of the wire.

Real Manager Batch + ManagerBootstrapCoordinator -> HTTP -> real Bootstrap
service -> real Deployment Coordinator -> real Root bundle-load (in the
hardware-free ``root_sandbox``). Only the Runtime Gateway, the quiesce lease
and the FPGA Manager write are test doubles. The Manager and the PPU were once
tested only against fakes of each other, and disagreed about this very path.
"""
from __future__ import annotations

import base64
import json
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from pl.hil import fpga_image_root
from plasma_manager import bootstrap as manager_bootstrap
from plasma_manager.programming import BundleProgrammingWorkflow
from plasma_manager.programming_batch import ProgrammingBatchCoordinator
from plasma_manager.server import PPUOperationGate
from plasma_opf import bundle_v3

from . import ppu_operation_state
from .ppu_controller_fixture import seed_controller
from .test_bundle_programming_workflow import (
    EXTRA_RESOURCES, ICPN, ROUTES, custom_fpga_bundle, image,
)
from .test_ppu_b3_fpga_load_gate1 import engine, root_sandbox
from .test_ppu_b3_z2_install_gate1 import make_coordinator
from .test_ppu_bootstrap_request_auth import TOKEN, _manager, bootstrap, service
from .test_programming_batch_targets import MultiplexGateway, Registry

BOOT = "11111111-2222-3333-4444-555555555555"
FULL = ["erase", "program", "verify"]
FIRMWARE = {"A": image(), "B": bytes([image()[0] ^ 1]) + image()[1:]}
FIRMWARE.update(C=FIRMWARE["B"], D=FIRMWARE["A"], P=FIRMWARE["A"])


class Ppu:
    """One host-only PPU and the Manager driving it over HTTP."""

    def __init__(self, tmp_path: Path, bundles, raw_images):
        self.tmp, self.bundles = tmp_path, bundles
        self.root_state = tmp_path / "root-state.json"
        self.loads: list[str] = []
        self.jobs: list[tuple[str, str]] = []
        self.firmware: list[bytes] = []
        self.busy = False
        self.root_result = None        # overrides the Root's answer
        co = self.co = make_coordinator(tmp_path)
        co._site_engine = lambda: SimpleNamespace(selected_identity=lambda **_: {
            "selection": "READY", "driver_abi": 5, "adapter_driver": "plasma_swd"})
        co.quiescence_lease = self.lease
        co.root_bundle_loader = self.root_load
        (tmp_path / "boot").write_text(BOOT + "\n")
        target, policy = tmp_path / "target.json", tmp_path / "policy.json"
        self.target = dict(bundle_v3.load_route(
            ROUTES / "z2-site2-stm32f103c8t6-operations.json").target)
        target.write_text(json.dumps(self.target))
        policy.write_text(json.dumps({
            "schema": "plasma.ppu.b3-install-policy.v2", "mode": "development",
            "modes": ["activate", "stage_only"], "actions": ["install", "verify"]}))
        machine_id = tmp_path / "machine-id"
        machine_id.write_text("0123456789abcdef0123456789abcdef\n")
        for path in (target, policy):
            path.chmod(0o600)
        self.policy = policy
        self.paths = service.ServicePaths(
            product_root=co.paths.product_root, state_root=co.paths.bootstrap_state_root,
            machine_id_path=machine_id, package_target_file=target,
            bundle_install_policy=policy)
        seed_controller(self.paths.state_root, TOKEN)
        ppu_operation_state.publish(self.paths)
        self.server = service.BootstrapHTTPServer(
            ("127.0.0.1", 0), paths=self.paths, base_module=bootstrap)
        ppu_operation_state.idle(self.server)
        self.server.bundle_install_runner = self.install
        self.server.fpga_resolve_runner = self.resolve
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        store, self.manager = _manager(tmp_path, self.server.server_port, timeout_s=20.0)
        store.set("z2", self.server.device_id(), TOKEN, generation=1)
        status = self.manager.status

        def with_runtime(alias):          # no Runtime release is installed here
            answer = status(alias)
            answer["bootstrap"]["runtime"] = {"state": "runtime_active"}
            return answer

        self.manager.status = with_runtime
        by_archive = {b.archive_sha256: b.resource_set_sha256 for b in bundles.values()}

        class Gateway(MultiplexGateway):
            def relay(gateway, method, path, **kwargs):
                if method == "POST" and path == "/api/jobs":
                    command = json.loads(kwargs["body"])
                    self.jobs.extend([(self.active(), self.loaded())] * len(command["jobs"]))
                    self.firmware.append(base64.b64decode(command["asset_base64"]))
                return super().relay(method, path, **kwargs)

        view = type("ActiveSet", (), {"active_sha": property(lambda _self: self.active())})()
        self.gateway = Gateway(image=raw_images, coordinator=view,
                               resource_for=lambda active: by_archive[active])
        workflow = self.workflow = BundleProgrammingWorkflow(
            coordinator=self.manager, registry=Registry({"z2": "http://127.0.0.1:18080"}),
            gateway_client_factory=lambda _endpoint, _timeout: self.gateway,
            gate=PPUOperationGate(), request_timeout_s=5.0, routes_root=ROUTES,
            journal_path=tmp_path / "runs.json", sleep=lambda _s: threading.Event().wait(0.01),
            spawn=lambda target: target(), poll_interval_s=0.0)
        self.batches = ProgrammingBatchCoordinator(
            workflow, journal_path=tmp_path / "batches.json", sleep=lambda _s: None,
            spawn=lambda target: target(), poll_interval_s=0.0)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    # -- the PPU's in-process runners -----------------------------------------
    @contextmanager
    def lease(self):
        if self.busy:
            raise RuntimeError("ACTIVE_JOB")
        yield {"lease_kind": "connection_held", "active_job_count": 0}

    def install(self, paths, upload_id, request):
        return self.co.execute_bundle_v3_install(engine.BundleV3InstallRequest(
            archive=service._upload_paths(paths, upload_id).committed,
            artifact_sha256=request["archive_sha256"], target_profile=request["target"],
            api_transaction_id=request["api_transaction_id"],
            mode=request["mode"], fpga_load=request["fpga_load"]))

    def resolve(self, _paths, request):
        inputs = {"target": request["target"], "root_state": self.root_state,
                  "boot_id_path": self.tmp / "boot"}
        if "switch_to" not in request:
            return self.co.plan_job_fpga(request["requirement"], **inputs)
        return self.co.switch_job_fpga(request["switch_to"], request["requirement"],
                                       api_transaction_id=request["api_transaction_id"], **inputs)

    def root_load(self, digest):
        if self.root_result is not None:
            return self.root_result
        sandbox = self.tmp / f"root-{len(self.loads)}"
        sandbox.mkdir()
        with root_sandbox(sandbox, self.co.paths.product_root / "assets/staged") as (_, events):
            outcome = fpga_image_root.bundle_load(digest)
        assert events.count("run:download") == 1
        self.loads.append(outcome["fpga_bin_sha256"])
        self.root_state.write_text(json.dumps({
            "status": "IMAGE", "boot_id": BOOT, "image_id": outcome["fpga_image_id"],
            "firmware_sha256": outcome["fpga_bin_sha256"],
            "manifest_sha256": outcome["fpga_manifest_sha256"]}))
        return outcome

    # -- observations -----------------------------------------------------------
    def active(self):
        return self.co.asset_status()["asset_set_sha256"]

    def loaded(self):
        return (json.loads(self.root_state.read_text())["firmware_sha256"]
                if self.root_state.exists() else None)

    def image_of(self, name):
        return self.co._asset_helper().resolve_staged_fpga_handoff(
            self.co.paths.product_root, self.bundles[name].archive_sha256)["fpga_image"]["bin_sha256"]

    def run(self, name, *sites):
        start = self.workflow.issue_batch_start({"kind": "batch"})["start"]["start_id"]
        started = self.batches.start_batch({
            "icpn": ICPN, "targets": [{"ppu_alias": "z2", "site_ids": list(sites or (2,))}],
            "operations": FULL, "start_id": start,
            "bundle_base64": base64.b64encode(self.bundles[name].archive).decode()})
        return self.batches.status_batch(started["batch"]["batch_id"])["batch"]


@pytest.fixture
def ppu(tmp_path, monkeypatch):
    route = bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json")
    raw = FIRMWARE["A"]
    bundles = {name: custom_fpga_bundle(route, FIRMWARE[name], bitstream)[0]
               for name, bitstream in (("A", b"image one"), ("B", b"image two"),
                                       ("C", b"image one"), ("D", b"image two"))}
    # Same FPGA Image and Firmware as A, other Resources.
    bundles["P"] = custom_fpga_bundle(route, raw, b"image one", fpga_version="1.0.1")[0]
    for bundle in bundles.values():
        monkeypatch.setitem(EXTRA_RESOURCES, bundle.resource_set_sha256, bundle.resource_set)
    host = Ppu(tmp_path, bundles, raw)
    try:
        yield host
    finally:
        host.close()


def assert_blocked(ppu, batch, reason, domain):
    [unit] = batch["units"]
    assert (unit["outcome"], unit["reason"], unit["failure_domain"]) == (
        "BLOCKED", "ADMISSION_" + reason, domain), batch
    assert ppu.jobs == [] and ppu.gateway.reservation_calls == []


def test_every_job_runs_on_its_own_bundles_image_and_only_a_change_loads(ppu):
    """Only changed Resources activate and only a changed Image loads; the
    Firmware is always the one of the Batch's own Bundle (#2053)."""
    loads, activations, active = [], [], None
    for name in "ACABBDAPA":
        bundle, before = ppu.bundles[name], ppu.loaded()
        batch = ppu.run(name, 1, 2)
        assert batch["outcome"] == "PASS", batch
        changed = active is None or active.resource_set_sha256 != bundle.resource_set_sha256
        if changed:
            active = bundle
            activations.append(name)
        steps = [s["step"] for s in batch.get("resource_activation", {}).get("z2", {}).get("steps", [])]
        assert ("B3_ACTIVATE" in steps) is changed and (bool(steps) is changed), (name, steps)
        wanted = ppu.image_of(name) if changed else before
        assert ppu.jobs[-2:] == [(active.archive_sha256, wanted)] * 2
        assert ppu.firmware[-1] == FIRMWARE[name]
        if before != wanted:
            loads.append(wanted)
        assert ppu.loads == loads
    assert activations == list("ABAPA") and len(ppu.loads) == 3


def test_a_set_changed_after_the_reuse_decision_starts_no_job(ppu, monkeypatch):
    """The exact Active Set stays pinned even when only its Resources had to match."""
    assert ppu.run("A")["outcome"] == "PASS"
    ppu.jobs.clear()
    ppu.gateway.reservation_calls.clear()
    decide = ppu.workflow.activate_batch_resource

    def then_another_bundle(*args, **kwargs):
        seen = decide(*args, **kwargs)
        assert seen is not None                 # C reuses the Set of A
        ppu.workflow._activate_bundle("z2", ppu.bundles["C"], step=lambda *_a, **_k: None)
        return seen

    monkeypatch.setattr(ppu.workflow, "activate_batch_resource", then_another_bundle)
    assert_blocked(ppu, ppu.run("C"), "FPGA_RESOLUTION_CHANGED", "TARGET_NOT_READY")


def test_the_next_request_waits_for_a_worker_that_already_reported_success(ppu, monkeypatch):
    """The PPU publishes ``succeeded`` before its worker thread ends. The Manager
    goes on at once: resolve plan, switch, next upload. None may be refused."""
    release, slowed = service._release_restart_fence, []

    def slow(fence):
        if threading.current_thread().name == "plasma-bootstrap-deploy":
            slowed.append(service._deployment_api_record(ppu.paths)["state"])
            time.sleep(0.1)
        release(fence)

    monkeypatch.setattr(service, "_release_restart_fence", slow)
    assert [ppu.run(name)["outcome"] for name in "ABA"] == ["PASS"] * 3
    assert slowed == ["succeeded"] * 6 and len(ppu.loads) == 3      # B3 and switch, each once


def test_a_batch_reads_the_full_status_only_where_its_content_is_used(ppu, monkeypatch):
    """BSW-01 P2: an authenticated status hashes every staged Set on the PPU."""
    assert [ppu.run(name)["outcome"] for name in "AC"] == ["PASS", "PASS"]
    reads, request = [], manager_bootstrap.BootstrapHttpClient._json

    def counted(self, method, path, **kwargs):
        if path == "/v1/status" and kwargs.get("credential") is not None:
            reads.append(path)
        return request(self, method, path, **kwargs)

    monkeypatch.setattr(manager_bootstrap.BootstrapHttpClient, "_json", counted)
    observed = {}
    for kind, name in (("same", "A"), ("firmware", "C"), ("reuse", "P"), ("switch", "B")):
        reads.clear()
        loads = len(ppu.loads)
        assert ppu.run(name)["outcome"] == "PASS"
        observed[kind] = (len(reads), len(ppu.loads) - loads)
    # The admission check of the Batch and, for new Resources, the upload's contracts.
    assert observed == {"same": (1, 0), "firmware": (1, 0), "reuse": (2, 0), "switch": (2, 1)}


def test_a_refused_fpga_load_leaves_the_set_active_and_starts_no_job(ppu):
    ppu.root_result = {"result": "fpga_load_denied", "code": "HARDWARE_CONSUMER"}
    assert_blocked(ppu, ppu.run("A"), "FPGA_SWITCH_FAILED", "TARGET_NOT_READY")
    assert ppu.active() == ppu.bundles["A"].archive_sha256 and ppu.loads == []


def test_an_uncertain_fpga_load_stays_unknown_and_fences_the_next_batch(ppu):
    ppu.root_result = {"result": "recovery_required", "code": "DOWNLOAD_UNCERTAIN"}
    assert_blocked(ppu, ppu.run("A"), "FPGA_SWITCH_STATE_RECOVERY_REQUIRED",
                   "TARGET_TRANSACTION_UNKNOWN")
    ppu.root_result = None
    again = ppu.run("A")
    assert again["units"][0]["outcome"] == "BLOCKED"
    assert ppu.jobs == [] and ppu.loads == []


def _await(condition):
    for _ in range(500):
        if condition():
            return
        threading.Event().wait(0.01)
    pytest.fail("timeout")


@pytest.mark.parametrize("lost_write", ["BOOTING", "IDLE"])
def test_an_activation_whose_publication_failed_recovers_without_running_again(
        ppu, monkeypatch, lost_write):
    """#1861: the Coordinator committed, then one PPU state write was refused."""
    operations, installs = ppu.server.operations, []
    install, write = ppu.server.bundle_install_runner, operations._write_private_atomic

    def refuse_once(path, payload, mode):
        if json.loads(payload).get("operation_state") == lost_write:
            monkeypatch.setattr(operations, "_write_private_atomic", write)
            raise PermissionError(13, "Access is denied")
        return write(path, payload, mode)

    def counted(*args):
        evidence = install(*args)
        installs.append(evidence["archive_sha256"])
        monkeypatch.setattr(operations, "_write_private_atomic", refuse_once)
        return evidence

    ppu.server.bundle_install_runner = counted
    # The Batch that saw the interruption never claims a result it did not see.
    assert_blocked(ppu, ppu.run("A"), "B3_STATE_RECOVERY_REQUIRED", "TARGET_TRANSACTION_UNKNOWN")
    _await(lambda: not ppu.server.deployment_thread.is_alive())
    lost = service._deployment_api_record(ppu.paths)
    assert (lost["state"], lost["error"]) == ("recovery_required", "PermissionError")
    ppu.server.post_runner = None
    ppu.server.power_on_self_test = lambda finished=None: {
        "result": "PASS" if service._deployment_api_record(ppu.paths)["state"] == "succeeded" else "FAIL",
        "failed": ["deployment_journal"]}
    # A lost IDLE leaves BOOTING, whose own POST fails into RECOVERY first.
    for _ in range(1 if lost_write == "BOOTING" else 2):
        assert ppu_operation_state.state(ppu.paths) != "IDLE"
        ppu.server.reconcile_operation_state()
    assert ppu_operation_state.state(ppu.paths) == "IDLE"
    settled = service._deployment_api_record(ppu.paths)
    assert settled["transaction_id"] == lost["transaction_id"]
    assert settled["result"]["settled_from"] == {
        "source": "coordinator_journal", "state": "recovery_required",
        "error_code": "deployment_worker_unreconciled", "error": "PermissionError"}
    batch = ppu.run("A")
    assert batch["outcome"] == "PASS", batch
    assert installs == [ppu.bundles["A"].archive_sha256] and len(ppu.jobs) == 1


def test_an_unknown_fpga_state_is_refused(ppu):
    ppu.root_state.write_text(json.dumps({"status": "UNKNOWN", "boot_id": BOOT}))
    batch = ppu.run("A")
    assert batch["units"][0]["outcome"] == "BLOCKED"
    assert ppu.jobs == [] and ppu.loads == []


def test_a_site_the_image_does_not_serve_is_refused_before_any_load(ppu):
    assert_blocked(ppu, ppu.run("A", 3), "FPGA_IMAGE_INCOMPATIBLE", "TARGET_NOT_READY")
    assert ppu.active() == ppu.bundles["A"].archive_sha256 and ppu.loads == []


def test_a_busy_runtime_refuses_the_activation(ppu):
    ppu.busy = True
    assert_blocked(ppu, ppu.run("A"), "B3_FAILED", "TARGET_NOT_READY")
    assert ppu.co.asset_status()["state"] == "EMPTY" and ppu.loads == []


def test_the_ppus_refusal_of_b3_is_a_known_result(ppu):
    policy = json.loads(ppu.policy.read_text())
    ppu.policy.write_text(json.dumps({**policy, "modes": ["stage_only"]}))
    batch = ppu.run("A")
    assert_blocked(ppu, batch, "B3_SUBMISSION_REFUSED", "TARGET_NOT_READY")
    assert batch["resource_activation"]["z2"]["steps"][-1]["code"] == "B3_INSTALL_POLICY_INVALID"


def test_a_lost_b3_answer_stays_unknown(ppu, monkeypatch):
    submit = ppu.manager.start_deployment

    def lost(alias, body):
        answer = submit(alias, body)
        if "mode" in body:
            raise TimeoutError("B3 answer lost")
        return answer

    monkeypatch.setattr(ppu.manager, "start_deployment", lost)
    assert_blocked(ppu, ppu.run("A"), "B3_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT",
                   "TARGET_TRANSACTION_UNKNOWN")


@pytest.fixture
def waiting(ppu, monkeypatch):
    """Fail chosen Manager reads while it waits for one submitted transaction."""
    seen = SimpleNamespace(reads=0, installs=0, submits=0, phase=None, wait_s={})
    ppu.workflow.request_timeout_s = 0.1                   # age limit 0.4 s, poll 0.01 s
    wait, request = BundleProgrammingWorkflow._await_deployment, manager_bootstrap.BootstrapHttpClient._json
    install = ppu.server.bundle_install_runner

    def awaiting(self, alias, transaction_id, prefix):
        seen.phase, started = prefix, time.monotonic()
        try:
            return wait(self, alias, transaction_id, prefix)
        finally:
            seen.phase, seen.wait_s[prefix] = None, time.monotonic() - started

    def faulty(self, method, path, **kwargs):
        if method == "POST" and path == "/v1/deployments" and "mode" in (kwargs.get("body") or {}):
            seen.submits += 1
        if method == "GET" and seen.phase == seen.target:
            seen.reads += 1
            failure = seen.fault(seen.reads, kwargs.get("credential") is not None)
            if failure is not None:
                raise failure
        return request(self, method, path, **kwargs)

    def slow(*args):
        seen.installs += 1
        time.sleep(seen.hold)
        return install(*args)

    monkeypatch.setattr(BundleProgrammingWorkflow, "_await_deployment", awaiting)
    monkeypatch.setattr(manager_bootstrap.BootstrapHttpClient, "_json", faulty)
    ppu.server.bundle_install_runner = slow

    def run(fault, target="B3", hold=0.2):
        seen.fault, seen.target, seen.hold = fault, target, hold
        batch = ppu.run("A")
        _await(lambda: not ppu.server.deployment_thread.is_alive())
        return batch

    return seen, run


def _lost(*_):
    return manager_bootstrap.BootstrapManagerError("timed out")


@pytest.mark.parametrize("target", ["B3", "FPGA_SWITCH"])
def test_one_failed_read_does_not_end_the_wait(ppu, waiting, target):
    seen, run = waiting
    batch = run(lambda read, _auth: _lost() if read == 1 else None, target)
    assert batch["outcome"] == "PASS", batch
    assert (seen.submits, seen.installs, len(ppu.loads), len(ppu.jobs)) == (1, 1, 1, 1)


def test_repeated_failures_between_good_reads_never_add_up(ppu, waiting):
    seen, run = waiting
    batch = run(lambda read, _auth: _lost() if read % 3 else None, hold=1.0)
    assert batch["outcome"] == "PASS", batch
    assert seen.wait_s["B3"] > 0.4 and (seen.submits, seen.installs) == (1, 1)


def test_a_lost_ppu_is_unknown_after_the_age_limit_and_nothing_runs_twice(ppu, waiting):
    seen, run = waiting
    assert_blocked(ppu, run(_lost), "B3_STATE_UNKNOWN_DO_NOT_RESUBMIT", "TARGET_TRANSACTION_UNKNOWN")
    assert 0.4 <= seen.wait_s["B3"] < 2.0
    batch = run(lambda *_: None)                           # the PPU had finished by itself
    assert batch["outcome"] == "PASS", batch
    assert (seen.submits, seen.installs, len(ppu.jobs)) == (1, 1, 1)


def test_an_anonymous_answer_never_proves_an_activation(ppu, waiting):
    _seen, run = waiting
    assert_blocked(ppu, run(lambda _read, authenticated: _lost() if authenticated else None),
                   "B3_STATE_UNKNOWN_DO_NOT_RESUBMIT", "TARGET_TRANSACTION_UNKNOWN")


def test_a_refused_identity_ends_the_wait_at_once(ppu, waiting):
    seen, run = waiting
    assert_blocked(ppu, run(lambda *_: manager_bootstrap.ControllerReplacedError("taken over")),
                   "B3_STATE_UNKNOWN_DO_NOT_RESUBMIT", "TARGET_TRANSACTION_UNKNOWN")
    assert seen.reads == 1


def _damage(ppu, name):
    staged = ppu.paths.product_root / "assets/staged" / ppu.bundles[name].archive_sha256
    target = max(staged.rglob("*.bin"), key=lambda path: path.stat().st_size)
    target.chmod(0o644)
    raw = target.read_bytes()
    target.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    return target, target.read_bytes()


def _recovery_step(ppu):
    """One monitor step in RECOVERY, with the real journal checks of the POST."""
    def post():
        checks = []
        ppu.server._post_transactions(checks, None)
        failed = [item["check"] for item in service._post_blockers(checks)]
        return {"result": "FAIL" if failed else "PASS", "failed": failed}

    _await(lambda: not ppu.server.deployment_thread.is_alive())
    assert ppu_operation_state.state(ppu.paths) == "RECOVERY"      # as after every failed deployment
    ppu.server.post_runner, ppu.server._last_recovery_post = post, 0.0
    ppu.server.reconcile_operation_state()
    ppu.server.post_runner = ppu_operation_state.passing_post
    return ppu_operation_state.state(ppu.paths)


def test_a_damaged_unused_bundle_is_refused_without_costing_the_others(ppu):
    """BSW-01 R0: one damaged staged Set kept the whole PPU in RECOVERY."""
    assert [ppu.run(name)["outcome"] for name in "AB"] == ["PASS", "PASS"]
    target, damaged = _damage(ppu, "A")
    active, loads, jobs = ppu.active(), list(ppu.loads), list(ppu.jobs)
    for _ in range(2):                                     # refused again, never repaired or resent
        [unit] = ppu.run("A")["units"]
        assert (unit["outcome"], unit["reason"], unit["failure_domain"]) == (
            "BLOCKED", "ADMISSION_B3_FAILED", "TARGET_NOT_READY")
        assert _recovery_step(ppu) == "IDLE"
        record = service._deployment_api_record(ppu.paths)
        assert (record["state"], record["error_code"]) == ("failed", "b3_existing_asset_set_refused")
        assert (ppu.active(), ppu.loads, ppu.jobs) == (active, loads, jobs)
        assert target.read_bytes() == damaged
    assert [ppu.run(name)["outcome"] for name in "BCD"] == ["PASS"] * 3


def test_a_damaged_bundle_with_an_unproven_active_set_keeps_the_ppu_in_recovery(ppu):
    assert [ppu.run(name)["outcome"] for name in "AB"] == ["PASS", "PASS"]
    _damage(ppu, "A")
    install = ppu.server.bundle_install_runner

    def active_set_breaks_meanwhile(*args):
        _damage(ppu, "B")
        return install(*args)

    ppu.server.bundle_install_runner = active_set_breaks_meanwhile
    assert ppu.run("A")["units"][0]["outcome"] == "BLOCKED"
    assert _recovery_step(ppu) == "RECOVERY"
    assert service._deployment_api_record(ppu.paths)["state"] == "recovery_required"
