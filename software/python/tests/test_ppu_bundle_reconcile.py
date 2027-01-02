"""#2119: end a Bundle installation that provably changed no asset.

Host only. ``box``: the real Bootstrap service code, the real Deployment Engine
as a subprocess, deployment.lock and journal. ``lab``: the real Manager, HTTP,
Controller authorization and Bootstrap server. Not real: systemd, hardware.
"""
from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from . import ppu_operation_state
from .lom_p0_lab import API_TX, close_lab, make_lab
from .test_ppu_b3_not_started import (DIE, POINTS, admit, bootstrap, box, change_engine, healthy,  # noqa: F401
                                      held, install, post, tree)

ACTION = "bundle.install.reconcile"
VERIFYING = ('            try:\n                self.journal.write(record, "verifying")\n'
             '                bundle = contract')
VERIFIED = ('                self.journal.write(record, "verified")\n            except Exception as exc:\n'
            '                if str(exc) == "B3_FPGA')
STAGING = '                self.journal.write(record, "staging")\n                evidence = install(\n'
AFTER = {
    "before-lock": POINTS["before-lock"],
    "received": POINTS["after-received"],
    "verifying": (VERIFYING, VERIFYING.replace("                bundle =", "                " + DIE + "                bundle =")),
    "verified": (VERIFIED, VERIFIED.replace("            except", "                " + DIE + "            except", 1)),
    "staging": (STAGING, STAGING.replace("                evidence", "                " + DIE + "                evidence")),
    "installed": POINTS["staged-not-journaled"],
}


class Crash(Exception):
    pass


@pytest.fixture
def ppu(box):  # noqa: F811
    srv, paths, tmp = box
    srv.engine = SimpleNamespace(controller=lambda: {"generation": 1}, boot_id="boot")
    srv._reconcile_point = lambda name: None
    return srv, paths, tmp


def lost(srv, paths, tmp, point, mode="activate"):
    """The engine is killed at ``point``; the installed engine is whole again."""
    b2, script = admit(srv, paths, tmp), paths.deployment_engine_script
    whole = script.read_text()
    change_engine(paths, *AFTER[point])
    record = install(srv, paths, b2, mode)
    script.write_text(whole)
    (paths.state_root / "deployment.lock").touch(0o600)     # empty; only ever locked
    assert (record["state"], record["error_code"]) == ("recovery_required", "b3_install_outcome_unreconciled")
    assert post(srv)
    return record


def act(srv, tx, **change):
    return bootstrap.reconcile_deployment(
        srv, {"action": ACTION, "transaction_id": tx, "explicit_request": True, **change})


def refused(srv, paths, tx, code):
    before = tree(paths.state_root), tree(paths.product_root)
    with pytest.raises(bootstrap.ReconciliationDenied) as caught:
        act(srv, tx)
    assert caught.value.code == code, caught.value.detail
    assert (tree(paths.state_root), tree(paths.product_root)) == before


@pytest.mark.parametrize("earlier", [False, True], ids=["no-journal", "earlier-bundle"])
@pytest.mark.parametrize("point, decision", [
    ("before-lock", "CONFIRMED_NOT_STARTED"), ("received", "CONFIRMED_NOT_STAGED"),
    ("verifying", "CONFIRMED_NOT_STAGED"), ("verified", "CONFIRMED_NOT_STAGED")])
def test_an_installation_that_changed_no_asset_is_ended(ppu, earlier, point, decision):
    srv, paths, tmp = ppu
    if earlier:
        healthy(srv, paths, tmp)
    product = tree(paths.product_root)
    ppu_operation_state.idle(srv)
    record = lost(srv, paths, tmp, point)
    assert tree(paths.product_root) == product
    journal = bootstrap._read_coordinator_journal(paths)
    done = act(srv, record["transaction_id"])["deployment"]
    assert done == bootstrap._deployment_api_record(paths)
    assert (done["state"], done["error_code"]) == ("failed", "b3_install_reconciled_not_started")
    assert done["reconciliation"]["decision"] == decision
    evidence = json.loads((paths.reconciliation_root / f"{record['transaction_id']}.json").read_text())
    assert evidence["original_api_record"] == record and evidence["coordinator"] == journal
    after = bootstrap._read_coordinator_journal(paths)
    if point == "before-lock":
        assert after == journal
    else:
        assert (after["state"], after["error_code"], after["sequence"]) == (
            "verify_failed", "interrupted_before_asset_mutation", journal["sequence"] + 1)
    # The action does not decide about IDLE: the gate is untouched, POST is clear.
    assert srv.operation_gate.read()["operation_state"] == "RECOVERY"
    assert post(srv) == []
    assert tree(paths.product_root) == product
    refused(srv, paths, record["transaction_id"], "RECONCILE_STATE_NOT_ELIGIBLE")
    healthy(srv, paths, tmp)


@pytest.mark.parametrize("point", ["staging", "installed"])
def test_an_installation_past_verification_stays_fenced(ppu, point):
    srv, paths, tmp = ppu
    record = lost(srv, paths, tmp, point)
    refused(srv, paths, record["transaction_id"], "RECONCILE_COORDINATOR_PAST_VERIFICATION")


def rewrite(path, **change):
    data = {**json.loads(path.read_text()), **change}
    bootstrap._atomic_json(path, {k: v for k, v in data.items() if v is not ...})


@pytest.mark.parametrize("point, damage, code", [
    ("before-lock", lambda p: rewrite(p.deployment_record, previous_coordinator_sha256=...), "RECONCILE_START_NOT_RECORDED"),
    ("before-lock", lambda p: rewrite(p.deployment_record, previous_active_set_sha256=...), "RECONCILE_START_NOT_RECORDED"),
    ("before-lock", lambda p: rewrite(p.coordinator_journal, updated_at_epoch_s=1), "RECONCILE_COORDINATOR_JOURNAL_CHANGED"),
    ("before-lock", lambda p: p.coordinator_journal.unlink(), "RECONCILE_COORDINATOR_JOURNAL_CHANGED"),
    ("before-lock", lambda p: p.coordinator_journal.write_text("{"), "RECONCILE_COORDINATOR_JOURNAL_UNREADABLE"),
    ("before-lock", lambda p: (p.product_root / "assets/active.json").write_text("{}"), "RECONCILE_ACTIVE_SET_CHANGED"),
    ("verified", lambda p: (p.product_root / "assets/active.json").write_text("{}"), "RECONCILE_ACTIVE_SET_CHANGED"),
    ("verified", lambda p: rewrite(p.coordinator_journal, artifact_sha256="0" * 64), "RECONCILE_COORDINATOR_PAST_VERIFICATION"),
    ("verified", lambda p: rewrite(p.coordinator_journal, kind="asset-set"), "RECONCILE_COORDINATOR_PAST_VERIFICATION"),
    ("verified", lambda p: rewrite(p.deployment_record, fpga_load=True), "RECONCILE_FPGA_LOAD_NOT_ELIGIBLE"),
    ("verified", lambda p: rewrite(p.deployment_record, fpga_load=...), "RECONCILE_FPGA_LOAD_NOT_ELIGIBLE"),
    ("verified", lambda p: rewrite(p.deployment_record, state="running"), "RECONCILE_STATE_NOT_ELIGIBLE"),
    ("verified", lambda p: rewrite(p.deployment_record, error_code="other"), "RECONCILE_STATE_NOT_ELIGIBLE"),
    ("verified", lambda p: rewrite(p.deployment_record, kind=bootstrap.FPGA_RESOLVE_KIND, upload_id=None),
     "RECONCILE_STATE_NOT_ELIGIBLE"),
])
def test_one_value_that_does_not_fit_is_refused(ppu, point, damage, code):
    srv, paths, tmp = ppu
    healthy(srv, paths, tmp)
    ppu_operation_state.idle(srv)
    record = lost(srv, paths, tmp, point)
    damage(paths)
    refused(srv, paths, record["transaction_id"], code)


def test_a_busy_lock_a_worker_and_another_transaction_are_refused(ppu):
    srv, paths, tmp = ppu
    tx = lost(srv, paths, tmp, "before-lock")["transaction_id"]
    with held(paths):
        refused(srv, paths, tx, "RECONCILE_COORDINATOR_ACTIVE")
    refused(srv, paths, "f" * 32, "RECONCILE_TRANSACTION_MISMATCH")
    srv.deployment_thread = SimpleNamespace(is_alive=lambda: True)
    refused(srv, paths, tx, "RECONCILE_DEPLOYMENT_ACTIVE")


def test_a_record_from_before_this_change_ends_only_with_a_journal(ppu):
    srv, paths, tmp = ppu
    tx = lost(srv, paths, tmp, "verified")["transaction_id"]
    rewrite(paths.deployment_record, previous_coordinator_sha256=..., previous_active_set_sha256=...)
    assert act(srv, tx)["deployment"]["state"] == "failed"


def test_an_engine_without_the_check_leaves_no_proof(ppu):
    """The engine that runs counts, not the one beside the Bootstrap service."""
    srv, paths, tmp = ppu
    change_engine(paths, "INSTALL_REQUIRES_LIVE_API_RECORD = True\n", "")
    record = lost(srv, paths, tmp, "before-lock")
    assert "previous_coordinator_sha256" not in record
    refused(srv, paths, record["transaction_id"], "RECONCILE_START_NOT_RECORDED")


@pytest.mark.parametrize("point", ["before-lock", "verified"])
@pytest.mark.parametrize("crash", ["reconcile.after_evidence_record", "reconcile.after_coordinator_journal"])
def test_a_second_call_finishes_an_interrupted_one(ppu, point, crash):
    srv, paths, tmp = ppu
    tx = lost(srv, paths, tmp, point)["transaction_id"]

    def stop(name):
        if name == crash:
            raise Crash(name)
    srv._reconcile_point = stop
    if point == "before-lock" and crash.endswith("journal"):
        act(srv, tx)     # nothing to write into the journal in this case
        return
    with pytest.raises(Crash):
        act(srv, tx)
    evidence = (paths.reconciliation_root / f"{tx}.json").read_bytes()
    assert bootstrap._recover_interrupted_api_deployment(paths, "another-boot")["state"] == "recovery_required"
    srv._reconcile_point = lambda name: None
    assert act(srv, tx)["deployment"]["state"] == "failed"
    assert (paths.reconciliation_root / f"{tx}.json").read_bytes() == evidence
    assert post(srv) == []


CONFLICTS = {
    "decision": lambda e: e.update(decision="CONFIRMED_EXECUTED_VERIFIED"),
    "other-case": lambda e: e.update(decision={"CONFIRMED_NOT_STARTED": "CONFIRMED_NOT_STAGED"}.get(
        e["decision"], "CONFIRMED_NOT_STARTED")),
    "schema": lambda e: e.update(schema="other"),
    "transaction": lambda e: e.update(api_transaction_id="f" * 32),
    "record": lambda e: e["original_api_record"].update(mode="stage_only"),
    "record-digest": lambda e: e.update(original_api_record_sha256="0" * 64),
    "journal": lambda e: e.update(coordinator={**(e["coordinator"] or {}), "sequence": 99}),
    "journal-time": lambda e: e.update(coordinator={**(e["coordinator"] or {}), "updated_at_epoch_s": 1.0}),
    "journal-digest": lambda e: e.update(coordinator_journal_sha256="0" * 64),
    "active-set": lambda e: e.update(active_set_sha256="0" * 64),
    "generation": lambda e: e.update(controller_generation=2),
    "generation-type": lambda e: e.update(controller_generation="1"),
    "time": lambda e: e.update(reconciled_at_epoch_s="1"),
    "boot": lambda e: e.update(boot_id=None),
    "missing": lambda e: e.pop("decision"),
    "extra": lambda e: e.update(extra=1),
}


@pytest.mark.parametrize("point, crash", [
    ("before-lock", "reconcile.after_evidence_record"), ("verified", "reconcile.after_evidence_record"),
    ("verified", "reconcile.after_coordinator_journal")])
@pytest.mark.parametrize("damage", CONFLICTS)
def test_kept_evidence_that_contradicts_the_state_ends_nothing(ppu, point, crash, damage):
    srv, paths, tmp = ppu
    tx = lost(srv, paths, tmp, point)["transaction_id"]

    def stop(name):
        if name == crash:
            raise Crash(name)
    srv._reconcile_point = stop
    with pytest.raises(Crash):
        act(srv, tx)
    srv._reconcile_point = lambda name: None
    path = paths.reconciliation_root / f"{tx}.json"
    whole = path.read_bytes()
    evidence = json.loads(whole)
    CONFLICTS[damage](evidence)
    bootstrap._atomic_json(path, evidence)
    refused(srv, paths, tx, "RECONCILE_EVIDENCE_RECORD_CONFLICT")
    assert post(srv)                      # still RECOVERY
    path.write_bytes(whole)               # the untouched evidence still ends it
    assert act(srv, tx)["deployment"]["state"] == "failed"
    assert path.read_bytes() == whole and post(srv) == []


@pytest.mark.parametrize("when", ["reconciled", "recovery_required", "another", "missing", "unreadable"])
def test_a_late_engine_refuses_itself_and_writes_nothing(ppu, when):
    """The same command again, as a process that waited before the lock would go on."""
    srv, paths, tmp = ppu
    seen, run = [], subprocess.run
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(bootstrap.subprocess, "run", lambda argv, **kw: seen.append(argv) or run(argv, **kw))
        record = lost(srv, paths, tmp, "before-lock")
    argv = next(a for a in seen if "install-bundle" in a)
    _command, code = bootstrap._engine_command(paths.deployment_engine_script)   # whole again
    if when == "reconciled":
        act(srv, record["transaction_id"])
    elif when == "another":
        rewrite(paths.deployment_record, transaction_id="f" * 32, state="running")
    elif when == "missing":
        paths.deployment_record.unlink()
    elif when == "unreadable":
        paths.deployment_record.write_text("{")
    before = tree(paths.state_root), tree(paths.product_root)
    done = run(argv, input=code, capture_output=True, text=True, timeout=60)
    assert done.returncode == 2 and "B3_API_TRANSACTION_" in done.stderr, done
    assert (tree(paths.state_root), tree(paths.product_root)) == before


# --- Manager, HTTP and Controller authorization ---------------------------------------

@pytest.fixture
def lab(tmp_path):
    lab = make_lab(tmp_path)
    lab.start_ppu()
    _store, lab.coordinator = lab.manager("cs")
    lab.enroll(lab.coordinator)
    lab.write_private(lab.paths.deployment_record, {
        "schema_version": 1, "transaction_id": API_TX, "state": "recovery_required", "upload_id": "a" * 32,
        "started_at_epoch_s": 1.0, "updated_at_epoch_s": 2.0, "error_code": "interrupted_service_restart",
        "error": "x", "result": None, "mode": "activate", "fpga_load": False,
        "admission_transaction_id": "b" * 32, "owner_authorization": {"subject_sha256": "c" * 64},
        "previous_coordinator_sha256": None, "previous_active_set_sha256": None})
    try:
        yield lab
    finally:
        close_lab(lab)


REQUEST = {"action": ACTION, "transaction_id": API_TX, "explicit_request": True}


def test_the_manager_ends_it_with_its_own_credential(lab):
    status, payload = lab.coordinator.reconcile_runtime_deployment("z2", REQUEST, None)
    assert status == 200 and payload["reconciliation"]["deployment"]["state"] == "failed", payload
    assert lab.api_record()["error_code"] == "b3_install_reconciled_not_started"
    status, payload = lab.coordinator.reconcile_runtime_deployment("z2", REQUEST, None)
    assert status == 409 and payload["code"] == "RECONCILE_STATE_NOT_ELIGIBLE"


def test_a_wrong_request_or_controller_ends_nothing(lab):
    before = tree(lab.paths.state_root)
    for wrong in ({**REQUEST, "explicit_request": False}, {**REQUEST, "expected": {}},
                  {"action": ACTION, "explicit_request": True}):
        with pytest.raises(ValueError):
            lab.coordinator.reconcile_runtime_deployment("z2", wrong, None)
        _n, _r, client, _p, device_id, token = lab.coordinator._authenticated("z2")
        status, payload = client._json("POST", "/v1/deployment/reconcile", credential=token,
                                       device_id=device_id, body=wrong, timeout_s=30.0)
        assert status == 409 and payload["error"] == "deployment_reconciliation_denied"
    from http.client import HTTPConnection
    conn = HTTPConnection("127.0.0.1", lab.ppu.server_port, timeout=10)
    conn.request("POST", "/v1/deployment/reconcile", body=json.dumps(REQUEST),
                 headers={"Content-Type": "application/json"})
    assert conn.getresponse().status == 401
    conn.close()
    assert tree(lab.paths.state_root) == before
