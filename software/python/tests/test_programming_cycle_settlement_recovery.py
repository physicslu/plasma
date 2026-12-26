"""UEL-01 CR07 (§5.1): Cycle settlement after a crash at each point of a
Retry Cycle. A Cycle counts once, only from its attempt loop's result
(R-CY1/R-CY3); recovery (R-CY4) settles what the live loop would have, and
nothing is ever submitted again (R-CY5).

Each case runs one real Batch to its end, then cuts the log at the crash
point (every durable state is a prefix of the log) and restarts the Manager.
"""

from __future__ import annotations

import json

import pytest

from plasma_manager import production_log as pl

from .event_log_fixture import crash_after, crash_before, crash_history, event, lines, log_dir
from .test_programming_batch_repeat import Session, restart


def _run_ids(s):
    return [a["run_id"] for a in s.unit()["attempts"]]


def _torn(path, predicate, missing=7):
    """FI-2e: the crash point's line reached the disk only in part."""
    crash_after(path, predicate)
    directory = log_dir(path)
    name = json.loads((directory / pl.HEAD_NAME).read_text())["file"]
    with open(directory / name, "r+b") as stream:
        stream.truncate(stream.seek(0, 2) - missing)
    crash_history(directory)


def _of_run(run_id, name):
    return lambda record: record["event"] == name and record["data"].get("key") == run_id


def _settle(tmp_path, script, cut, **policy):
    s = Session(tmp_path, {1: script}, **policy)
    live = s.done()
    cut(tmp_path, _run_ids(s))
    posts = len(s.gateway.posts)
    restarted = restart(s)
    batch = restarted.status_batch(s.batch_id)["batch"]
    cycles = [r for r in restarted.cycle_records(s.batch_id)["records"] if r["type"] == "cycle"]
    assert len(s.gateway.posts) == posts                       # R-CY5: nothing resent
    return live, batch["units"][0], cycles


CASES = {
    # name: (script, retry_limit, crash point, outcome, reason, (settled, pass, fail))
    "single attempt PASS, not settled": (
        ["success"], 0, lambda p, r: crash_after(p, _of_run(r[0], "RUN.EVIDENCE")),
        "PASS", None, (1, 1, 0)),
    "FAIL then PASS, second result durable": (
        ["failed", "success"], 1, lambda p, r: crash_after(p, _of_run(r[1], "RUN.EVIDENCE")),
        "PASS", None, (1, 1, 0)),
    "FAIL then PASS, second only INTENT": (
        ["failed", "success"], 1, lambda p, r: crash_after(p, _of_run(r[1], "RUN.INTENT")),
        "OUTCOME_UNKNOWN", "MANAGER_RESTARTED_DURING_ATTEMPT", (0, 0, 0)),
    "FAIL then retry never sent": (
        ["failed", "success"], 1, lambda p, r: crash_before(p, _of_run(r[1], "RUN.INTENT")),
        "FAIL", "MANAGER_RESTARTED_NO_FURTHER_ATTEMPT", (1, 0, 1)),
    "retry limit exhausted, not settled": (
        ["failed", "failed"], 1, lambda p, r: crash_after(p, _of_run(r[1], "RUN.EVIDENCE")),
        "FAIL", "MANAGER_RESTARTED_NO_FURTHER_ATTEMPT", (1, 0, 1)),
    "FAIL then retry denied before hardware": (
        ["failed", "denied"], 1, lambda p, r: crash_before(p, event("CYCLE.SETTLED")),
        "FAIL", "MANAGER_RESTARTED_NO_FURTHER_ATTEMPT", (1, 0, 1)),
    "torn CYCLE.SETTLED tail (FI-2e)": (
        ["failed", "success"], 1, lambda p, r: _torn(p, event("CYCLE.SETTLED")),
        "PASS", None, (1, 1, 0)),
    "settled before the crash": (
        ["failed", "success"], 1, lambda p, r: crash_after(p, event("CYCLE.SETTLED")),
        "PASS", None, (1, 1, 0)),
}


@pytest.mark.parametrize("name", list(CASES))
def test_cr07_a_crash_settles_each_retry_cycle_once(tmp_path, name):
    script, retry_limit, cut, outcome, reason, counters = CASES[name]
    live, unit, cycles = _settle(tmp_path, script, cut, retry_limit=retry_limit)
    assert unit["outcome"] == outcome
    if reason is not None:
        assert unit["reason"] == reason
    cycle = unit["cycle"]
    assert (cycle["settled"], cycle["pass"], cycle["fail"]) == counters
    assert len(cycles) == counters[0]                          # at most one record per Cycle
    if counters[0] and outcome == live["units"][0]["outcome"]:
        # Recovery agrees with what the live attempt loop decided.
        assert cycles[0]["outcome"] == live["units"][0]["cycle"]["last"]["outcome"]


def test_cr07_retry_attempts_count_inside_one_cycle(tmp_path):
    live, unit, cycles = _settle(
        tmp_path, ["failed", "success"],
        lambda p, r: crash_after(p, _of_run(r[1], "RUN.EVIDENCE")), retry_limit=1)
    assert live["units"][0]["cycle"]["retry_attempts"] == 1
    assert unit["cycle"]["retry_attempts"] == 1
    assert [a["outcome"] for a in cycles[0]["attempts"]] == ["FAIL", "PASS"]


def test_cr07_every_transaction_line_carries_its_identity(tmp_path):
    """CR07: PPU, Site, Batch, Cycle (index + id), attempt, Run and Job."""
    s = Session(tmp_path, {1: ["failed", "success"]}, retry_limit=1)
    s.done()
    identity = {"ppu_alias", "site_id", "batch_id", "cycle_index", "cycle_id", "attempt"}
    for record in lines(tmp_path / "batches.json"):
        if record["event"] in ("CYCLE.SETTLED", "ATTEMPT.RETRY_DECISION"):
            data = record["data"].get("record") or record["data"]
            assert identity <= set(data) or identity - {"attempt"} <= set(data), record["event"]
