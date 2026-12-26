"""Host-only regression for the unified Controller event log (UEL-01).

One line per event: ``<at> <seq> <SEV> <CAT> <EVENT> <summary>\\t<json>``.
The Console shows the same line; recovery folds the open entities from the
recovery file. These tests own the format, durability, recovery and file
rules; workflow and Batch tests own the transaction semantics.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta

import pytest

from plasma_manager import production_log as pl

from .event_log_fixture import crash_history, log_files


class Clock:
    def __init__(self, start="2026-12-15T10:00:00+00:00"):
        self.now = datetime.fromisoformat(start)

    def __call__(self):
        return self.now

    def advance(self, **delta):
        self.now += timedelta(**delta)


class Monotonic:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def opened(tmp_path, clock=None, **kwargs):
    return pl.ProductionLog(tmp_path / "production-log", clock=clock or Clock(), **kwargs)


def new_run(run_id, **fields):
    return pl.event("RUN.ACCEPTED", f"RUN {run_id} ACCEPTED", category="PPU",
                    entity="run", key=run_id,
                    new={"run_id": run_id, "outcome": None, "state": "accepted",
                         "updated_at": None, **fields})


def set_run(run_id, name="RUN.UPDATE", close=False, **fields):
    data = {"entity": "run", "key": run_id, "set": fields}
    if close:
        data["close"] = True
    return pl.event(name, f"RUN {run_id} {' '.join(sorted(fields))}",
                    category="PPU", **data)


def active(log):
    return log.directory / log._file


# --------------------------------------------------------------- the line
def test_one_line_one_tab_ascii_summary_and_single_parser():
    line = pl.format_line("2026-12-15T10:00:00+00:00", 7, "WARN", "PPU", "RUN.RESULT",
                          "Site 1 FAIL\tbad\nline é", {"b": "é\t", "a": 1})
    assert line.count(b"\t") == 1 and line.endswith(b"\n")
    line.decode("ascii")
    record = pl.parse_line(line[:-1])
    assert record["summary"] == "Site 1 FAIL bad line \\u00e9"
    assert record["data"] == {"a": 1, "b": "é\t"}           # JSON is exact
    assert line.split(b"\t")[1].startswith(b'{"a":1,"b":')      # sorted, compact
    for bad in (b"no tab", line[:-1] + b"\tx", b"2026 1 INFO SYS LOG.OPEN x\t[1]"):
        with pytest.raises(ValueError):
            pl.parse_line(bad)


def test_entity_lines_fold_and_updated_at_comes_from_the_line(tmp_path):
    clock = Clock()
    log = opened(tmp_path, clock)
    log.append([new_run("r1")], barrier=True)
    clock.advance(seconds=5)
    log.append([set_run("r1", state="running")])
    log.append([pl.event("RUN.STEP", "r1 step", entity="run", key="r1",
                         append={"steps": {"step": "erase"}})])
    run = log.entities("run")["r1"]
    assert run["state"] == "running" and run["steps"] == [{"step": "erase"}]
    assert run["updated_at"] == clock.now.isoformat()
    assert all('"updated_at"' not in line for line in active(log).read_text().splitlines()[2:])
    log.append([set_run("r1", "RUN.RESULT", close=True, outcome="PASS")], barrier=True)
    assert log.entities("run") == {}
    log.close()
    assert opened(tmp_path).entities("run") == {}


# ------------------------------------------------------------ durability
def test_only_barriers_fsync_and_a_group_is_one_write_and_one_fsync(tmp_path):
    log = opened(tmp_path)
    base = log.stats["fsync_calls"]
    log.append([new_run("r1")])
    assert log.stats["fsync_calls"] == base
    assert log.console()["durable_seq"] < log.console()["last_seq"]
    writes = log.stats["write_calls"]
    log.append([set_run("r1", state="a"), new_run("r2"), new_run("r3")], barrier=True)
    assert log.stats["fsync_calls"] == base + 1
    assert log.stats["write_calls"] == writes + 1
    page = log.console()
    assert page["durable_seq"] == page["last_seq"]
    groups = [pl.parse_line(line.encode())["data"].get("group")
              for line in active(log).read_text().splitlines()]
    assert groups[-3:] == [[groups[-3][0], 3]] * 3


def test_pending_lines_flush_by_age_poller_rotation_and_close(tmp_path):
    """CR09: no flush thread; the next append past FLUSH_MAX_AGE_S, the
    poller's flush_pending, rotation and close make pending lines durable."""
    mono = Monotonic()
    log = opened(tmp_path, monotonic=mono)
    base = log.stats["fsync_calls"]
    log.append([new_run("r1")])
    assert log.oldest_pending_age_s() == 0
    mono.now += pl.FLUSH_MAX_AGE_S / 2
    log.append([set_run("r1", state="b")])
    assert log.stats["fsync_calls"] == base
    assert log.oldest_pending_age_s() == pl.FLUSH_MAX_AGE_S / 2
    mono.now += pl.FLUSH_MAX_AGE_S
    log.append([set_run("r1", state="c")])                         # past the age: synced
    assert log.stats["fsync_calls"] == base + 1
    assert log.oldest_pending_age_s() is None
    log.append([set_run("r1", state="d")])
    assert log.flush_pending() is True and log.flush_pending() is False
    log.append([set_run("r1", state="e")])
    log.rotate("manual")
    assert log.console()["durable_seq"] == log.console()["last_seq"]
    log.append([set_run("r1", state="f")])
    log.close()
    assert opened(tmp_path).entities("run")["r1"]["state"] == "f"


# --------------------------------------------------------------- recovery
def test_a_torn_final_line_is_tail_uncertain_and_never_appended_to(tmp_path):
    """T3: an unterminated tail is not applied, and recovery says so."""
    log = opened(tmp_path)
    log.append([new_run("r1")], barrier=True)
    path = active(log)
    log.close()
    with path.open("ab") as stream:
        stream.write(b"2026-12-15T10:00:01+00:00 99 INFO PPU RUN.INTENT RUN r1")
    again = opened(tmp_path)
    assert again.tail_uncertain and again.tail_bytes > 0
    assert again.entities("run")["r1"]["state"] == "accepted"
    opening = pl.parse_line(active(again).read_bytes().splitlines()[0])
    assert opening["severity"] == "ERROR"
    assert opening["data"]["recovery_mode"] == "CONSERVATIVE"
    assert opening["data"]["tail_bytes_not_applied"] == again.tail_bytes
    assert not path.read_bytes().endswith(b"\n")                  # a new file took the writes


def test_an_incomplete_group_is_never_half_applied(tmp_path):
    log = opened(tmp_path)
    log.append([new_run("r1")], barrier=True)
    log.append([set_run("r1", state="intent"), new_run("r2")], barrier=True)
    path = active(log)
    log.close()
    lines = path.read_bytes().split(b"\n")
    path.write_bytes(b"\n".join(lines[:-2]) + b"\n")               # first line of the group
    crash_history(path.parent)
    again = opened(tmp_path)
    assert again.tail_uncertain
    assert again.entities("run") == {"r1": again.entities("run")["r1"]}
    assert again.entities("run")["r1"]["state"] == "accepted"


@pytest.mark.skipif(os.name != "nt", reason="native Windows file metadata")
def test_windows_named_and_open_log_stamp_match_after_append(tmp_path):
    path = tmp_path / "test.log"
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL | os.O_BINARY
    line = pl.format_line("2026-12-15T10:00:00+00:00", 1, "INFO", "SYS", "LOG.OPEN", "test", {})
    with os.fdopen(os.open(path, flags, 0o600), "wb") as handle:
        first = pl.ProductionLog._file_stamp(pl._stat_named_file(path))
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
        current = pl.ProductionLog._file_stamp(os.fstat(handle.fileno()))
        assert current == pl.ProductionLog._file_stamp(pl._stat_named_file(path))
        assert current[:2] == first[:2] and current[1] != 0
        assert current[2] == len(line) and current[-1] == 1


@pytest.mark.parametrize("damage", ["middle", "last_complete", "gap"])
def test_corruption_inside_the_log_refuses_recovery(tmp_path, damage):
    """T1 (Rev.2.1): a bad line that is not a torn tail is never skipped -
    not even the last newline-terminated line, which may be a durable
    RUN.INTENT damaged by storage."""
    log = opened(tmp_path)
    log.append([new_run("r1")], barrier=True)
    log.append([set_run("r1", state="a")], barrier=True)
    log.append([set_run("r1", state="b")], barrier=True)
    path = active(log)
    log.close()
    lines = path.read_bytes().split(b"\n")                        # last item is b""
    if damage == "middle":
        lines[-4] = b"garbage"
    elif damage == "last_complete":
        lines[-2] = lines[-2][: len(lines[-2]) // 2]               # cut, newline kept
    else:
        del lines[-3]
    path.write_bytes(b"\n".join(lines))
    with pytest.raises(pl.ProductionLogError) as caught:
        opened(tmp_path)
    assert caught.value.code == "PRODUCTION_LOG_CORRUPT"


def test_external_deletion_of_head_or_recovery_file_fails_closed(tmp_path):
    log = opened(tmp_path)
    log.append([new_run("r1")], barrier=True)
    log.close()
    head = tmp_path / "production-log" / pl.HEAD_NAME
    saved = head.read_bytes()
    head.unlink()
    with pytest.raises(pl.ProductionLogError) as caught:
        opened(tmp_path)
    assert caught.value.code == "PRODUCTION_LOG_HEAD_MISSING"
    head.write_bytes(saved)
    log_files(tmp_path / "production-log")[-1].unlink()
    with pytest.raises(pl.ProductionLogError) as caught:
        opened(tmp_path)
    assert caught.value.code == "PRODUCTION_LOG_FILE_MISSING"


def test_an_interrupted_first_startup_is_still_fresh(tmp_path):
    log = opened(tmp_path)
    log.close()
    (tmp_path / "production-log" / pl.HEAD_NAME).unlink()
    # The permanent record is written after HEAD: with one this is a loss.
    with pytest.raises(pl.ProductionLogError, match="PRODUCTION_LOG_MISSING"):
        opened(tmp_path)
    for path in (tmp_path / pl.HISTORY_DIRECTORY_NAME).iterdir():
        path.unlink()
    assert opened(tmp_path).fresh


def test_an_interrupted_rotation_recovers_from_the_newest_complete_open(tmp_path):
    """Rotation interrupted after LOG.OPEN, before HEAD: the new file's
    LOG.OPEN carries the whole open set. Before LOG.OPEN: the old file."""
    clock = Clock()
    log = opened(tmp_path, clock)
    log.append([new_run("r1")], barrier=True)
    directory = log.directory
    head = (directory / pl.HEAD_NAME).read_bytes()
    clock.advance(seconds=1)
    log.rotate("manual")
    log.close()
    (directory / pl.HEAD_NAME).write_bytes(head)                  # HEAD update lost
    clock.advance(seconds=1)
    again = opened(tmp_path, clock)
    assert again.entities("run")["r1"]["state"] == "accepted"
    newest = log_files(directory)[-1]
    again.close()
    clock.advance(seconds=1)
    torn = directory / "20261215_100010.log"
    torn.write_bytes(newest.read_bytes()[:40])                    # LOG.OPEN torn
    assert opened(tmp_path, clock).entities("run")["r1"]["state"] == "accepted"


# --------------------------------------------------------- live failures
@pytest.mark.parametrize("damage", ["unlink", "replace", "same_inode", "head"])
def test_live_external_log_damage_blocks_new_work_and_ack(tmp_path, damage):
    log = opened(tmp_path)
    log.append([new_run("r1")], barrier=True)
    path = active(log)
    if damage in ("unlink", "replace"):
        try:
            if damage == "unlink":
                path.unlink()
            else:
                replacement = path.with_suffix(".replacement")
                replacement.write_bytes(path.read_bytes())
                os.replace(replacement, path)
        except PermissionError:
            if os.name != "nt":
                raise
            # NTFS may deny name mutation while the writer holds it open.
            log.verify_durable()
            assert log.entities("run")["r1"]["state"] == "accepted"
            return
    elif damage == "same_inode":
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1000000000))
    else:
        (log.directory / pl.HEAD_NAME).unlink()
    expected = ("PRODUCTION_LOG_HEAD_CHANGED" if damage == "head"
                else "PRODUCTION_LOG_ACTIVE_FILE_CHANGED")
    assert log.admission_refusal() == expected
    for action in (log.verify_durable, log.rotate,
                   lambda: log.append([set_run("r1", state="x")], barrier=True)):
        with pytest.raises(pl.ProductionLogError) as caught:
            action()
        assert caught.value.code == expected
    assert log.entities("run")["r1"]["state"] == "accepted"


def test_our_own_pending_appends_are_not_external_changes(tmp_path):
    log = opened(tmp_path)
    log.append([new_run("r1")])
    log.append([set_run("r1", state="a")])
    assert log.admission_refusal() is None
    log.verify_durable()


@pytest.mark.parametrize("stage,code", [("write", errno.ENOSPC), ("write", errno.EIO),
                                         ("fsync", errno.EIO)])
def test_a_failed_append_latches_and_never_changes_durable_state(tmp_path, monkeypatch,
                                                                stage, code):
    """Storage I/O failure (FI-3): never retried, nothing further written."""
    log = opened(tmp_path)
    log.append([new_run("r1")], barrier=True)
    before = active(log).read_bytes()
    real_write = os.write

    def fail(fd, data=None):
        if stage == "write":
            real_write(fd, bytes(data[:10]))
        raise OSError(code, os.strerror(code))

    with monkeypatch.context() as patch:
        patch.setattr(pl.os, stage, fail)
        with pytest.raises(pl.ProductionLogError):
            log.append([set_run("r1", state="x")], barrier=True)
    if stage == "write":
        assert active(log).read_bytes() == before                 # partial append undone
        assert log.entities("run")["r1"]["state"] == "accepted"
    assert log.failure() == ("PRODUCTION_LOG_STORAGE_FULL" if code == errno.ENOSPC
                             else f"PRODUCTION_LOG_{stage.upper()}_OSError")
    assert log.admission_refusal() == log.failure()
    with pytest.raises(pl.ProductionLogError):
        log.append([new_run("r2")])                               # latched: fail closed


def test_low_free_space_refuses_new_work_but_keeps_writing_evidence(tmp_path):
    free = {"bytes": 10**12}
    log = opened(tmp_path, free_bytes=lambda _path: free["bytes"])
    assert log.admission_refusal() is None
    free["bytes"] = pl.DEFAULT_MIN_FREE_BYTES - 1
    assert log.admission_refusal() == "PRODUCTION_LOG_STORAGE_LOW"
    log.append([new_run("r1")], barrier=True)                     # in-flight evidence lands


def test_a_record_over_the_hard_limit_is_refused(tmp_path, monkeypatch):
    log = opened(tmp_path)
    monkeypatch.setattr(pl, "MAX_RECORD_BYTES", 1024)
    with pytest.raises(pl.ProductionLogError) as caught:
        log.append([new_run("r1", blob="x" * 2048)])
    assert caught.value.code == "PRODUCTION_LOG_RECORD_TOO_LARGE"


def test_one_writer_per_directory(tmp_path):
    first = opened(tmp_path)
    first.append([new_run("r1")], barrier=True)
    second = opened(tmp_path)
    assert first.superseded
    with pytest.raises(pl.ProductionLogError) as caught:
        first.append([new_run("r2")])
    assert caught.value.code == "PRODUCTION_LOG_SUPERSEDED"
    assert second.entities("run")["r1"]["state"] == "accepted"
    # Real cross-process contention on each native platform (not an
    # in-process flock simulation). Closing the writer must release ownership.
    code = """
import sys
from pathlib import Path
from plasma_manager.production_log import ProductionLog, ProductionLogError
try:
    log = ProductionLog(Path(sys.argv[1]))
except ProductionLogError as exc:
    print(exc.code)
    raise SystemExit(9)
log.close()
"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(str(p) for p in sys.path if p)}
    args = [sys.executable, "-c", code, str(second.directory)]
    denied = subprocess.run(args, env=env, capture_output=True, text=True, timeout=30)
    assert denied.returncode == 9 and denied.stdout.strip() == "PRODUCTION_LOG_LOCKED", denied.stderr
    second.close()
    acquired = subprocess.run(args, env=env, capture_output=True, text=True, timeout=30)
    assert acquired.returncode == 0, acquired.stderr



def test_v1_log_files_are_refused_not_migrated(tmp_path):
    directory = tmp_path / "production-log"
    directory.mkdir()
    (directory / "20261201_000000.jsonl").write_text("{}\n")
    with pytest.raises(pl.ProductionLogError) as caught:
        opened(tmp_path)
    assert caught.value.code == "PRODUCTION_LOG_LEGACY_STATE"


# --------------------------------------------------------------- rotation
def test_rotation_carries_the_open_set_and_never_splits_a_record(tmp_path):
    clock = Clock("2026-12-15T23:59:59+00:00")
    log = opened(tmp_path, clock)
    log.update_settings({"max_file_bytes": pl.MIN_MAX_FILE_BYTES})
    log.append([new_run("r1")], barrier=True)
    clock.advance(seconds=2)                                      # UTC date boundary
    log.append([set_run("r1", state="running")])
    assert log_files(log.directory)[-1].name == "20261216_000001.log"
    big = "y" * (pl.MIN_MAX_FILE_BYTES // 3)
    for index in range(4):                                        # size threshold
        log.append([set_run("r1", blob=big + str(index))])
    log.rotate("manual")
    assert all(path.stat().st_size <= pl.MIN_MAX_FILE_BYTES for path in log_files(log.directory))
    reasons = set()
    for path in log_files(log.directory):
        for line in path.read_bytes().splitlines():
            record = pl.parse_line(line)                          # every line is whole
            if record["event"] == "LOG.OPEN":
                reasons.add(record["data"]["reason"])
    assert {"date", "size", "manual", "startup"} <= reasons
    log.close()
    # Earlier files are history: recovery reads only HEAD's file.
    for path in log_files(tmp_path / "production-log")[:-1]:
        path.unlink()
    assert opened(tmp_path, clock).entities("run")["r1"]["blob"] == big + "3"


def test_files_are_active_in_use_or_history_and_never_deleted(tmp_path):
    """D10: PLASMA never deletes a log file; IN_USE marks the files an open
    entity still needs (from its first file on)."""
    clock = Clock()
    log = opened(tmp_path, clock)
    clock.advance(seconds=1)
    log.rotate()
    log.append([new_run("r1")], barrier=True)
    clock.advance(seconds=1)
    log.rotate()
    states = [(f["name"], f["state"]) for f in log.files()]
    assert [state for _name, state in states] == ["HISTORY", "IN_USE", "ACTIVE"]
    assert log.first_file("run", "r1") == states[1][0]
    log.append([set_run("r1", "RUN.RESULT", close=True, outcome="PASS")], barrier=True)
    assert [f["state"] for f in log.files()] == ["HISTORY", "HISTORY", "ACTIVE"]
    assert not hasattr(log, "delete_file")
    assert len(log_files(log.directory)) == 3


def test_settings_are_validated_and_persisted(tmp_path):
    log = opened(tmp_path)
    assert log.settings()["max_file_bytes"] == pl.DEFAULT_MAX_FILE_BYTES == 64 * 1024 * 1024
    with pytest.raises(ValueError):
        log.update_settings({"max_file_bytes": 1})
    log.update_settings({"max_file_bytes": pl.MIN_MAX_FILE_BYTES})
    log.close()
    assert opened(tmp_path).max_file_bytes == pl.MIN_MAX_FILE_BYTES


# ---------------------------------------------------------------- reading
def test_console_shows_the_file_line_with_epoch_and_durability(tmp_path):
    """D1 + CR06: the Console line is the file line; a line after
    durable_seq is pending; a client of an earlier epoch resumes after the
    recovered end, so lines that never became durable are simply absent."""
    log = opened(tmp_path)
    log.append([new_run("r1")], barrier=True)
    log.append([set_run("r1", state="pending")])
    page = log.console()
    file_lines = active(log).read_text().splitlines()
    assert [e["line"] for e in page["events"]][-2:] == file_lines[-2:]
    assert [e["durable"] for e in page["events"]][-2:] == [True, False]
    epoch, last = page["epoch"], page["last_seq"]
    pending_seq = page["events"][-1]["seq"]
    # Crash: the pending line is lost.
    path = active(log)
    log._superseded = True
    os.close(log._fd)
    log._fd = None
    path.write_bytes(b"\n".join(path.read_bytes().split(b"\n")[:-2]) + b"\n")
    again = opened(tmp_path)
    resumed = again.console(after=last, epoch=epoch)
    assert resumed["epoch"] != epoch
    assert resumed["recovered_last_seq"] == pending_seq - 1
    assert [e["seq"] for e in resumed["events"]][0] == pending_seq  # its LOG.OPEN, not the lost line
    assert resumed["events"][0]["event"] == "LOG.OPEN"


def test_download_stops_at_the_durable_size_and_reproduces_the_file(tmp_path):
    log = opened(tmp_path)
    log.append([new_run("r1")], barrier=True)
    log.append([set_run("r1", state="pending")])
    name = log._file
    chunk = log.read_chunk(name, 0, 1 << 20)
    assert chunk["eof"] and chunk["data"].endswith("\n")
    assert chunk["data"].encode() == active(log).read_bytes()[: log._durable_size]
    log.flush_pending()
    assert log.read_chunk(name, 0, 1 << 20)["data"].encode() == active(log).read_bytes()


def test_read_record_reads_one_line_and_fails_closed_on_loss(tmp_path):
    """CR08: evidence is verified by reading exactly its own line."""
    log = opened(tmp_path)
    written = log.append([pl.event("RUN.EVIDENCE", "evidence", category="DAT",
                                   entity="run", key="r1", new={"run_id": "r1"},
                                   ref="evidence_ref", evidence={"job_id": "j"},
                                   evidence_sha256=pl.record_digest({"job_id": "j"}))],
                         barrier=True)
    ref = log.entities("run")["r1"]["evidence_ref"]
    assert (ref["file"], ref["offset"], ref["length"]) == (
        written[0]["file"], written[0]["offset"], written[0]["length"])
    record = log.read_record(ref["file"], ref["offset"], ref["length"])
    assert record["data"]["evidence"] == {"job_id": "j"}
    assert log.stats["evidence_reads"] == 1
    with pytest.raises(pl.ProductionLogError) as caught:
        log.read_record(ref["file"], ref["offset"] + 1, ref["length"])
    assert caught.value.code == "PRODUCTION_LOG_EVIDENCE_UNREADABLE"


def test_history_is_read_on_demand_and_missing_files_are_reported(tmp_path):
    clock = Clock()
    log = opened(tmp_path, clock)
    record = {"type": "cycle", "batch_id": "b1", "settled_at": clock.now.isoformat()}
    log.append([pl.event("CYCLE.SETTLED", "c1", category="DAT", record=record)])
    first = log._file
    clock.advance(seconds=1)
    log.rotate()
    log.append([pl.event("CYCLE.SETTLED", "c2", category="DAT",
                         record={**record, "cycle_index": 2})])
    assert len(list(log.scan(events=("CYCLE.SETTLED",)))) == 1   # durable lines only
    log.flush_pending()
    assert len(list(log.scan(events=("CYCLE.SETTLED",)))) == 2
    (log.directory / first).unlink()                              # the user removed it:
    assert len(list(log.scan(events=("CYCLE.SETTLED",)))) == 2   # still in the permanent record
    assert log.missing_files(first) == []
    (log.history / first).unlink()                                # removed there as well
    assert len(list(log.scan(events=("CYCLE.SETTLED",)))) == 1
    assert log.missing_files(first) == [first]


def test_v2_writes_much_less_than_a_v1_job(tmp_path):
    """Sanity bound: one Job's lifecycle lines stay far below v1's 25.6 KB."""
    log = opened(tmp_path)
    start = log.stats["bytes_written"]
    log.append([new_run("r1", plan={"plan_id": "p" * 32, "site_id": 1})], barrier=True)
    log.append([set_run("r1", "RUN.INTENT", state="submitting")], barrier=True)
    log.append([set_run("r1", "RUN.SUBMITTED", job_id="j" * 28)])
    log.append([set_run("r1", "RUN.RESULT", state="finished", outcome="PASS")])
    log.append([set_run("r1", "RUN.ACKED", close=True, evidence_ack="ACKNOWLEDGED")])
    assert log.stats["bytes_written"] - start < 4096
    json.dumps(log.stats)
