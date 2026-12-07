"""Host-only: the start journal survives a Control Station ROLLBACK.

PR-C made a Batch start Manager-owned, so its record carries no PPU. The
journal still writes ``ppu_alias`` as a string (the PR-C record shape).
Since PERF-04-01 the journal is the production log, which a pre-PERF-04-01
Manager cannot read: a rollback is fenced (that Manager refuses to start) and
the migrated journal is kept byte-for-byte, so no history is lost and no
Manager ever starts on a stale working set.

The empty ``ppu_alias`` is a placeholder and never an identity: the record
says what it is in ``start_scope``, and no PPU is ever addressed by "".

No PPU, FPGA or DUT: this is a journal contract only.
"""
from __future__ import annotations

import json

import pytest

from plasma_manager.programming import (
    MANAGER_SCOPE, BundleProgrammingWorkflow, CONFIRM_TOKEN, ProgrammingError, VOID_TOKEN,
)

from .test_manager_journal_serialization import store_journal, stored_journal
from .test_bundle_programming_workflow import (
    ALIAS, FakeCoordinator, FakeGateway, OPS_RESOURCE_SHA, READ_BODY, image, make,
)


# --------------------------------------------------------------- the old reader
# Verbatim behaviour of `_load_journal`'s start validation as it stood before
# PR-C (main 9e5fbcfc1). A rolled-back Manager runs exactly this: any record it
# rejects here is a Control Station that will not start.

def legacy_load(path) -> dict[str, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    starts: dict[str, dict] = {}
    for item in data.get("starts") or []:
        if (type(item["start_id"]) is not str or type(item["ppu_alias"]) is not str
                or item["kind"] not in ("run", "batch")
                or item["state"] not in ("ISSUED", "CONSUMED", "VOIDED")):
            raise ValueError("start record")
        starts[item["start_id"]] = dict(item)
    return starts


def rig(tmp_path):
    coord = FakeCoordinator(active_sha="e" * 64)
    gateway = FakeGateway(image=image(), coordinator=coord,
                          resource_for=lambda _a: OPS_RESOURCE_SHA)
    workflow, _c, _g = make(tmp_path, coordinator=coord, gateway=gateway)
    return workflow, coord, gateway


def journal(tmp_path):
    return tmp_path / "runs.json"


def written(tmp_path) -> dict[str, dict]:
    return {record["start_id"]: record for record in stored_journal(journal(tmp_path))["starts"]}


def restart(workflow, coord, gateway, tmp_path):
    return BundleProgrammingWorkflow(
        coordinator=coord, registry=workflow.registry,
        gateway_client_factory=lambda endpoint, timeout: gateway,
        gate=workflow.gate, request_timeout_s=5.0, routes_root=workflow.routes_root,
        journal_path=journal(tmp_path), sleep=lambda _s: None,
        spawn=lambda target: target(), poll_interval_s=0.0)


def seeded(tmp_path):
    """One run start, one unconsumed Batch start, one consumed Batch start."""
    workflow, coord, gateway = rig(tmp_path)
    planned = workflow.plan(ALIAS, READ_BODY)["plan"]
    workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    pending = workflow.issue_batch_start({"kind": "batch"})["start"]["start_id"]
    consumed = workflow.issue_batch_start({"kind": "batch"})["start"]["start_id"]
    targets = [{"ppu_alias": ALIAS, "site_ids": [2, 3]}]
    workflow.consume_batch_start(consumed, "b" * 32, targets)
    return workflow, coord, gateway, planned["plan_id"], pending, consumed


# ------------------------------------------------------------ what is written

def test_a_canonical_start_says_so_and_carries_no_ppu_identity(tmp_path):
    _w, _c, _g, plan_id, pending, consumed = seeded(tmp_path)
    records = written(tmp_path)
    for start_id in (pending, consumed):
        record = records[start_id]
        # The record states its own scope; the empty alias is only a
        # placeholder for the older reader's type check.
        assert record["start_scope"] == MANAGER_SCOPE
        assert record["ppu_alias"] == ""
        assert record["kind"] == "batch"
    # A run start is PPU-owned and is untouched by PR-C.
    assert records[plan_id]["ppu_alias"] == ALIAS
    assert "start_scope" not in records[plan_id]


# --------------------------------------------------------- the rollback itself
# PERF-04-01 replaced the whole-file journal with the production log. A
# Manager from before that change cannot read the log, so a rollback is
# FENCED: the migrated journal is kept byte-for-byte under a new name and a
# non-JSON marker takes its place, which the older reader refuses. An older
# Manager therefore never starts on a stale working set.

def migrated(tmp_path):
    """A pre-PERF-04-01 journal this release's records, migrated on startup."""
    workflow, coord, gateway, plan_id, pending, consumed = seeded(tmp_path)
    data = stored_journal(journal(tmp_path))
    workflow.production_log.close()
    log_dir = tmp_path / "production-log"
    for path in log_dir.iterdir():
        path.unlink()
    log_dir.rmdir()
    journal(tmp_path).write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    original = journal(tmp_path).read_bytes()
    assert set(legacy_load(journal(tmp_path))) == {plan_id, pending, consumed}
    workflow2 = restart(workflow, coord, gateway, tmp_path)
    return workflow2, coord, gateway, original, (plan_id, pending, consumed)


def test_an_older_manager_is_fenced_from_a_migrated_journal(tmp_path):
    workflow, _c, _g, original, ids = migrated(tmp_path)
    with pytest.raises(ValueError):
        legacy_load(journal(tmp_path))        # the older Manager refuses to start
    kept = journal(tmp_path).with_name("runs.json.pre-production-log")
    assert kept.read_bytes() == original      # nothing was rewritten or lost
    assert set(workflow._starts) == set(ids)  # this release carries every record on
    plan_id, pending, consumed = ids
    assert workflow._starts[consumed]["batch_id"] == "b" * 32
    assert workflow._starts[consumed]["start_scope"] == MANAGER_SCOPE
    assert workflow._starts[pending]["state"] == "ISSUED"


def test_a_journal_an_older_manager_changed_after_migration_refuses_to_start(tmp_path):
    workflow, coord, gateway, original, _ids = migrated(tmp_path)
    # An unsupported rollback: the old copy is restored and written to again.
    changed = json.loads(original)
    changed["starts"] = changed["starts"][:1]
    journal(tmp_path).write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(RuntimeError, match="changed after it was migrated"):
        restart(workflow, coord, gateway, tmp_path)
    # Restoring the unchanged copy is harmless: the log is newer and wins.
    journal(tmp_path).write_bytes(original)
    again = restart(workflow, coord, gateway, tmp_path)
    assert set(again._starts) == set(workflow._starts)


def test_the_placeholder_alias_matches_no_ppu(tmp_path):
    _w, _c, _g, _plan, pending, consumed = seeded(tmp_path)
    records = written(tmp_path)
    # "" is not an alias any registry can hold: a canonical start is never
    # granted to a PPU by a reader comparing ``record["ppu_alias"] != alias``.
    for start_id in (pending, consumed):
        assert records[start_id]["ppu_alias"] == ""
        assert records[start_id]["ppu_alias"] != ALIAS


def test_an_unconsumed_start_does_not_survive_a_restart_as_startable(tmp_path):
    workflow, coord, gateway, _plan, pending, _consumed = seeded(tmp_path)
    workflow2 = restart(workflow, coord, gateway, tmp_path)
    # Admissibility is memory only, as it always was: after any restart the
    # ISSUED record is still there to be reconciled, but nothing can start it.
    assert workflow2._starts[pending]["state"] == "ISSUED"
    with pytest.raises(ProgrammingError):
        workflow2.require_batch_start(pending)
    view = workflow2.reconcile_start(pending)["reconciliation"]
    assert view["state"] == "NOT_ACCEPTED"
    assert view["ppu_alias"] is None
    # It can still be voided, and voiding names no PPU.
    voided = workflow2.void_start(pending, {"void": VOID_TOKEN})["reconciliation"]
    assert voided["state"] == "NOT_ACCEPTED"
    assert voided["ppu_alias"] is None


# -------------------------------------------------------- broken records fail

@pytest.mark.parametrize("patch", [
    # Manager scope with a PPU on it: the two statements contradict.
    {"start_scope": MANAGER_SCOPE, "ppu_alias": ALIAS},
    # A run start is PPU-owned; the placeholder can never stand in for one.
    {"kind": "run", "ppu_alias": "", "start_scope": MANAGER_SCOPE},
    {"kind": "run", "ppu_alias": ""},
])
def test_a_record_that_contradicts_itself_refuses_to_load(tmp_path, patch):
    workflow, coord, gateway, _plan, _pending, consumed = seeded(tmp_path)
    data = stored_journal(journal(tmp_path))
    for record in data["starts"]:
        if record["start_id"] == consumed:
            record.update(patch)
    store_journal(journal(tmp_path), data)
    with pytest.raises(RuntimeError):
        BundleProgrammingWorkflow(
            coordinator=coord, registry=workflow.registry,
            gateway_client_factory=lambda endpoint, timeout: gateway,
            gate=workflow.gate, request_timeout_s=5.0, routes_root=workflow.routes_root,
            journal_path=journal(tmp_path), sleep=lambda _s: None,
            spawn=lambda target: target(), poll_interval_s=0.0)
