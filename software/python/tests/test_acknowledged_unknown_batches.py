"""An acknowledged OUTCOME_UNKNOWN stays acknowledged (#1942, #1943).

The acknowledgement is kept on the Batch, which then closes. Neither bounded
Run memory, a restart nor the deployment preflight may ask for it again, and
nothing without an acknowledgement for every unknown Site is ever released.
"""
from __future__ import annotations

import json

import pytest

from plasma_manager import production_log as pl
from plasma_manager import programming
from plasma_manager.programming import ProgrammingError
from plasma_manager.programming_batch import ProgrammingBatchCoordinator

from .event_log_fixture import crash_after, event, lines, log_dir, stored_journal
from .test_bundle_programming_workflow import make
from .test_plasma_cs_deploy_preflight import preflight
from .test_programming_batch_lanes import Harness, one

ACK = {"acknowledge": programming.ACK_TOKEN}
UNRESOLVED = ("TARGET_NOT_READY", "OUTCOME_UNKNOWN_UNRESOLVED")


def unknown(tmp_path, sites=(1,), unknown_sites=None, aliases=("z2",)):
    """A finished Batch whose given Sites ended OUTCOME_UNKNOWN."""
    h = Harness(tmp_path, sites, aliases=aliases)
    for alias in aliases:
        h.gateways[alias].unknown.update(unknown_sites or sites)
    h.start([one(alias, *sites) for alias in aliases])
    batch = h.finish()
    assert batch["outcome"] == "OUTCOME_UNKNOWN"
    runs = {(u["ppu_alias"], u["site_id"]): u["attempts"][-1]["run_id"] for u in batch["units"]}
    return h, batch, runs


def latched(batches, alias="z2", site=1):
    return batches._site_block(alias, site) == UNRESOLVED


def forget(workflow, run_id):
    """Bounded Run memory drops the closed Run."""
    with workflow._lock:
        assert workflow._runs[run_id].closed
        del workflow._runs[run_id]


def restarted(tmp_path):
    workflow, _c, _g = make(tmp_path)
    return ProgrammingBatchCoordinator(workflow, journal_path=tmp_path / "batches.json")


def open_batches(tmp_path):
    return preflight.production_log_view(tmp_path)[1]["batches"]


def old_manager_acknowledge(h, run_id):
    """What a Manager before this change logged: the Run only."""
    h.workflow.acknowledge("z2", run_id, ACK)


def test_an_acknowledgement_outlives_its_run(tmp_path):
    h, batch, runs = unknown(tmp_path)
    assert latched(h.batches)
    h.batches.acknowledge("z2", runs["z2", 1], ACK)
    forget(h.workflow, runs["z2", 1])
    assert not latched(h.batches)
    # The outcome and the history are what they were.
    after = h.batches.status_batch(batch["batch_id"])["batch"]
    assert (after["outcome"], after["reason"]) == ("OUTCOME_UNKNOWN", batch["reason"])
    assert len(h.gateways["z2"].posts) == 1
    assert open_batches(tmp_path) == []
    again = restarted(tmp_path)
    assert not latched(again)
    assert again.status_batch(batch["batch_id"])["batch"]["outcome"] == "OUTCOME_UNKNOWN"


def test_an_acknowledgement_counts_even_if_its_run_is_dropped_at_once(tmp_path, monkeypatch):
    """Other PPUs may already have filled the bounded Run memory."""
    h, _batch, runs = unknown(tmp_path)
    monkeypatch.setattr(programming, "MAX_RUNS_RETAINED", 1)
    newer = programming._Run(**{**h.workflow._runs[runs["z2", 1]].__dict__})
    newer.run_id, newer.alias, newer.outcome = "f" * 32, "other", "PASS"
    newer.created_at, newer.closed = "9999", True
    h.workflow._runs[newer.run_id] = newer
    h.batches.acknowledge("z2", runs["z2", 1], ACK)
    assert runs["z2", 1] not in h.workflow._runs
    assert not latched(h.batches)


def test_every_unknown_site_needs_its_own_acknowledgement(tmp_path):
    h, _batch, runs = unknown(tmp_path, sites=(1, 2))
    h.batches.acknowledge("z2", runs["z2", 1], ACK)
    forget(h.workflow, runs["z2", 1])
    assert latched(h.batches)
    assert len(open_batches(tmp_path)) == 1
    with pytest.raises(preflight.Blocked, match="unresolved/running"):
        preflight.check_transactions(tmp_path)
    again = restarted(tmp_path)
    assert latched(again)
    again.acknowledge("z2", runs["z2", 2], ACK)
    assert not latched(again)
    assert open_batches(tmp_path) == []


def test_one_ppus_acknowledgement_never_releases_another(tmp_path):
    h, _batch, runs = unknown(tmp_path, aliases=("z2", "peer"))
    h.batches.acknowledge("z2", runs["z2", 1], ACK)
    forget(h.workflow, runs["z2", 1])
    assert not latched(h.batches) and latched(h.batches, "peer")
    assert len(open_batches(tmp_path)) == 1


def test_a_refused_acknowledgement_changes_nothing(tmp_path):
    h, _batch, runs = unknown(tmp_path)
    for alias, run_id, body in (("z2", runs["z2", 1], {"acknowledge": "YES"}),
                                ("peer", runs["z2", 1], ACK), ("z2", "0" * 32, ACK)):
        with pytest.raises(ProgrammingError):
            h.batches.acknowledge(alias, run_id, body)
    assert latched(h.batches) and len(open_batches(tmp_path)) == 1


def test_an_acknowledgement_before_the_batch_ends_closes_it_at_its_end(tmp_path):
    h = Harness(tmp_path, (1,), aliases=("z2", "peer"))
    h.gateways["peer"].unknown.add(1)
    h.start([one("z2", 1), one("peer", 1)])          # z2 is held until finish()
    while not (run := next((r for r in list(h.workflow._runs.values())
                            if r.outcome == "OUTCOME_UNKNOWN"), None)):
        assert not h.done.wait(0.001)
    h.batches.acknowledge("peer", run.run_id, ACK)
    assert h.batches.status_batch(h.started["batch"]["batch_id"])["batch"]["state"] == "running"
    batch = h.finish()
    assert [u["outcome"] for u in batch["units"]] == ["PASS", "OUTCOME_UNKNOWN"]
    assert open_batches(tmp_path) == [] and not latched(h.batches, "peer")
    assert not latched(restarted(tmp_path), "peer")


def test_a_crash_after_the_run_event_is_completed_at_start_up(tmp_path):
    h, _batch, runs = unknown(tmp_path)
    h.batches.acknowledge("z2", runs["z2", 1], ACK)
    crash_after(tmp_path, event("RUN.UNKNOWN_ACKNOWLEDGED"))
    assert len(stored_journal(tmp_path / "batches.json", open_only=True)["batches"]) == 1
    assert not latched(restarted(tmp_path))
    assert stored_journal(tmp_path / "batches.json", open_only=True)["batches"] == []


def test_a_log_of_an_older_manager_is_recovered(tmp_path):
    h, batch, runs = unknown(tmp_path, sites=(1, 2))
    old_manager_acknowledge(h, runs["z2", 1])
    # One acknowledgement is missing: the preflight still refuses.
    with pytest.raises(preflight.Blocked, match="unresolved/running"):
        preflight.check_transactions(tmp_path)
    old_manager_acknowledge(h, runs["z2", 2])
    before = [(f.name, f.read_bytes()) for f in sorted(log_dir(tmp_path / "x.json").iterdir())]
    preflight.check_transactions(tmp_path)
    assert before == [(f.name, f.read_bytes())
                      for f in sorted(log_dir(tmp_path / "x.json").iterdir())]   # read-only
    again = restarted(tmp_path)
    assert not latched(again) and not latched(again, site=2)
    closed = [r for r in lines(tmp_path / "x.json") if r["event"] == "BATCH.UNKNOWN_ACKNOWLEDGED"]
    assert [r["data"]["key"] for r in closed] == [batch["batch_id"]]
    assert again.status_batch(batch["batch_id"])["batch"]["outcome"] == "OUTCOME_UNKNOWN"


@pytest.mark.parametrize("change", [
    {"event": "RUN.RESULT"}, {"key": "0" * 32}, {"entity": "unit"},
    {"set": {"acknowledged": False}}, {"set": {}}, {"set": {"acknowledged": "yes"}},
])
def test_only_the_exact_durable_acknowledgement_is_proof(tmp_path, change):
    h, _batch, runs = unknown(tmp_path)
    old_manager_acknowledge(h, runs["z2", 1])
    batches = stored_journal(tmp_path / "batches.json", open_only=True)["batches"]
    directory = log_dir(tmp_path / "x.json")
    assert pl.acknowledged_unknown_batches(directory, batches) == batches
    real = pl.iter_lines

    def altered(path, **kwargs):
        for offset, length, record in real(path, **kwargs):
            if record["event"] == "RUN.UNKNOWN_ACKNOWLEDGED":
                record = {**record, "event": change.get("event", record["event"]),
                          "data": {**record["data"],
                                   **{k: v for k, v in change.items() if k != "event"}}}
            yield offset, length, record
    pl.iter_lines, restore = altered, real
    try:
        assert pl.acknowledged_unknown_batches(directory, batches) == []
    finally:
        pl.iter_lines = restore


@pytest.mark.parametrize("break_it", [
    lambda b: b.update(state="running"),
    lambda b: b.update(outcome=None),
    lambda b: b["units"][0].update(attempts=[]),
    lambda b: b["units"][0]["attempts"][-1].update(run_id=None),
    lambda b: b["units"].append({"outcome": None, "status": "RUNNING", "attempts": []}),
])
def test_a_batch_that_cannot_be_judged_stays_unresolved(tmp_path, break_it):
    h, _batch, runs = unknown(tmp_path)
    old_manager_acknowledge(h, runs["z2", 1])
    batch = json.loads(json.dumps(stored_journal(
        tmp_path / "batches.json", open_only=True)["batches"][0]))
    break_it(batch)
    assert pl.acknowledged_unknown_batches(log_dir(tmp_path / "x.json"), [batch]) == []
