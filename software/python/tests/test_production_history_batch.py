"""Batches, Cycle History and UNKNOWN acknowledgements answered from the
permanent production history alone (#1957, PR 1)."""
from __future__ import annotations

import pytest

from plasma_manager import production_log as pl
from plasma_manager.programming import ProgrammingError

from .event_log_fixture import crash_after, event, log_dir
from .test_acknowledged_unknown_batches import (
    ACK, latched, open_batches, preflight, restarted, unknown,
)
from .test_production_history import forget_recovery, same_text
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
        results = [data["result"] for _, text, data in lines
                   if b"RUN.RESULT" in text and data]
        assert results[0]["outcome"] == ("OUTCOME_UNKNOWN" if case == "UNKNOWN" else "FAIL")
        assert results[0]["reason"]
        if case == "FAIL":
            assert results[0]["safe_off_state"] == "VERIFIED"
        elif case.startswith("SAFE_OFF"):
            assert results[0]["safe_off_state"] == "NOT_VERIFIED"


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
