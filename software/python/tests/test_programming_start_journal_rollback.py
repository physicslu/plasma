"""Host-only: the start journal record shape across a restart.

PR-C made a Batch start Manager-owned, so its record carries no PPU. The
journal still writes ``ppu_alias`` as a string (the PR-C record shape).
Since PERF-04-01 the journal is the production log, the only Controller
persistence; no pre-PERF-04-01 journal is read or migrated.

The empty ``ppu_alias`` is a placeholder and never an identity: the record
says what it is in ``start_scope``, and no PPU is ever addressed by "".

No PPU, FPGA or DUT: this is a journal contract only.
"""
from __future__ import annotations

import pytest

from plasma_manager.programming import (
    MANAGER_SCOPE, BundleProgrammingWorkflow, CONFIRM_TOKEN, ProgrammingError, VOID_TOKEN,
)

from .test_manager_journal_serialization import store_journal, stored_journal
from .test_bundle_programming_workflow import (
    ALIAS, FakeCoordinator, FakeGateway, OPS_RESOURCE_SHA, READ_BODY, image, make,
)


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
