"""Rotation deletes whole log files that nothing depends on (#1957, PR 2).

Only files this Manager version wrote and marked, only when the permanent
record holds every line and is on disk, and never a file an open Run needs.
The permanent record itself is never deleted. Temporary directories only.
"""
from __future__ import annotations

import json
import os
import shutil

import pytest

from plasma_manager import production_log as pl

from .event_log_fixture import log_files
from .test_manager_event_log import Clock, new_run, opened, set_run
from .test_production_history import parts


def names(log):
    return [path.name for path in log_files(log.directory)]


def kept_names(log):
    return [path.name for path in log_files(log.history)]


def reclaimed(log):
    return [entry for entry in log.console(limit=2000)["events"] if entry["event"] == "LOG.RECLAIMED"]


def closed_run(log, key):
    log.append([new_run(key)], barrier=True)
    log.append([set_run(key, "RUN.RESULT", close=True, outcome="PASS")], barrier=True)


def fill(tmp_path, files=3, **kwargs):
    """``files`` rotations with one finished Run each."""
    log = opened(tmp_path, Clock(), **kwargs)
    for index in range(files):
        closed_run(log, f"r{index}")
        log.rotate("manual")
    return log


def no_reclaim(monkeypatch):
    monkeypatch.setattr(pl.ProductionLog, "_reclaim", lambda self: None)


# ------------------------------------------------------------ what is deleted
def test_only_the_active_file_and_the_one_before_stay(tmp_path):
    log = opened(tmp_path, Clock())
    before = []
    for index in range(12):
        closed_run(log, f"r{index}")
        before = [line for line in parts(log.directory) if line[0] not in
                  {name for name, _, _ in before}] + before
        log.rotate("manual")
        assert len(names(log)) <= 2
    assert names(log) == kept_names(log)[-2:] and len(kept_names(log)) == 13
    # Every text that was ever written is in the permanent record, once.
    text = [line for _, line, _ in parts(log.history)]
    assert {line for _, line, _ in before} <= set(text) and len(text) == len(set(text))
    seqs = [int(line.split(b" ")[1]) for line in text]
    assert seqs == list(range(1, seqs[-1] + 1))
    lines = reclaimed(log)
    assert len(lines) == 11 and all("; kept" not in entry["line"] for entry in lines)
    log.close()
    again = opened(tmp_path, Clock())                               # HEAD's file is there
    assert again.recovered_last_seq == seqs[-1] or again.recovered_last_seq == seqs[-1] + 1


def test_start_up_deletes_nothing_the_next_rotation_does(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        no_reclaim(patch)
        log = fill(tmp_path)
        log.close()
    have = names(log)
    log = opened(tmp_path, Clock())
    assert names(log)[:-1] == have
    log.rotate("manual")
    log.rotate("manual")
    log.rotate("manual")
    assert len(names(log)) == 2


# ----------------------------------------------------------- what keeps a file
def test_an_open_run_keeps_its_first_file_and_its_evidence(tmp_path):
    log = opened(tmp_path, Clock())
    log.append([new_run("r1")], barrier=True)
    first = log._file
    log.rotate("manual")
    log.append([pl.event("RUN.EVIDENCE", "evidence", category="DAT", entity="run", key="r1",
                         set={"outcome": "PASS"}, ref="evidence_ref", evidence={"job_id": "j"},
                         evidence_sha256=pl.record_digest({"job_id": "j"}))], barrier=True)
    second = log._file
    ref = log.entities("run")["r1"]["evidence_ref"]
    assert ref["file"] == second
    for index in range(6):                                          # production goes on
        closed_run(log, f"x{index}")
        log.rotate("manual")
    assert names(log)[:2] == [first, second] and len(names(log)) == 4
    log.close()                                                     # also after a restart
    log = opened(tmp_path, Clock())
    for _ in range(4):
        log.rotate("manual")
    assert names(log)[:2] == [first, second] and len(names(log)) == 4
    assert log.read_record(second, ref["offset"], ref["length"])["event"] == "RUN.EVIDENCE"
    log.append([set_run("r1", "RUN.ACKED", close=True)])            # resolved: released
    log.rotate("manual")
    log.rotate("manual")
    assert len(names(log)) == 2 and first not in names(log)


def test_an_open_batch_is_recovered_whole_without_its_old_files(tmp_path):
    log = opened(tmp_path, Clock())
    log.append([pl.event("BATCH.ACCEPTED", "b", entity="batch", key="b1", new={"state": "running"}),
                pl.event("SITE.ACCEPTED", "s", entity="unit", key="b1#0", new={"site_id": 1})],
               barrier=True)
    first = log._file
    for index in range(5):
        log.append([pl.event("SITE.UPDATE", "s", entity="unit", key="b1#0", set={"n": index})])
        log.rotate("manual")
    assert first not in names(log)
    log.close()
    again = opened(tmp_path, Clock())
    assert again.entities("batch") == {"b1": {"state": "running"}}
    assert again.entities("unit") == {"b1#0": {"site_id": 1, "n": 4}}


def test_a_run_of_unknown_origin_stops_every_deletion(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        no_reclaim(patch)
        log = fill(tmp_path)
    log.append([new_run("open")], barrier=True)
    log._first_file["run"].pop("open")
    have = names(log)
    log.rotate("manual")
    assert names(log)[:-1] == have


def without_proof(line):
    head, _, data = line.partition(b"\t")
    data = json.loads(data)
    del data["previous_complete"]
    return head + b"\t" + pl._dumps(data) + b"\n"


@pytest.mark.parametrize("how", ["unmarked", "false"])
def test_a_file_without_the_mark_is_never_deleted(tmp_path, monkeypatch, how):
    """Written by a Manager before this change (also #1957 PR 1)."""
    frame = pl.ProductionLog._open_line

    def older(self, *args, **kwargs):
        return without_proof(frame(self, *args, **kwargs)).replace(
            b'"reclaimable":true', b'"reclaimable":false' if how == "false" else b'"older":true')
    with monkeypatch.context() as patch:
        patch.setattr(pl.ProductionLog, "_open_line", older)
        no_reclaim(patch)
        log = fill(tmp_path, files=5)
        log.close()
    old = names(log)
    before = {name: (log.directory / name).read_bytes() for name in old}
    log = opened(tmp_path, Clock())
    for index in range(5):
        closed_run(log, f"n{index}")
        log.rotate("manual")
    assert names(log)[:-2] == old                                   # and only those
    assert all((log.directory / name).read_bytes() == data for name, data in before.items())
    assert not any("; kept" in entry["line"] for entry in reclaimed(log))


def cut(path):
    path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-1]))


def longer(path):
    path.write_bytes(path.read_bytes() + path.read_bytes().splitlines(keepends=True)[-1])


def other_json(path):
    data = path.read_bytes()
    assert b"previous_file" in data
    path.write_bytes(data.replace(b"previous_file", b"previous_fILE", 1))


def other_text(path):
    data = path.read_bytes()
    assert b" RUN.RESULT " in data
    path.write_bytes(data.replace(b" RUN.RESULT ", b" RUN.RESULX ", 1))


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("damage", [cut, longer, other_json, other_text, os.unlink])
def test_a_file_whose_permanent_record_differs_stays(tmp_path, monkeypatch, damage, restart):
    """Seen by its identity, which the next file records, also after a restart."""
    with monkeypatch.context() as patch:
        no_reclaim(patch)
        log = fill(tmp_path)
    target = names(log)[1]
    if restart:
        log.close()
    damage(log.history / target)
    left = (log.history / target).read_bytes() if damage is not os.unlink else None
    if restart:
        log = opened(tmp_path, Clock())
        if left is not None:
            assert (log.history / target).read_bytes() == left       # never repaired silently
    for _ in range(3):
        log.rotate("manual")
    # A removed copy also held the proof of the file before it: both stay.
    assert target in names(log) and len(names(log)) == (4 if damage is os.unlink else 3)
    notes = [entry for entry in reclaimed(log) if target in entry["line"].split("; kept")[-1]
             and "; kept" in entry["line"]]
    assert len(notes) == 1                                           # said once
    assert all(entry["severity"] == "WARN" for entry in notes)


def test_a_file_with_a_torn_end_stays(tmp_path):
    log = opened(tmp_path, Clock())
    log.append([new_run("r1")], barrier=True)
    log.append([set_run("r1", "RUN.RESULT", close=True, outcome="PASS")], barrier=True)
    torn = log._file
    log.close()
    with (log.directory / torn).open("ab") as stream:
        stream.write(b"2026-12-15T00:00:00+00:00 99 INFO PPU RUN.RES")
    log = opened(tmp_path, Clock())
    for _ in range(4):
        log.rotate("manual")
    assert names(log)[0] == torn and len(names(log)) == 3


def test_neither_a_restart_nor_a_rotation_reads_an_older_file(tmp_path, monkeypatch):
    """Start-up reads the last file only; the next file's first line says that
    an older one is complete."""
    with monkeypatch.context() as patch:
        no_reclaim(patch)
        log = fill(tmp_path, files=4)
        log.close()
    have, read = names(log), []
    lines, whole = pl.iter_lines, pl.Path.read_bytes
    with monkeypatch.context() as patch:
        patch.setattr(pl, "iter_lines", lambda path, **k: (read.append(path.name), lines(path, **k))[1])
        patch.setattr(pl.Path, "read_bytes", lambda self: (read.append(self.name), whole(self))[1])
        log = opened(tmp_path, Clock())
        assert not set(read) & set(have[:-1])
        read.clear()
        for _ in range(3):
            log.rotate("manual")
        assert not set(read) & set(have)
    assert not set(have[:-1]) & set(names(log))


def test_a_marked_file_without_the_proof_is_never_deleted(tmp_path, monkeypatch):
    """Written by #1966, which kept the proof in memory only."""
    frame = pl.ProductionLog._open_line

    def older(self, *args, **kwargs):
        return without_proof(frame(self, *args, **kwargs))
    with monkeypatch.context() as patch:
        patch.setattr(pl.ProductionLog, "_open_line", older)
        log = fill(tmp_path, files=4)
        log.close()
    old = names(log)
    assert len(old) == 5
    log = opened(tmp_path, Clock())
    for _ in range(5):
        log.rotate("manual")
    # Its last file was compared at this start-up like any last file.
    assert names(log)[:-2] == old[:-1]


@pytest.mark.parametrize("restart", [False, True])
def test_the_permanent_record_is_on_disk_before_the_log_file_goes(tmp_path, monkeypatch, restart):
    log, order = opened(tmp_path, Clock()), []
    fsync, unlink = os.fsync, pl.Path.unlink
    closed_run(log, "r")
    target = log._file
    if restart:                                                     # lines written, never synced
        log._supersede()
    kept = os.stat(log.history / target).st_ino
    monkeypatch.setattr(os, "fsync", lambda fd: (order.append(("sync", os.fstat(fd).st_ino)),
                                                 fsync(fd))[1])
    monkeypatch.setattr(pl.Path, "unlink", lambda self, *a, **k: (
        order.append(("unlink", self.name)), unlink(self, *a, **k))[1])
    if restart:
        log = opened(tmp_path, Clock())
    log.rotate("manual")
    log.rotate("manual")
    assert order.index(("sync", kept)) < order.index(("unlink", target))


# ------------------------------------------------------------------- failures
def test_a_file_that_cannot_be_deleted_is_tried_again(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        no_reclaim(patch)
        log = fill(tmp_path, files=6)
    stuck = names(log)[0]
    unlink = pl.Path.unlink

    def busy(self, *args, **kwargs):
        if self.name == stuck and self.parent == log.directory:
            raise PermissionError(13, "in use")
        return unlink(self, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(pl.Path, "unlink", busy)
        for _ in range(5):
            log.rotate("manual")
        assert names(log)[0] == stuck and len(names(log)) == 3       # the others go
        assert log.failure() is None
        closed_run(log, "after")                                     # production goes on
    log.rotate("manual")
    assert stuck not in names(log)


@pytest.mark.skipif(os.name != "nt", reason="Windows refuses to delete an open file")
def test_windows_keeps_an_open_file_and_deletes_it_later(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        no_reclaim(patch)
        log = fill(tmp_path)
    target = names(log)[0]
    with (log.directory / target).open("rb"):
        log.rotate("manual")
        assert target in names(log) and log.failure() is None
    log.rotate("manual")
    log.rotate("manual")
    assert target not in names(log)


def test_one_rotation_compares_a_bounded_number_of_files(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        no_reclaim(patch)
        log = fill(tmp_path, files=9)
    left = len(names(log))
    while left > 2:
        log.rotate("manual")
        now = len(names(log))
        assert now == max(2, left + 1 - pl.RECLAIM_FILES)
        left = now
        assert log.stats["rotations"] < 40


@pytest.mark.parametrize("step", ["_reclaim", "_pair", "unlink", "append"])
def test_a_crash_at_any_step_of_the_rotation_loses_nothing(tmp_path, monkeypatch, step):
    class Crash(BaseException):
        pass

    with monkeypatch.context() as patch:
        no_reclaim(patch)
        log = fill(tmp_path)
    log.append([new_run("open")], barrier=True)
    text = [line for _, line, _ in parts(log.history)]
    target = names(log)[0]
    unlink, append = pl.Path.unlink, pl.ProductionLog.append

    def crash(*_args, **_kwargs):
        raise Crash

    def gone(self, *args, **kwargs):
        unlink(self, *args, **kwargs)
        if self.name == target:                                     # Windows also unlinks temporary files
            raise Crash
    with monkeypatch.context() as patch:
        if step == "unlink":
            patch.setattr(pl.Path, "unlink", gone)
        elif step == "append":
            patch.setattr(pl.ProductionLog, "append", lambda self, events, **k: (
                crash() if events[0]["event"] == "LOG.RECLAIMED" else append(self, events, **k)))
        else:
            patch.setattr(pl.ProductionLog, step, crash)
        with pytest.raises(Crash):
            log.rotate("manual")
    assert (target in names(log)) == (step in ("_reclaim", "_pair"))
    log._supersede()                                                # the process is gone
    again = opened(tmp_path, Clock())
    assert set(again.entities("run")) == {"open"}
    assert [line for _, line, _ in parts(again.history)][:len(text)] == text
    for _ in range(4):
        again.rotate("manual")
    assert target not in names(again)


def test_a_failed_write_while_reclaiming_latches_like_any_other(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        no_reclaim(patch)
        log = fill(tmp_path)
    write = pl.ProductionLog._write

    def full(self, lines, **kwargs):
        if b" LOG.RECLAIMED " in lines[0][0]:
            self._failure = "PRODUCTION_LOG_STORAGE_FULL"
            raise pl.ProductionLogError(self._failure, "no space")
        return write(self, lines, **kwargs)
    monkeypatch.setattr(pl.ProductionLog, "_write", full)
    with pytest.raises(pl.ProductionLogError):
        log.rotate("manual")
    assert log.failure() == "PRODUCTION_LOG_STORAGE_FULL"
    left = names(log)
    with pytest.raises(pl.ProductionLogError):
        log.rotate("manual")
    assert names(log) == left                                       # latched: nothing goes
    assert len(kept_names(log)) == len(left) + 2 or len(kept_names(log)) > len(left)


# --------------------------------------------------------------------- readers
@pytest.mark.parametrize("full", [False, True])
def test_a_scan_that_meets_a_reclaimed_file_never_skips_it(tmp_path, monkeypatch, full):
    with monkeypatch.context() as patch:
        no_reclaim(patch)
        log = fill(tmp_path)
    wanted = [r["seq"] for r in log.scan(events=["RUN.RESULT"], full=full)]
    assert len(wanted) == 3
    found, scan = [], log.scan(events=["RUN.RESULT"], full=full)
    found.append(next(scan)["seq"])                                 # listed, reading
    for _ in range(3):
        log.rotate("manual")
    assert len(names(log)) == 2
    if full:                                                        # never a partial answer
        with pytest.raises(pl.ProductionLogError) as caught:
            list(scan)
        assert caught.value.code == "PRODUCTION_LOG_DETAIL_UNAVAILABLE"
    else:
        assert found + [r["seq"] for r in scan] == wanted


def test_the_console_history_never_skips_a_reclaimed_file(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        no_reclaim(patch)
        log = fill(tmp_path)
    day = f"{log._file[:4]}-{log._file[4:6]}-{log._file[6:8]}"
    log.flush_pending()
    before = log.console_history(day)["events"]
    real, done = pl.history_paths, []

    def listed_then_reclaimed(directory, **kwargs):
        paths = real(directory, **kwargs)
        if kwargs.get("full") and not done:
            done.append(True)
            for name in names(log)[:-2]:
                (log.directory / name).unlink()
        return paths
    monkeypatch.setattr(pl, "history_paths", listed_then_reclaimed)
    after = log.console_history(day)["events"]
    assert done and [e["line"].split("\t")[0] for e in after] == [
        e["line"].split("\t")[0] for e in before]
    assert after[0]["permanent_only"] and not before[0]["permanent_only"]


def test_files_and_downloads_are_the_permanent_record(tmp_path):
    log = fill(tmp_path, files=4)
    files = log.files()
    assert [f["name"] for f in files] == kept_names(log) and len(files) == 5
    assert [f["state"] for f in files] == ["HISTORY"] * 4 + ["ACTIVE"]
    name = files[0]["name"]
    assert name not in names(log)
    whole = log.read_chunk(name, 0, 1 << 20)
    assert whole["data"].encode() == (log.history / name).read_bytes()
    assert whole["size"] == files[0]["size"]


def test_every_part_of_a_download_names_its_file(tmp_path):
    log = fill(tmp_path)
    name = log._file
    closed_run(log, "r9")
    part = log.read_chunk(name, 0, 100)
    for index in range(4):                                          # active, then history
        closed_run(log, f"z{index}")
        log.rotate("manual")
    assert name not in names(log)
    rest = log.read_chunk(name, part["next_offset"], 1 << 20)
    assert rest["file_id"] == part["file_id"]
    assert (part["data"] + rest["data"]).encode() == (log.history / name).read_bytes()
    copy = log.history / "copy"
    shutil.copy(log.history / name, copy)
    os.replace(copy, log.history / name)                            # another file, same name
    assert log.read_chunk(name, 0, 100)["file_id"] != part["file_id"]


# ---------------------------------------------------------- capacity, versions
def test_the_log_stays_bounded_while_much_more_is_written(tmp_path):
    log = opened(tmp_path, Clock())
    log.update_settings({"max_file_bytes": pl.MIN_MAX_FILE_BYTES})
    log.append([new_run("unknown", outcome="OUTCOME_UNKNOWN")], barrier=True)
    blob, most, n = "x" * 60000, 0, 0
    while log.stats["bytes_written"] < 24 * pl.MIN_MAX_FILE_BYTES:
        n += 1
        log.append([new_run(f"r{n}", blob=blob)])
        log.append([set_run(f"r{n}", "RUN.RESULT", close=True, outcome="PASS")], barrier=True)
        most = max(most, len(names(log)))
    assert most == 3                                                # one for the UNKNOWN
    log.append([set_run("unknown", "RUN.UNKNOWN_ACKNOWLEDGED", close=True, acknowledged=True)],
               barrier=True)
    log.rotate("manual")
    log.rotate("manual")
    assert len(names(log)) == 2
    results = [r for r in log.scan(events=["RUN.RESULT"])]
    assert len(results) == len({r["seq"] for r in results}) == n


def test_the_mark_is_the_only_change_of_the_format(tmp_path):
    log = opened(tmp_path, Clock())
    first = pl.parse_line((log.directory / log._file).read_bytes().splitlines()[0])
    assert first["data"]["reclaimable"] is True
    assert json.loads((log.history / log._file).read_bytes().splitlines()[0].split(b"\t")[1]) == {
        "schema": pl.SCHEMA, "previous_file": None, "previous_complete": None}
    assert first["data"]["previous_complete"] is None
    done = log._file
    log.rotate("manual")
    proof = pl.parse_line((log.history / log._file).read_bytes().splitlines()[0])["data"]
    assert proof["previous_complete"] == log._pair(done) and proof["previous_file"] == done


def test_a_new_log_after_an_archive_deletes_nothing_and_keeps_all_history(tmp_path):
    """#1950 start-new after a reclaim: permanent files have no log file."""
    log = fill(tmp_path, files=5)
    log.close()
    text = [line for _, line, _ in parts(log.history)]
    assert len(kept_names(log)) == 6 and len(names(log)) == 2
    archive = tmp_path / "archive"
    archive.mkdir()
    os.replace(log.directory, archive / log.directory.name)
    before = {path.name: path.read_bytes() for path in log_files(archive / log.directory.name)}
    pl.start_new_log(tmp_path, archive)
    log = opened(tmp_path, Clock())
    for index in range(4):
        closed_run(log, f"n{index}")
        log.rotate("manual")
    now = [line for _, line, _ in parts(log.history)]
    assert now[:len(text)] == text and len(names(log)) == 2
    seqs = [int(line.split(b" ")[1]) for line in now]
    assert seqs == sorted(set(seqs))
    assert len(list(log.scan(events=["RUN.RESULT"]))) == 9           # each Run once
    assert before == {path.name: path.read_bytes()
                      for path in log_files(archive / log.directory.name)}


def test_a_staged_log_without_a_permanent_record_deletes_nothing(tmp_path):
    log = pl.ProductionLog(tmp_path / "staged", clock=Clock())
    for index in range(4):
        closed_run(log, f"r{index}")
        log.rotate("manual")
    assert len(names(log)) == 5
    assert b"reclaimable" not in (log.directory / names(log)[0]).read_bytes()
