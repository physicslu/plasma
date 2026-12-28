"""Batches, Cycle History and UNKNOWN acknowledgements answered from the
permanent production history alone, and after rotation reclaimed the log
files that nothing needs (#1957)."""
from __future__ import annotations

import json

import pytest

from plasma_manager import production_log as pl
from plasma_manager.programming import ProgrammingError
from plasma_manager.programming_batch import ProgrammingBatchCoordinator

from .event_log_fixture import crash_after, event, log_dir, log_files
from .test_acknowledged_unknown_batches import (
    ACK, latched, open_batches, preflight, restarted, unknown,
)
from .test_bundle_programming_workflow import (
    ALIAS, CONFIRM_TOKEN, FakeGateway, image, make, ops_body, ops_workflow, run_once,
)
from .test_production_history import forget_recovery, same_text
from .test_programming_batch_lanes import one
from .test_programming_batch_repeat import Session, restart


# ----------------------------------------------------- what is kept, for good
SCRIPTS = {
    "PASS": (["success"], {}), "FAIL": (["failed"], {}),
    "FAIL then PASS": (["failed", "success"], {"retry_limit": 1}),
    "UNKNOWN": (["lost"], {}), "SAFE_OFF not verified": (["unsafe"], {}),
}


@pytest.mark.parametrize("case", SCRIPTS)
def test_a_batch_is_fully_answered_from_the_permanent_record(tmp_path, case):
    script, policy = SCRIPTS[case]
    s = Session(tmp_path, {1: script}, **policy)
    batch = s.done()
    before = s.batches.cycle_records(s.batch_id)
    day = s.batches.production_log._file[:8]
    day = f"{day[:4]}-{day[4:6]}-{day[6:]}"
    counts = s.batches.controller_history(day)
    s.workflow.production_log.rotate("manual")
    again = restart(s)
    lines = same_text(tmp_path)
    assert forget_recovery(tmp_path)
    after = again.cycle_records(s.batch_id)
    assert (after["records"], after["total"]) == (before["records"], before["total"])
    assert (after["missing_records"], after["missing_files"]) == (0, [])
    assert again.controller_history(day)["records"] == counts["records"]
    again.production_log.flush_pending()
    text = again.production_log.console_history(day, limit=2000)["events"]
    assert any(e["permanent_only"] for e in text)
    assert [e["seq"] for e in text] == sorted({e["seq"] for e in text})

    kept = {text.split(b" ")[4].decode(): data for _, text, data in lines}
    image = kept["RUN.ACCEPTED"]["image_sha256"]
    assert len(image) == 64
    assert kept["BATCH.ACCEPTED"]["batch"]["batch_id"] == s.batch_id
    assert not any("job_binding" in data or "open" in data for data in kept.values())
    if batch["outcome"] == "PASS":
        record, = after["records"]
        assert record["receipt"]["image_sha256"] == image
        assert record["receipt"]["safe_off"] is True
        assert kept["RUN.RESULT"] == {}                            # the Cycle record has it
    if case != "PASS":
        results = [data["set"] for _, text, data in lines
                   if b"RUN.RESULT" in text and data]
        assert len(results) == 1                                   # not the PASS after it
        assert results[0]["outcome"] == ("OUTCOME_UNKNOWN" if case == "UNKNOWN" else "FAIL")
        assert results[0]["reason"] and results[0]["steps"]
        if case == "FAIL":
            assert results[0]["receipt"]["safe_off_state"] == "VERIFIED"
        elif case.startswith("SAFE_OFF"):
            assert results[0]["receipt"]["safe_off_state"] == "NOT_VERIFIED"


def test_batch_detail_that_is_gone_says_why(tmp_path):
    s = Session(tmp_path, repeat=1)
    s.done()
    s.workflow.production_log.rotate("manual")
    again = restart(s)
    assert again.status_batch(s.batch_id)["batch"]["outcome"] == "PASS"
    again = restart(s)
    forget_recovery(tmp_path)
    with pytest.raises(ProgrammingError) as caught:
        again.status_batch(s.batch_id)
    assert (caught.value.status, caught.value.code) == (404, "programming_batch_detail_unavailable")
    with pytest.raises(ProgrammingError) as caught:
        again.status_batch("0" * 32)
    assert caught.value.code == "programming_batch_not_found"


def test_a_page_has_the_record_that_was_only_just_appended(tmp_path):
    s = Session(tmp_path, repeat=2)
    s.awaiting()
    batch = s.batches._batches[s.batch_id]
    assert len(s.batches.cycle_records(s.batch_id)["records"]) == 1    # indexed
    for n in range(2):
        with s.batches._lock:
            s.batches._emit_locked([s.batches._history_event(
                batch, batch["units"][0], "BATCH.CONTINUE",
                {"type": "probe", "batch_id": s.batch_id, "n": n})])
    page = s.batches.cycle_records(s.batch_id)
    assert (page["total"], len(page["records"]), page["missing_records"]) == (3, 3, 0)


def test_a_missing_history_file_is_reported(tmp_path):
    s = Session(tmp_path, repeat=1)
    s.done()
    name = s.workflow.production_log._file
    assert s.batches.cycle_records(s.batch_id)["missing_records"] == 0
    s.workflow.production_log.rotate("manual")
    (log_dir(tmp_path) / name).unlink()
    (tmp_path / pl.HISTORY_DIRECTORY_NAME / name).unlink()
    page = s.batches.cycle_records(s.batch_id)
    assert (page["total"], page["records"], page["missing_records"]) == (1, [], 1)


# ------------------------------------------------- UNKNOWN acknowledgement
def test_an_acknowledgement_outlives_the_recovery_file_it_was_in(tmp_path):
    """The Run's acknowledgement and the Batch's mark are two appends. A
    crash between them leaves only the Run's line to prove it."""
    h, _batch, runs = unknown(tmp_path)
    h.batches.acknowledge("z2", runs["z2", 1], ACK)
    crash_after(tmp_path, event("RUN.UNKNOWN_ACKNOWLEDGED"))
    log = pl.ProductionLog(log_dir(tmp_path / "x.json"))            # rotates only
    assert log.entities("batch")                                    # still open
    log.close()
    forget_recovery(tmp_path / "x.json")
    assert open_batches(tmp_path) == []
    preflight.check_transactions(tmp_path)
    assert not latched(restarted(tmp_path))


def test_an_unacknowledged_unknown_stays_blocked_without_old_files(tmp_path):
    h, _batch, _runs = unknown(tmp_path)
    h.workflow.production_log.rotate("manual")
    forget_recovery(tmp_path / "x.json")
    assert len(open_batches(tmp_path)) == 1
    assert latched(restarted(tmp_path))


# --------------------- what #1956 proves about a Job, and what an UNKNOWN blocks
@pytest.mark.parametrize("state", ["cancelled", "timeout"])
@pytest.mark.parametrize("mode, change, shown, kind", [
    ("failed_safe", {}, "VERIFIED", "FAILED_SAFE_OFF_VERIFIED"),
    ("denied", {}, "NOT_TOUCHED", "PRE_HARDWARE_DENIED"),
    ("failed_safe", {"safety": None}, "NOT_VERIFIED", None)])
def test_the_safety_proof_of_an_ended_job_is_kept(tmp_path, state, mode, change, shown, kind):
    workflow, _c, _g = ops_workflow(tmp_path, job_final=state,
                                    worker_refusal={"mode": mode, **change})
    plan = workflow.plan(ALIAS, ops_body(["erase", "program", "verify"]))["plan"]
    run = workflow.start(ALIAS, {"plan_id": plan["plan_id"], "confirm": CONFIRM_TOKEN})["run"]
    run = workflow.run_status(ALIAS, run["run_id"])["run"]
    workflow.production_log.flush_pending()
    result, = [data["set"] for _, text, data in same_text(tmp_path) if b" RUN.RESULT " in text]
    assert (result["outcome"], result["reason"]) == (run["outcome"], run["reason"])
    assert result["outcome"] == "FAIL"
    kept = result["receipt"]
    assert kept["safe_off_state"] == run["receipt"]["safe_off_state"] == shown
    assert (kept["site_safety"] or {}).get("class") == kind


def test_a_batch_beside_an_unknown_site_is_kept_and_counted_once(tmp_path):
    h, batch, runs = unknown(tmp_path, sites=(1, 2, 3), unknown_sites=(1,))
    h.gateways["z2"].unknown.clear()
    h.done.clear()
    h.start([one("z2", 1, 2, 3)])
    again = h.finish()
    held = again["units"][0]
    assert (held["outcome"], held["reason"]) == (
        "BLOCKED", "ADMISSION_OUTCOME_UNKNOWN_UNRESOLVED")
    ids = [batch["batch_id"], again["batch_id"]]

    def cycles(batches):
        pages = [batches.cycle_records(i) for i in ids]
        assert all((p["missing_records"], p["missing_files"]) == (0, []) for p in pages)
        # A Batch read from history also lists the Site that was held (no Cycle).
        return [[r for r in p["records"] if r["type"] == "cycle"] for p in pages]
    before = cycles(h.batches)
    h.workflow.production_log.rotate("manual")
    same_text(tmp_path / "x.json")
    assert forget_recovery(tmp_path / "x.json")

    new = restarted(tmp_path)
    assert cycles(new) == before
    passed = [r["cycle_id"] for page in before for r in page if r["outcome"] == "PASS"]
    assert len(passed) == len(set(passed)) == 4
    # Without the old files: still only the Site of the unknown is held.
    asks = new.workflow._unknown_latched
    assert asks("z2", 1, "new").run_id == runs["z2", 1]
    assert asks("z2", 2, "new") is None
    assert asks("z2", 2) is not None and asks("z2", 2, ids[0]) is not None
    new.acknowledge("z2", runs["z2", 1], ACK)
    assert asks("z2", 1, "new") is None


# --------------------------------------------- after rotation deleted log files
def rotations(log, count=5):
    for _ in range(count):
        log.rotate("manual")
    return {path.name for path in log_files(log.directory)}


def failures(directory):
    """The full detail of every result that is not PASS, by event number."""
    return {record["seq"]: pl._pick(record["data"], pl.KEPT_FAILURE)
            for path in log_files(directory) for _, _, record in pl.iter_lines(path)
            if record["event"] in ("RUN.RESULT", "RUN.EVIDENCE", "RUN.SUBMIT_UNANSWERED")
            and " PASS" not in record["line"]}


@pytest.mark.parametrize("case", [c for c in SCRIPTS if c != "PASS"])
def test_every_failed_attempt_keeps_its_evidence_after_the_log_is_gone(tmp_path, case):
    script, policy = SCRIPTS[case]
    s = Session(tmp_path, {1: script}, **policy)
    batch = s.done()
    log = s.workflow.production_log
    whole = failures(log.directory)
    if case == "UNKNOWN":
        unit, = batch["units"]
        s.batches.acknowledge(unit["ppu_alias"], unit["attempts"][-1]["run_id"], ACK)
    # The PPU's exact Job is there, as RUN.EVIDENCE: the base of its ACK (#1987).
    raw = [d.get("ppu_job") or (d.get("evidence") or {}).get("job") for d in whole.values()]
    assert [job["job_id"] for job in raw if job] == ([] if case == "UNKNOWN" else [
        next(d["set"]["job"]["job_id"] for d in whole.values() if "set" in d)])
    assert any("evidence" in d for d in whole.values()) == (case != "UNKNOWN")
    assert not any("ppu_job" in d for d in whole.values())
    name = log._file
    assert name not in rotations(log)
    assert failures(log.history) == whole


@pytest.mark.parametrize("case", ["PASS", "FAIL", "FAIL then PASS", "SAFE_OFF not verified"])
def test_a_settled_batch_is_reclaimed_and_its_history_is_the_same(tmp_path, case):
    script, policy = SCRIPTS[case]
    s = Session(tmp_path, {1: script}, **policy)
    s.done()
    log = s.workflow.production_log
    name = log._file
    before = s.batches.cycle_records(s.batch_id)
    left = rotations(log)
    assert name not in left and len(left) == 2
    same = s.batches.cycle_records(s.batch_id)
    assert (same["records"], same["missing_records"]) == (before["records"], 0)
    posts = len(s.gateway.posts)
    again = restart(s)
    after = again.cycle_records(s.batch_id)
    assert (after["records"], after["total"]) == (before["records"], before["total"])
    assert (after["missing_records"], after["missing_files"]) == (0, [])
    with pytest.raises(ProgrammingError) as caught:
        again.status_batch(s.batch_id)
    assert caught.value.code == "programming_batch_detail_unavailable"
    assert len(s.gateway.posts) == posts                           # nothing is sent again


def test_an_unknown_keeps_its_files_until_it_is_acknowledged(tmp_path):
    h, _batch, runs = unknown(tmp_path)
    run = runs["z2", 1]
    log = h.workflow.production_log
    first = log.first_file("run", run)
    assert first in rotations(log)
    again = restarted(tmp_path)
    log = again.workflow.production_log
    assert first in rotations(log)
    assert latched(again) and len(open_batches(tmp_path)) == 1
    again.acknowledge("z2", run, ACK)
    assert first not in rotations(log)
    assert not latched(again)
    new = restarted(tmp_path)
    assert not latched(new) and open_batches(tmp_path) == []
    assert len(h.gateways["z2"].posts) == 1


def test_a_pending_ack_keeps_its_evidence_until_the_ppu_answered(tmp_path):
    gateway = FakeGateway(image=image())
    workflow, _, _ = make(tmp_path, gateway=gateway)
    relay, sent, lost = gateway.relay, [], [True]

    def transport(method, path, **kwargs):
        if method == "POST" and path.endswith("/evidence-ack"):
            sent.append(json.loads(kwargs["body"]))
            if lost[0]:
                raise TimeoutError("ACK response lost")
        return relay(method, path, **kwargs)
    gateway.relay = transport
    _, run = run_once(workflow)
    needed = {workflow.production_log.first_file("run", run["run_id"]),
              workflow._runs[run["run_id"]].evidence_ref["file"]}
    assert needed <= rotations(workflow.production_log)
    again, _, _ = make(tmp_path, gateway=gateway)
    ProgrammingBatchCoordinator(again, journal_path=tmp_path / "batches.json")  # as at every start
    assert needed <= rotations(again.production_log)
    lost[0] = False
    again.retry_terminal_evidence_acks(again._record(ALIAS).endpoint)
    assert again._runs[run["run_id"]].receipt["evidence_ack_pending"] is False
    assert len({json.dumps(body, sort_keys=True) for body in sent}) == 1   # the same proof
    assert not needed & rotations(again.production_log)
    assert len(gateway.posts) == 1


def test_a_paused_batch_goes_on_after_its_first_files_are_gone(tmp_path):
    """The whole open Batch is in every LOG.OPEN."""
    s = Session(tmp_path, repeat=2)
    s.awaiting()
    log = s.workflow.production_log
    name = log._file
    assert name not in rotations(log)
    s.cont()
    batch = s.done()
    assert batch["outcome"] == "PASS"
    assert s.batches.cycle_records(s.batch_id)["missing_records"] == 0
    assert len({r["cycle_id"] for r in s.ledger("cycle")}) == len(s.ledger("cycle")) == 2
