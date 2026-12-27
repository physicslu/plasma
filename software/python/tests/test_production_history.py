"""The permanent production history beside the recovery log (#1957, PR 1).

``production-history/`` holds the text of every event and the JSON that
Production History needs. It never leads ``production-log/``, a crash never
loses or repeats a line, and it answers the history once a recovery file is
gone. Nothing here lets the Manager delete a file: the tests remove files to
stand for it (the user today, a later change perhaps).
"""
from __future__ import annotations

import errno
import json
import os
import shutil

import pytest

from plasma_manager import production_log as pl

from .event_log_fixture import log_dir, log_files
from .test_manager_event_log import Clock, new_run, opened, set_run


def parts(directory):
    """``(file, text, JSON)`` of every line under a directory."""
    result = []
    for path in log_files(directory):
        for line in path.read_bytes().splitlines(keepends=True):
            assert line.endswith(b"\n")
            text, data = line.split(b"\t")
            result.append((path.name, text, json.loads(data)))
    return result


def same_text(root):
    """The permanent record has every event of the log, once, in order."""
    own = log_dir(root)
    kept = parts(own.with_name(pl.HISTORY_DIRECTORY_NAME))
    names = {name for name, _, _ in kept}
    assert [k[:2] for k in kept] == [k[:2] for k in parts(own) if k[0] in names]
    seqs = [int(text.split(b" ")[1]) for _, text, _ in kept]
    assert seqs == sorted(set(seqs))
    return kept


def forget_recovery(root):
    """Every recovery file older than the active one is gone."""
    own = log_dir(root)
    names = [path.name for path in log_files(own)][:-1]
    for name in names:
        (own / name).unlink()
    return names


def filled(tmp_path, **kwargs):
    log = opened(tmp_path, Clock(), **kwargs)
    log.append([new_run("r1")], barrier=True)
    log.append([set_run("r1", state="a"), set_run("r1", state="b")])       # a group
    log.append([pl.event("CYCLE.SETTLED", "c1", category="DAT",
                         record={"type": "probe", "batch_id": "b1", "n": 1})], barrier=True)
    return log


# --------------------------------------------------------- the two files
def test_every_text_is_kept_and_only_after_it_is_durable(tmp_path):
    log = filled(tmp_path)
    kept = log.history / log._file
    before = kept.read_bytes()
    log.append([set_run("r1", state="pending")])
    assert kept.read_bytes() == before                             # not durable: not there
    log.flush_pending()
    assert kept.read_bytes().startswith(before) and len(kept.read_bytes()) > len(before)
    log.rotate("manual")
    log.append([set_run("r1", state="next")], barrier=True)
    records = same_text(tmp_path)
    assert {name for name, _, _ in records} == {p.name for p in log_files(log.directory)}
    assert [data for _, text, data in records if b"RUN.UPDATE" in text] == [{}] * 4
    assert all("open" not in data for _, _, data in records)
    log.verify_durable()


def test_one_more_write_and_no_more_fsync_per_barrier(tmp_path, monkeypatch):
    log = filled(tmp_path)
    calls = []
    real = os.fsync
    monkeypatch.setattr(pl.os, "fsync", lambda fd: (calls.append(fd), real(fd))[1])
    for n in range(5):
        log.append([set_run("r1", state=str(n))], barrier=True)
    assert calls == [log._fd] * 5


@pytest.mark.parametrize("damage", ["torn", "every byte", "zeros", "garbage", "empty", "missing",
                                     "directory missing"])
def test_start_up_completes_the_permanent_record_after_any_crash(tmp_path, damage):
    """It is not fsynced: after a power loss any end of its newest file may
    be missing or unwritten. Start-up restores exactly the same bytes."""
    log = filled(tmp_path)
    name = log._file
    log.close()
    kept = tmp_path / pl.HISTORY_DIRECTORY_NAME / name
    whole = kept.read_bytes()
    cuts = range(0, len(whole), 7) if damage == "every byte" else [len(whole) - 30]
    for cut in cuts:
        copy = tmp_path / f"case-{cut}"
        shutil.copytree(tmp_path / "production-log", copy / "production-log")
        shutil.copytree(tmp_path / pl.HISTORY_DIRECTORY_NAME, copy / pl.HISTORY_DIRECTORY_NAME)
        target = copy / pl.HISTORY_DIRECTORY_NAME / name
        if damage == "directory missing":
            shutil.rmtree(target.parent)
        elif damage == "missing":
            target.unlink()
        else:
            tail = {"zeros": bytes(30), "garbage": b"\xff\n\x00\tz\n" * 9}.get(damage, b"")
            target.write_bytes((b"" if damage == "empty" else whole[:cut]) + tail)
        again = pl.ProductionLog(copy / "production-log", clock=Clock("2026-12-15T10:01:00+00:00"))
        assert target.read_bytes() == whole
        same_text(copy)
        assert len(list(again.scan(events=("CYCLE.SETTLED",)))) == 1       # never twice
        again.close()


def test_a_torn_recovery_tail_is_in_neither_file(tmp_path):
    log = filled(tmp_path)
    log.close()
    path = log_files(log.directory)[-1]
    with path.open("ab") as stream:
        stream.write(b"2026-12-15T10:00:00+00:00 9 INFO DAT CYCLE.SETTLED torn")
    again = opened(tmp_path, Clock("2026-12-15T10:01:00+00:00"))
    assert again.tail_uncertain
    kept = b"".join(p.read_bytes() for p in log_files(again.history))
    assert b"torn" not in kept
    assert len(list(again.scan(events=("CYCLE.SETTLED",)))) == 1


@pytest.mark.parametrize("stage", ["before HEAD", "after HEAD"])
def test_a_crash_inside_a_rotation_loses_and_repeats_nothing(tmp_path, monkeypatch, stage):
    log = filled(tmp_path)

    def crash(*_args):
        raise OSError(errno.EIO, "crash")
    with monkeypatch.context() as patch:
        if stage == "before HEAD":
            patch.setattr(pl, "_atomic_write", crash)
        else:
            patch.setattr(log, "_open_history", crash)
        with pytest.raises(pl.ProductionLogError):
            log.rotate("manual")
    log.close()
    again = opened(tmp_path, Clock("2026-12-15T10:01:00+00:00"))
    assert again.entities("run")["r1"]["state"] == "b"
    same_text(tmp_path)
    assert {p.name for p in log_files(again.history)} == {p.name for p in log_files(again.directory)}


@pytest.mark.parametrize("lost", ["lines", "newest file", "whole log"])
def test_a_recovery_log_that_lost_durable_events_is_refused(tmp_path, lost):
    """Those events may include a submission: never decide without them."""
    log = filled(tmp_path)
    if lost == "newest file":
        head = (log.directory / pl.HEAD_NAME).read_bytes()
        log.rotate("manual")
        (log.directory / pl.HEAD_NAME).write_bytes(head)
    log.close()
    path = log_files(log.directory)[-1]
    if lost == "lines":
        path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-1]))
    elif lost == "newest file":
        path.unlink()
    else:
        shutil.rmtree(log.directory)
    before = {p.name: p.read_bytes() for p in log_files(tmp_path / pl.HISTORY_DIRECTORY_NAME)}
    with pytest.raises(pl.ProductionLogError) as caught:
        opened(tmp_path, Clock("2026-12-15T10:01:00+00:00"))
    assert caught.value.code == ("PRODUCTION_LOG_MISSING" if lost == "whole log"
                                 else "PRODUCTION_HISTORY_AHEAD")
    assert before == {p.name: p.read_bytes()
                      for p in log_files(tmp_path / pl.HISTORY_DIRECTORY_NAME)}


# ------------------------------------------------------------ live failures
@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EIO])
def test_a_failed_permanent_write_latches_and_restart_completes_it(tmp_path, monkeypatch, code):
    log = filled(tmp_path)
    real, kept_fd = os.write, log._kept_fd

    def fail(fd, data):
        if fd == kept_fd:
            real(fd, bytes(data[:5]))
            raise OSError(code, os.strerror(code))
        return real(fd, data)
    with monkeypatch.context() as patch:
        patch.setattr(pl.os, "write", fail)
        with pytest.raises(pl.ProductionLogError):
            log.append([set_run("r1", "RUN.RESULT", outcome="FAIL")], barrier=True)
    assert log.failure() == log.admission_refusal() == "PRODUCTION_HISTORY_WRITE_OSError"
    for refused in (log.verify_durable,                             # what an ACK asks first
                    lambda: log.append([new_run("r2")])):
        with pytest.raises(pl.ProductionLogError):
            refused()
    log.close()
    again = opened(tmp_path, Clock("2026-12-15T10:01:00+00:00"))
    assert again.entities("run")["r1"]["outcome"] == "FAIL"        # it was durable
    assert sum(b"RUN.RESULT" in text for _, text, _ in same_text(tmp_path)) == 1


def test_an_event_whose_fsync_failed_is_never_in_the_permanent_record(tmp_path, monkeypatch):
    log = filled(tmp_path)
    before = (log.history / log._file).read_bytes()

    def fail(_fd):
        raise OSError(errno.EIO, "fsync")
    with monkeypatch.context() as patch:
        patch.setattr(pl.os, "fsync", fail)
        with pytest.raises(pl.ProductionLogError):
            log.append([set_run("r1", "RUN.RESULT", outcome="PASS")], barrier=True)
    log.close()
    assert (log.history / log._file).read_bytes() == before


@pytest.mark.parametrize("damage", ["unlink", "replace", "append"])
def test_a_changed_permanent_file_blocks_new_work_and_ack(tmp_path, damage):
    log = filled(tmp_path)
    path = log.history / log._file
    try:
        if damage == "unlink":
            path.unlink()
        elif damage == "replace":
            other = path.with_suffix(".other")
            other.write_bytes(path.read_bytes())
            os.replace(other, path)
        else:
            with path.open("ab") as stream:
                stream.write(b"x")
    except PermissionError:
        assert os.name == "nt"                                      # held open by the writer
        return
    assert log.admission_refusal() == "PRODUCTION_HISTORY_FILE_CHANGED"
    with pytest.raises(pl.ProductionLogError):
        log.verify_durable()


# ------------------------------------------------- upgrade and downgrade
def older_manager(tmp_path, clock, run):
    """The Manager before #1957 on the same state: it knows one directory."""
    log = pl.ProductionLog.__new__(pl.ProductionLog)
    real = pl.HISTORY_DIRECTORY_NAME, pl.DIRECTORY_NAME
    pl.DIRECTORY_NAME = "not this one"                              # no permanent record
    try:
        log.__init__(tmp_path / "production-log", clock=clock)
        assert log.history is None
        log.append([new_run(run)], barrier=True)
        log.append([pl.event("CYCLE.SETTLED", run, category="DAT",
                             record={"type": "probe", "batch_id": run})], barrier=True)
        log.close()
    finally:
        pl.HISTORY_DIRECTORY_NAME, pl.DIRECTORY_NAME = real


def test_upgrade_downgrade_and_upgrade_again_keep_one_history(tmp_path):
    clock = Clock()

    def tick():
        clock.advance(minutes=1)
        return clock
    older_manager(tmp_path, tick(), "old-1")
    older_manager(tmp_path, tick(), "old-2")
    first = opened(tmp_path, tick())
    first.append([pl.event("CYCLE.SETTLED", "new", category="DAT",
                           record={"type": "probe", "batch_id": "new"})], barrier=True)
    first.close()
    # A crash of the new Manager, then the older one runs again.
    kept = log_files(tmp_path / pl.HISTORY_DIRECTORY_NAME)[-1]
    kept.write_bytes(kept.read_bytes()[:-20])
    older_manager(tmp_path, tick(), "old-3")
    older_manager(tmp_path, tick(), "old-4")
    log = opened(tmp_path, tick())
    found = [line["data"]["record"]["batch_id"] for line in log.scan(events=("CYCLE.SETTLED",))]
    assert found == ["old-1", "old-2", "new", "old-3", "old-4"]
    assert set(log.entities("run")) == {"old-1", "old-2", "old-3", "old-4"}
    assert log.missing_files(None) == []
    same_text(tmp_path)
    # The file from before the upgrade has no permanent copy: it stays the
    # only record, and it is still read.
    names = [p.name for p in log_files(log.directory)]
    assert [n for n in names if not (log.history / n).exists()] == names[:1]


def attempt(state, **kwargs):
    return {"attempt": 1, "state": state, "error": None, **kwargs}


@pytest.mark.parametrize("outcome", ["FAIL", "OUTCOME_UNKNOWN", "BLOCKED", "CANCELLED"])
def test_a_result_that_is_not_pass_is_kept_whole(outcome):
    change = {"outcome": outcome, "reason": "R", "job": {"job_id": "j", "stage": "programming"},
              "steps": [{"step": "PREFLIGHT"}],
              "receipt": {"error": {"error_code": "E7002", "context": {"rx": "00ff"}},
                          "expected_image_size": 65536}}
    assert pl.kept_data("RUN.RESULT", {"entity": "run", "key": "r", "set": change}) == {"set": change}
    evidence = {"outcome": outcome, "job": {"attempt_history": [], "stage_events": ["x"] * 9}}
    assert pl.kept_data("RUN.EVIDENCE", {"entity": "run", "key": "r", "ref": "evidence_ref",
                                         "evidence": evidence, "evidence_sha256": "d"}) == {
        "evidence": evidence, "evidence_sha256": "d"}


def test_a_pass_keeps_its_summary_unless_an_attempt_failed():
    assert pl.kept_data("RUN.RESULT", {"set": {"outcome": "PASS", "receipt": {"x": 1}}}) == {}
    good = {"outcome": "PASS", "job": {"attempt_history": [attempt("success")], "stage_events": ["x"]}}
    assert pl.kept_data("RUN.EVIDENCE", {"evidence": good, "evidence_sha256": "d"}) == {}
    repaired = {"outcome": "PASS", "job": {"attempt_history": [
        attempt("failed", error={"error_code": "E1", "context": {"rx": "00"}}), attempt("success")]}}
    data = {"evidence": repaired, "evidence_sha256": "d"}
    assert pl.kept_data("RUN.EVIDENCE", data) == data


def test_other_failure_details_are_kept_whole():
    steps = {"steps": [{"step": "JOB_SUBMIT", "result": "UNANSWERED", "error": "timeout"}]}
    assert pl.kept_data("RUN.SUBMIT_UNANSWERED", {"entity": "run", "set": steps}) == {"set": steps}
    bad = {"evidence_ref": {"file": "f"}, "reason": "digest"}
    assert pl.kept_data("RUN.EVIDENCE_INVALID", {"run_id": "r", **bad}) == bad
    for result in ("PASS", "BLOCKED"):
        change = {"resource_activation": {"p": {"result": result, "steps": [1]}}}
        assert pl.kept_data("BATCH.RESOURCE_ACTIVATION", {"set": change}) == (
            {} if result == "PASS" else {"set": change})
    assert pl.kept_data("RUN.SUBMITTED", {"set": {"job": {}}}) == {}
