"""Host-only regression for the unified Controller production log (PERF-04-01).

It replaced the two whole-file Manager journal snapshot writers; the
helpers below give tests the working set in the old journal shape.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from plasma_manager import production_log as pl


# ----------------------------------------------------------- test helpers

def sync_all(log, entities, **kwargs):
    """The whole working set changed: every entity is a member and compared."""
    return log.sync(entities, members={kind: list(values) for kind, values in entities.items()},
                    **kwargs)

def stored_journal(path: Path) -> dict:
    """What the Manager durably holds, shaped like the old journal at path."""
    return pl.journal_view(path)


def store_journal(path: Path, data: dict) -> None:
    """Replace the durable working set of the journal at ``path`` (a test
    stand-in for editing the old journal file on disk)."""
    directory = Path(path).parent / pl.DIRECTORY_NAME
    log = pl.live_log(directory) or pl.ProductionLog(directory)
    if "batch" in Path(path).name:
        heads, units = {}, {}
        for batch in data.get("batches", []):
            head, parts = pl.split_batch(batch)
            heads[batch["batch_id"]] = head
            units.update(parts)
        sync_all(log, {"batch": heads, "unit": units})
    else:
        sync_all(log, {"run": {r["run_id"]: r for r in data.get("runs", [])},
                  "start": {s["start_id"]: s for s in data.get("starts", [])}})


def log_files(directory: Path) -> list[Path]:
    return [directory / name for name in pl._log_files(directory)]


class Clock:
    def __init__(self, start="2026-12-07T10:00:00+00:00"):
        self.now = datetime.fromisoformat(start)

    def __call__(self):
        return self.now

    def advance(self, **delta):
        self.now += timedelta(**delta)


def opened(tmp_path, clock=None, **kwargs):
    return pl.ProductionLog(tmp_path / "production-log", clock=clock or Clock(), **kwargs)


def run(run_id, **fields):
    return {"run_id": run_id, "ppu_alias": "z2", "site_id": 1, "outcome": None,
            "state": "accepted", "steps": [], "plan": {"plan_id": "p-" + run_id}, **fields}


# ---------------------------------------------------- append / recovery
def test_only_changed_fields_are_appended_and_recovery_reproduces_state(tmp_path):
    log = opened(tmp_path)
    assert sync_all(log, {"run": {"r1": run("r1")}}) == 1
    written = log.stats["bytes_written"]
    assert sync_all(log, {"run": {"r1": run("r1")}}) == 0          # unchanged: nothing written
    assert log.stats["bytes_written"] == written
    sync_all(log, {"run": {"r1": run("r1", state="finished", outcome="PASS")}})
    patch = json.loads(log_files(log.directory)[-1].read_text().splitlines()[-1])
    assert patch["op"] == "patch" and set(patch["set"]) == {"state", "outcome"}
    assert patch["category"] == "PPU" and patch["severity"] == "INFO"
    sync_all(log, {"run": {"r2": run("r2")}})                       # r1 leaves the working set
    log.close()
    again = opened(tmp_path)
    assert again.entities("run") == {"r2": run("r2")}
    # Nothing is lost from history: r1's records stay in the closed file.
    assert any('"key":"r1"' in path.read_text() for path in log_files(again.directory))


def test_only_named_changes_are_compared_and_members_decide_drops(tmp_path):
    log = opened(tmp_path)
    sync_all(log, {"run": {"r1": run("r1"), "r2": run("r2")}})
    written = log.stats["bytes_written"]
    # r1 is retained but not named as changed: it is not compared, so even a
    # different value is not written. Only r2's change is appended.
    assert log.sync({"run": {"r2": run("r2", outcome="PASS")}},
                    members={"run": ["r1", "r2"]}) == 1
    assert log.entities("run")["r1"] == run("r1")
    assert log.stats["bytes_written"] > written
    assert log.sync({}, members={"run": ["r1", "r2"]}) == 0           # nothing changed
    assert log.sync({}, members={"run": ["r2"]}) == 1                 # r1 leaves: one drop
    log.close()
    assert set(opened(tmp_path).entities("run")) == {"r2"}


def test_a_changed_entity_outside_the_members_is_refused(tmp_path):
    log = opened(tmp_path)
    with pytest.raises(ValueError):
        log.sync({"run": {"r1": run("r1")}}, members={"run": []})
    with pytest.raises(ValueError):
        log.sync({"run": {"r1": run("r1")}}, members={"start": []})
    assert log.entities("run") == {}


def test_a_loaded_entity_changed_in_place_is_still_written(tmp_path):
    log = opened(tmp_path)
    sync_all(log, {"run": {"r1": run("r1", receipt={"evidence_ack_pending": True})}})
    loaded = log.entities("run")                      # what a restarting owner holds
    loaded["r1"]["receipt"]["controller_debug_sha256"] = "d" * 64
    assert sync_all(log, {"run": loaded}) == 1             # the change is not mistaken as durable
    log.close()
    assert opened(tmp_path).entities("run")["r1"]["receipt"]["controller_debug_sha256"] == "d" * 64


def test_unicode_null_and_large_values_round_trip_exactly(tmp_path):
    value = run("r1", label="測試 Δ", nested={"null": None, "items": [1, True, "x" * 65536]})
    log = opened(tmp_path)
    sync_all(log, {"run": {"r1": value}})
    log.close()
    assert opened(tmp_path).entities("run")["r1"] == value
    for path in log_files(tmp_path / "production-log"):
        path.read_bytes().decode("ascii")                          # ASCII-only files


def test_a_torn_group_is_never_half_applied(tmp_path):
    log = opened(tmp_path)
    sync_all(log, {"run": {"r1": run("r1")}})
    sync_all(log, {"run": {"r1": run("r1", outcome="PASS"), "r2": run("r2")}})  # one 2-line group
    active = log_files(log.directory)[-1]
    log.close()
    lines = active.read_bytes().split(b"\n")
    # Crash after the first line of the group reached the disk.
    active.write_bytes(b"\n".join(lines[:-2]) + b"\n")
    assert opened(tmp_path).entities("run") == {"r1": run("r1")}


def test_a_torn_final_line_is_skipped_and_never_appended_to(tmp_path):
    log = opened(tmp_path)
    sync_all(log, {"run": {"r1": run("r1")}})
    active = log_files(log.directory)[-1]
    log.close()
    with active.open("ab") as stream:
        stream.write(b'{"seq": 99, "kind": "run"')                  # torn, no newline
    again = opened(tmp_path)
    assert again.entities("run") == {"r1": run("r1")}
    sync_all(again, {"run": {"r1": run("r1", outcome="PASS")}})
    assert not active.read_bytes().endswith(b"\n")                 # a new file took the write


def test_a_corrupt_committed_record_refuses_recovery(tmp_path):
    log = opened(tmp_path)
    sync_all(log, {"run": {"r1": run("r1")}})
    sync_all(log, {"run": {"r1": run("r1", outcome="PASS")}})
    active = log_files(log.directory)[-1]
    log.close()
    lines = active.read_bytes().split(b"\n")
    lines[-3] = b"garbage"
    active.write_bytes(b"\n".join(lines))
    with pytest.raises(pl.ProductionLogError) as caught:
        opened(tmp_path)
    assert caught.value.code == "PRODUCTION_LOG_CORRUPT"


def test_external_deletion_of_head_or_recovery_file_fails_closed(tmp_path):
    log = opened(tmp_path)
    sync_all(log, {"run": {"r1": run("r1")}})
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


@pytest.mark.skipif(os.name != "nt", reason="native Windows file metadata")
def test_windows_named_and_open_journal_stamp_match_after_append(tmp_path):
    path = tmp_path / "journal.jsonl"
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL | os.O_BINARY
    with os.fdopen(os.open(path, flags, 0o600), "wb") as handle:
        first = pl.ProductionLog._file_stamp(pl._stat_named_file(path))
        handle.write(b'{"seq":1}\n')
        handle.flush()
        os.fsync(handle.fileno())
        current = pl.ProductionLog._file_stamp(os.fstat(handle.fileno()))
        assert current == pl.ProductionLog._file_stamp(pl._stat_named_file(path))
        assert current[:2] == first[:2] and current[1] != 0
        assert current[2] == len(b'{"seq":1}\n') and current[-1] == 1


@pytest.mark.parametrize("damage", ["unlink", "replace", "same_inode", "head"])
def test_live_external_log_damage_blocks_new_work_and_ack(tmp_path, damage):
    log = opened(tmp_path)
    sync_all(log, {"run": {"r1": run("r1")}})
    active = log_files(log.directory)[-1]
    old_state = log.entities("run")
    if damage in ("unlink", "replace"):
        try:
            if damage == "unlink":
                active.unlink()
            else:
                replacement = active.with_suffix(".replacement")
                replacement.write_bytes(active.read_bytes())
                os.replace(replacement, active)
        except PermissionError:
            if os.name != "nt":
                raise
            # Windows may deny removal/replacement of the live descriptor.
            # Prove the original file is still authoritative, not a false PASS.
            log.verify_durable()
            assert log.entities("run") == old_state
            return
    elif damage == "same_inode":
        # Change the timestamp deterministically without changing length.
        st = active.stat()
        os.utime(active, ns=(st.st_atime_ns, st.st_mtime_ns + 1000000000))
    else:
        (log.directory / pl.HEAD_NAME).unlink()
    expected = ("PRODUCTION_LOG_HEAD_CHANGED" if damage == "head"
                else "PRODUCTION_LOG_ACTIVE_FILE_CHANGED")
    assert log.admission_refusal() == expected
    for action in (log.verify_durable, log.rotate,
                   lambda: sync_all(log, {"run": old_state}),
                   lambda: sync_all(log, {"run": {"r1": run("r1", outcome="PASS")}})):
        with pytest.raises(pl.ProductionLogError) as caught:
            action()
        assert caught.value.code == expected
    assert log.entities("run") == old_state


def test_live_unlink_during_fsync_never_publishes_commit(tmp_path, monkeypatch):
    log = opened(tmp_path)
    sync_all(log, {"run": {"r1": run("r1")}})
    active = log_files(log.directory)[-1]
    old_state = log.entities("run")
    real_fsync = os.fsync
    deletion_denied = False

    def unlink_then_fsync(fd):
        nonlocal deletion_denied
        try:
            active.unlink()
        except PermissionError:
            if os.name != "nt":
                raise
            # The OS prevented deletion; simulate no storage mutation.
            deletion_denied = True
            real_fsync(fd)
            return
        real_fsync(fd)  # valid fd even after its directory entry disappeared

    with monkeypatch.context() as patch:
        patch.setattr(pl.os, "fsync", unlink_then_fsync)
        if os.name == "nt":
            # A denied unlink is a protected commit; if the OS permits the
            # unlink, the production log must still detect it and refuse.
            try:
                sync_all(log, {"run": {"r1": run("r1", outcome="PASS")}})
            except pl.ProductionLogError as exc:
                assert exc.code == "PRODUCTION_LOG_ACTIVE_FILE_CHANGED"
                assert log.entities("run") == old_state
                return
            assert deletion_denied and active.exists()
            assert log.entities("run")["r1"]["outcome"] == "PASS"
            log.verify_durable()
            return
        with pytest.raises(pl.ProductionLogError) as caught:
            sync_all(log, {"run": {"r1": run("r1", outcome="PASS")}})
    assert caught.value.code == "PRODUCTION_LOG_ACTIVE_FILE_CHANGED"
    assert log.entities("run") == old_state
    assert log.admission_refusal() == caught.value.code
    log.close()
    with pytest.raises(pl.ProductionLogError) as restarted:
        opened(tmp_path)
    assert restarted.value.code == "PRODUCTION_LOG_FILE_MISSING"


def test_an_interrupted_first_startup_is_still_fresh(tmp_path):
    log = opened(tmp_path)
    log.close()
    (tmp_path / "production-log" / pl.HEAD_NAME).unlink()
    assert opened(tmp_path).fresh


# ------------------------------------------------------------- rotation
def test_rotation_at_startup_date_size_and_request_never_splits_a_record(tmp_path):
    clock = Clock("2026-12-07T23:59:59+00:00")
    log = opened(tmp_path, clock)
    log.update_settings({"max_file_bytes": pl.MIN_MAX_FILE_BYTES})
    assert [p.name for p in log_files(log.directory)] == ["20261207_235959.jsonl"]
    sync_all(log, {"run": {"r1": run("r1")}})
    clock.advance(seconds=2)                                        # UTC date boundary
    sync_all(log, {"run": {"r1": run("r1", state="running")}})
    assert log_files(log.directory)[-1].name == "20261208_000001.jsonl"
    big = "y" * (pl.MIN_MAX_FILE_BYTES // 3)
    for index in range(4):                                          # size threshold
        sync_all(log, {"run": {"r1": run("r1", state="running", blob=big + str(index))}})
    names = [p.name for p in log_files(log.directory)]
    assert names[-1].startswith("20261208_000001_")                 # same-second collision
    assert log.rotate("manual") not in names
    assert all(path.stat().st_size <= pl.MIN_MAX_FILE_BYTES
               for path in log_files(log.directory))
    for path in log_files(log.directory):
        for line in path.read_bytes().splitlines():
            json.loads(line)                                        # every line is a whole record
    reasons = [e["message"] for e in log.console(0)["events"] if e["kind"] == "checkpoint"]
    assert {"DATE", "SIZE", "MANUAL", "STARTUP"} <= {r.split(" · ")[1] for r in reasons}
    log.close()
    again = opened(tmp_path, clock)
    assert again.entities("run")["r1"]["blob"] == big + "3"


@pytest.mark.parametrize("separate_records", [False, True])
def test_configured_limit_refuses_oversized_atomic_commit(tmp_path, separate_records):
    log = opened(tmp_path)
    log.update_settings({"max_file_bytes": pl.MIN_MAX_FILE_BYTES})
    sync_all(log, {"run": {"old": run("old")}})
    before = log.entities("run")
    blob = "x" * (pl.MIN_MAX_FILE_BYTES * 3 // 5)
    new_runs = {"old": run("old")}
    if separate_records:
        new_runs.update({"r1": run("r1", blob=blob), "r2": run("r2", blob=blob)})
    else:
        new_runs["r1"] = run("r1", blob=blob * 2)
    with pytest.raises(pl.ProductionLogError) as caught:
        sync_all(log, {"run": new_runs})
    assert caught.value.code == "PRODUCTION_LOG_FILE_LIMIT"
    assert log.entities("run") == before
    assert log.admission_refusal() == caught.value.code
    assert all(path.stat().st_size <= pl.MIN_MAX_FILE_BYTES for path in log_files(log.directory))
    log.close()
    assert opened(tmp_path).entities("run") == before


def test_lower_limit_cannot_strand_recovery_checkpoint(tmp_path):
    log = opened(tmp_path)
    sync_all(log, {"run": {"r1": run("r1", blob="x" * (2 * pl.MIN_MAX_FILE_BYTES))}})
    before = log.entities("run")
    with pytest.raises(ValueError, match="recovery checkpoint"):
        log.update_settings({"max_file_bytes": pl.MIN_MAX_FILE_BYTES})
    assert log.max_file_bytes == pl.DEFAULT_MAX_FILE_BYTES
    assert log.failure() is None
    log.close()
    again = opened(tmp_path)
    assert again.max_file_bytes == pl.DEFAULT_MAX_FILE_BYTES
    assert again.entities("run") == before


def test_head_removed_during_fsync_never_publishes_commit(tmp_path, monkeypatch):
    log = opened(tmp_path)
    sync_all(log, {"run": {"r1": run("r1")}})
    old_state = log.entities("run")
    real_fsync = os.fsync

    def unlink_head(fd):
        (log.directory / pl.HEAD_NAME).unlink()
        real_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(pl.os, "fsync", unlink_head)
        with pytest.raises(pl.ProductionLogError) as caught:
            sync_all(log, {"run": {"r1": run("r1", outcome="PASS")}})
    assert caught.value.code == "PRODUCTION_LOG_HEAD_CHANGED"
    assert log.entities("run") == old_state
    assert log.admission_refusal() == caught.value.code


def test_collision_suffix_and_clock_rollback_keep_names_ordered(tmp_path):
    clock = Clock()
    log = opened(tmp_path, clock)
    names = [log.rotate() for _ in range(120)]
    clock.advance(hours=-1)                                         # clock rolled back
    names.append(log.rotate())
    assert names == sorted(names, key=pl.file_order)
    assert names[100] == "20261207_100000_101.jsonl"
    sync_all(log, {"run": {"r1": run("r1")}})
    log.close()
    assert opened(tmp_path, clock).entities("run") == {"r1": run("r1")}


# ------------------------------------------------- failure / capacity
@pytest.mark.parametrize("stage,code", [("write", errno.ENOSPC), ("write", errno.EIO),
                                         ("fsync", errno.EIO)])
def test_a_failed_append_latches_and_never_changes_durable_state(tmp_path, monkeypatch,
                                                                stage, code):
    log = opened(tmp_path)
    sync_all(log, {"run": {"r1": run("r1")}})
    active = log_files(log.directory)[-1]
    before = active.read_bytes()
    real_write = os.write

    def fail(fd, data=None):
        if stage == "write":
            real_write(fd, bytes(data[:10]))
        raise OSError(code, os.strerror(code))

    with monkeypatch.context() as patch:
        patch.setattr(pl.os, stage, fail)
        with pytest.raises(pl.ProductionLogError):
            sync_all(log, {"run": {"r1": run("r1", outcome="PASS")}})
    assert active.read_bytes() == before                           # partial append undone
    assert log.entities("run") == {"r1": run("r1")}
    assert log.failure() == ("PRODUCTION_LOG_STORAGE_FULL" if code == errno.ENOSPC
                             else "PRODUCTION_LOG_WRITE_OSError")
    assert log.admission_refusal() == log.failure()
    with pytest.raises(pl.ProductionLogError):
        sync_all(log, {"run": {"r2": run("r2")}})                        # latched: fail closed
    log.close()
    assert opened(tmp_path).entities("run") == {"r1": run("r1")}


def test_low_free_space_refuses_new_work_but_keeps_writing_evidence(tmp_path):
    free = {"bytes": 10**12}
    log = opened(tmp_path, free_bytes=lambda _path: free["bytes"])
    assert log.admission_refusal() is None
    free["bytes"] = pl.DEFAULT_MIN_FREE_BYTES - 1
    assert log.admission_refusal() == "PRODUCTION_LOG_STORAGE_LOW"
    sync_all(log, {"run": {"r1": run("r1", outcome="PASS")}})            # in-flight evidence still lands
    assert log.transaction({"run_id": "r1", "job_id": "j", "outcome": "PASS"})


def test_a_record_over_the_hard_limit_is_refused(tmp_path, monkeypatch):
    log = opened(tmp_path)
    monkeypatch.setattr(pl, "MAX_RECORD_BYTES", 1024)
    with pytest.raises(pl.ProductionLogError) as caught:
        sync_all(log, {"run": {"r1": run("r1", blob="x" * 2048)}})
    assert caught.value.code == "PRODUCTION_LOG_RECORD_TOO_LARGE"


# ------------------------------------------------------ file management
def test_only_closed_files_without_open_obligations_may_be_deleted(tmp_path):
    log = opened(tmp_path)
    sync_all(log, {"run": {"unknown": run("unknown", outcome="OUTCOME_UNKNOWN"),
                      "done": run("done", outcome="PASS")}})
    unknown_file = log_files(log.directory)[-1].name
    plain = log.rotate()                                            # checkpoint names "unknown"
    log.rotate()
    states = {item["name"]: item for item in log.files()}
    assert states[unknown_file]["state"] == "PROTECTED"
    assert states[plain]["state"] == "PROTECTED"
    active = log_files(log.directory)[-1].name
    assert states[active]["state"] == "ACTIVE" and not states[active]["deletable"]
    for name, code in ((active, "PRODUCTION_LOG_FILE_PROTECTED"),
                       (unknown_file, "PRODUCTION_LOG_FILE_PROTECTED"),
                       ("../HEAD.json", "PRODUCTION_LOG_FILE_INVALID"),
                       ("20990101_000000.jsonl", "PRODUCTION_LOG_FILE_NOT_FOUND")):
        with pytest.raises(pl.ProductionLogError) as caught:
            log.delete_file(name)
        assert caught.value.code == code
    sync_all(log, {"run": {"unknown": run("unknown", outcome="FAIL"),
                      "done": run("done", outcome="PASS")}})         # reconciled
    log.rotate()
    deleted = log.delete_file(unknown_file)
    assert deleted["deleted"] and not (log.directory / unknown_file).exists()
    assert log.console()["events"][-1]["category"] == "USR"
    log.close()
    assert opened(tmp_path).entities("run")["unknown"]["outcome"] == "FAIL"


def test_cycle_history_of_a_retained_batch_is_protected(tmp_path):
    log = opened(tmp_path)
    sync_all(log, {"batch": {"b1": {"batch_id": "b1", "state": "finished", "outcome": "PASS",
                               "unit_count": 0}}})
    log.ledger("b1", {"type": "cycle", "batch_id": "b1", "outcome": "PASS"})
    history = log_files(log.directory)[-1].name
    log.rotate()
    assert {i["name"]: i["state"] for i in log.files()}[history] == "PROTECTED"
    assert log.ledger_records("b1")[0]["outcome"] == "PASS"
    sync_all(log, {"batch": {}})                                          # Batch pruned
    log.rotate()
    assert {i["name"]: i["state"] for i in log.files()}[history] == "CLOSED"


def test_externally_deleted_cycle_history_is_reported_not_invented(tmp_path):
    log = opened(tmp_path)
    sync_all(log, {"batch": {"b1": {"batch_id": "b1", "state": "running", "outcome": None,
                               "unit_count": 0}}})
    log.ledger("b1", {"type": "cycle", "batch_id": "b1", "outcome": "PASS"})
    history = log_files(log.directory)[-1]
    log.rotate()
    log.close()
    history.unlink()                                                 # behind the Manager's back
    again = opened(tmp_path)
    with pytest.raises(pl.ProductionLogError) as caught:
        again.ledger_records("b1")
    assert caught.value.code == "PRODUCTION_LOG_FILE_MISSING"


def test_download_chunks_reproduce_the_file(tmp_path):
    log = opened(tmp_path)
    for index in range(50):
        sync_all(log, {"run": {"r": run("r", blob=str(index) * 100)}})
    name = log_files(log.directory)[-1].name
    data, offset = "", 0
    while True:
        chunk = log.read_chunk(name, offset, 4096)
        data += chunk["data"]
        offset = chunk["next_offset"]
        if chunk["eof"]:
            break
    assert data.encode() == (log.directory / name).read_bytes()


def test_settings_are_validated_and_persisted(tmp_path):
    log = opened(tmp_path)
    assert log.settings()["max_file_bytes"] == 64 * 1024 * 1024
    for bad in ({"max_file_bytes": 10}, {"max_file_bytes": "64"}, {"other": 1}):
        with pytest.raises(ValueError):
            log.update_settings(bad)
    log.update_settings({"max_file_bytes": 8 * 1024 * 1024})
    log.close()
    assert opened(tmp_path).max_file_bytes == 8 * 1024 * 1024


def test_console_carries_category_and_independent_severity(tmp_path):
    log = opened(tmp_path)
    sync_all(log, {"run": {"r1": run("r1")}})
    sync_all(log, {"run": {"r1": run("r1", outcome="OUTCOME_UNKNOWN", state="finished")}})
    log.ledger("b1", {"type": "cycle", "batch_id": "b1", "ppu_alias": "z2", "site_id": 1,
                      "cycle_index": 1, "outcome": "FAIL",
                      "attempts": [{"outcome": "FAIL"}, {"outcome": "PASS"}]})
    events = log.console(0)["events"]
    tags = [(e["category"], e["severity"]) for e in events]
    assert ("PPU", "ERROR") in tags and ("DAT", "WARN") in tags and ("SYS", "INFO") in tags
    assert any("1 retry" in e["message"] for e in events)           # Retry evidence is visible
    assert all(e["category"] in pl.CATEGORIES and e["severity"] in pl.SEVERITIES for e in events)
    assert log.console(events[-1]["seq"])["events"] == []
    log.close()
    # The console is rebuilt from the recovery file after a restart.
    assert any("OUTCOME_UNKNOWN" in e["message"] for e in opened(tmp_path).console(0)["events"])


def test_console_history_pages_survive_rotation_restart_and_clock_rollback(tmp_path):
    clock = Clock("2026-12-07T10:00:00+00:00")
    log = opened(tmp_path, clock)
    for text in ("first", "second"):
        log.notice("USR", "INFO", text)
    log.rotate()
    log.operator_event({"mode": "EMode", "event": "TARGET_SELECTED",
                        "ppu_alias": "z2", "detail": "selected"})
    clock.advance(days=3)
    log.notice("SYS", "INFO", "different day")
    clock.advance(days=-3)
    log.notice("NET", "WARN", "after clock rollback")
    log.close()
    again = opened(tmp_path, clock)
    entries = []
    before = 0
    while True:
        page = again.console_history("2026-12-07", before, 2)
        entries = page["events"] + entries
        before = page["next_before"]
        if before is None:
            break
    seqs = [e["seq"] for e in entries]
    assert seqs == sorted(set(seqs))
    messages = [e["message"] for e in entries]
    assert "first" in messages and "second" in messages
    assert "after clock rollback" in messages
    assert "different day" not in messages
    assert "selected" in messages


# ------------------------------------------------- ownership / migration
def test_one_writer_per_directory(tmp_path):
    first = opened(tmp_path)
    second = opened(tmp_path)                                       # in-process restart
    with pytest.raises(pl.ProductionLogError) as caught:
        sync_all(first, {"run": {"r1": run("r1")}})
    assert caught.value.code == "PRODUCTION_LOG_SUPERSEDED"
    sync_all(second, {"run": {"r1": run("r1")}})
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


def log_snapshot(root: Path) -> dict[str, bytes]:
    """Every byte the production log under ``root`` holds (read-only checks)."""
    directory = Path(root) / pl.DIRECTORY_NAME
    return {path.name: path.read_bytes() for path in log_files(directory)}


# ------------------------------------------------------ JR06 deduplication
RECEIPT = {"job_id": "job-20261207-100000-00000001", "safe_off": True, "outcome": "PASS",
           "readback_sha256": "a" * 64, "stage_events": [{"stage": "verify"}], "pad": "x" * 2000}


def records(log):
    return [json.loads(line) for path in log_files(log.directory)
            for line in path.read_text().splitlines()]


def test_a_receipt_change_appends_only_its_changed_fields(tmp_path):
    log = opened(tmp_path)
    sync_all(log, {"run": {"r1": run("r1", receipt=dict(RECEIPT, evidence_ack_pending=True))}})
    before = log.stats["bytes_written"]
    changed = {k: v for k, v in RECEIPT.items()}
    changed["controller_debug_sha256"] = "d" * 64          # added
    sync_all(log, {"run": {"r1": run("r1", receipt=changed)}})   # evidence_ack_pending removed
    patch = records(log)[-1]
    assert patch["op"] == "patch" and "set" not in patch
    assert patch["set_in"] == {"receipt": {"controller_debug_sha256": "d" * 64}}
    assert patch["unset_in"] == {"receipt": ["evidence_ack_pending"]}
    assert log.stats["bytes_written"] - before < 500           # never the 2 KB receipt again
    log.close()
    assert opened(tmp_path).entities("run")["r1"]["receipt"] == changed


def test_history_records_reference_the_durable_receipt_and_read_back_whole(tmp_path):
    clock = Clock()
    log = opened(tmp_path, clock=clock)
    receipt = dict(RECEIPT, run_id="r1")
    sync_all(log, {"run": {"r1": run("r1", receipt=receipt)}})
    evidence = {"type": "transaction", "run_id": "r1", "job_id": receipt["job_id"],
                "outcome": "PASS", "receipt": dict(receipt)}
    cycle = {"type": "cycle", "batch_id": "b" * 32, "cycle_id": "c1", "outcome": "PASS",
             "attempts": [{"run_id": "r1"}], "transaction_receipts": [dict(receipt)]}
    # Evidence whose receipt differs from the durable one by a digest field,
    # committed with that Run change (the Evidence ACK path).
    with_digest = dict(receipt, controller_debug_sha256=pl.record_digest(evidence))
    sync_all(log, {"run": {"r1": run("r1", receipt=with_digest)}}, evidence=evidence)
    log.ledger("b" * 32, cycle)
    stored = [r for r in records(log) if r["kind"] in ("transaction", "ledger")]
    for record in stored:                                     # stored once: references only
        assert "x" * 2000 not in json.dumps(record)
    assert stored[0]["data"]["receipt"][pl.RECEIPT_REF]["unset"] == ["controller_debug_sha256"]
    # Read back whole and verified, also after the files rotate and restart.
    log.rotate("manual")
    sync_all(log, {"run": {"r9": run("r9")}})                     # r1 leaves the working set
    log.close()
    again = opened(tmp_path, clock=clock)
    history = {r["kind"]: r["data"] for r in again.history(lambda r: True)}
    assert history["transaction"]["receipt"] == receipt
    assert history["ledger"]["transaction_receipts"] == [receipt]
    for data in history.values():
        assert pl.record_digest({k: v for k, v in data.items() if k != "record_id"}) == data["record_id"]


def test_a_receipt_without_a_durable_run_stays_inline_and_a_bad_reference_is_never_guessed(tmp_path):
    log = opened(tmp_path)
    receipt = dict(RECEIPT, run_id="gone")
    log.ledger("b" * 32, {"type": "cycle", "batch_id": "b" * 32, "cycle_id": "c1",
                          "attempts": [{"run_id": "gone"}], "transaction_receipts": [receipt]})
    stored = [r for r in records(log) if r["kind"] == "ledger"][-1]
    assert stored["data"]["transaction_receipts"] == [receipt]
    ref = {pl.RECEIPT_REF: {"run_id": "r1", "sha256": "0" * 64}}
    resolved = pl._resolve_receipt(ref, {"r1": run("r1", receipt=dict(RECEIPT))})
    assert resolved[pl.RECEIPT_REF]["unresolved"] is True     # digest mismatch: marked
    assert pl._resolve_receipt(ref, {})[pl.RECEIPT_REF]["unresolved"] is True


def test_a_list_change_appends_only_its_changed_and_new_items(tmp_path):
    log = opened(tmp_path)
    steps = [{"step": i, "state": "pending", "pad": "s" * 300} for i in range(4)]
    sync_all(log, {"run": {"r1": run("r1", steps=steps)}})
    later = [dict(step) for step in steps]
    later[1]["state"] = "completed"
    later.append({"step": 4, "state": "pending"})
    sync_all(log, {"run": {"r1": run("r1", steps=later)}})
    patch = records(log)[-1]
    assert set(patch["list_in"]["steps"]["items"]) == {"1", "4"} and "set" not in patch
    shorter = later[:2]
    sync_all(log, {"run": {"r1": run("r1", steps=shorter)}})     # truncation
    log.close()
    assert opened(tmp_path).entities("run")["r1"]["steps"] == shorter


def test_transaction_evidence_keeps_one_job_binding_and_reads_back_whole(tmp_path):
    log = opened(tmp_path)
    binding = {"job_id": "job-1", "site_id": 1, "pad": "b" * 400}
    evidence = {"type": "transaction", "run_id": "r1", "job_id": "job-1", "outcome": "PASS",
                "job": {"job_id": "job-1", "original_job_binding": binding},
                "original_job_binding": binding}
    log.transaction(evidence)
    assert json.dumps(records(log)[-1]).count("b" * 400) == 1
    data = next(r["data"] for r in log.history(lambda r: r["kind"] == "transaction"))
    assert {k: v for k, v in data.items() if k != "record_id"} == evidence
    assert data["record_id"] == pl.record_digest(evidence)


def test_an_unreferenced_log_releases_its_descriptors(tmp_path):
    import gc
    # The /proc descriptor count is Linux-specific; every platform must
    # nevertheless release ownership after garbage collection.
    before = len(os.listdir("/proc/self/fd")) if sys.platform.startswith("linux") else None
    for index in range(50):
        pl.ProductionLog(tmp_path / str(index) / "production-log")
    gc.collect()
    if before is not None:
        assert len(os.listdir("/proc/self/fd")) - before <= 2
    for index in range(50):
        log = pl.ProductionLog(tmp_path / str(index) / "production-log")
        log.close()
