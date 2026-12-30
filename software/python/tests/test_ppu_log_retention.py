"""#1870: limits of the PPU's server.log and OpenOCD evidence. Host-only.

Only a proven PASS with an explicit ACK line may ever leave the PPU."""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from plasma_core import job_logging
from plasma_core.job_logging import OutputManager, ServerEventLogger

from .test_ppu_site_adapter_evidence import GOOD, abi5, rig, worker
from .test_ppu_stage_c3_site_worker import JOB, Rig
from .test_receipt_end_of_life import started

DAY = 86400
SHA = "a" * 64
FREE = lambda: False  # noqa: E731 - no Site is busy
BUSY = lambda: True  # noqa: E731


def day(moment):
    return datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%d")


# --- server.log ---------------------------------------------------------------------

def old_log(root, age, size=1000, name="server.log"):
    path = root / day(time.time() - age * DAY) / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"x" * size)
    os.utime(path, (time.time() - age * DAY,) * 2)
    return path


def test_log_goes_on_in_the_folder_of_the_new_day(tmp_path, monkeypatch):
    log = ServerEventLogger(tmp_path)
    log.event("INFO", "before")
    first = log.path
    monkeypatch.setattr(job_logging, "_utc_day", lambda moment=None: "2099-01-02")
    log.event("INFO", "after")
    assert "before" in first.read_text() and "after" not in first.read_text()
    assert log.path == tmp_path / "2099-01-02/server.log" and "after" in log.path.read_text()


def test_a_long_log_goes_on_in_a_new_part(tmp_path, monkeypatch):
    monkeypatch.setattr(job_logging, "SERVER_LOG_PART_BYTES", 100)
    log = ServerEventLogger(tmp_path)
    for number in range(9):
        log.event("INFO", f"line{number}", text="y" * 40)
    parts = sorted(log.path.parent.glob("server.log*"))
    assert len(parts) > 2
    text = "".join(part.read_text() for part in parts)
    assert all(text.count(f"line{number} ") == 1 for number in range(9))


def test_log_leaves_by_age_and_the_file_in_use_and_unknown_files_stay(tmp_path):
    log = ServerEventLogger(tmp_path)
    log.event("INFO", "now")
    old, young = old_log(tmp_path, 32), old_log(tmp_path, 28)
    foreign = old_log(tmp_path, 40, name="notes.txt")
    (tmp_path / "other").mkdir()
    (tmp_path / "other/server.log").write_text("not ours")
    assert log.prune(max_days=30, max_bytes=10**9) == 1
    assert not old.parent.exists()
    assert young.exists() and foreign.exists() and (tmp_path / "other/server.log").exists()
    assert log.prune(max_days=0.0001, max_bytes=1, now=time.time() + 90 * DAY) == 1  # clock jump
    assert not young.exists() and "now" in log.path.read_text()


def test_log_leaves_oldest_first_at_the_size_limit(tmp_path):
    log = ServerEventLogger(tmp_path)
    files = [old_log(tmp_path, age) for age in (3, 2, 1)]
    assert log.prune(max_days=30, max_bytes=2000) == 1
    assert [path.exists() for path in files] == [False, True, True]


def test_the_folder_in_use_stays_when_its_last_part_leaves(tmp_path):
    log = ServerEventLogger(tmp_path)  # nothing written yet: only a part is there
    (log.path.parent / "server.log.1").write_bytes(b"x" * 100)
    assert log.prune(max_days=30, max_bytes=10) == 1
    log.event("INFO", "goes on")
    assert "goes on" in log.path.read_text()


def test_one_pass_removes_a_bounded_number_of_logs(tmp_path):
    log = ServerEventLogger(tmp_path)
    for age in range(40, 60):
        old_log(tmp_path, age)
    assert log.prune(max_days=30, max_bytes=10**9) == job_logging.SERVER_LOG_REMOVALS


@pytest.mark.asyncio
async def test_a_failing_log_pass_does_not_stop_the_maintenance(tmp_path, monkeypatch):
    async with started(tmp_path) as batch:
        manager, passes, again = batch.manager, [], asyncio.Event()
        loop = asyncio.get_running_loop()

        def prune(**limits):
            passes.append(limits)
            if len(passes) == 1:
                raise ValueError("unexpected")
            loop.call_soon_threadsafe(again.set)

        monkeypatch.setattr(manager.server_log, "prune", prune)
        monkeypatch.setattr(manager.config.server, "receipt_maintenance_interval_s", 0.01)
        task = asyncio.create_task(manager._maintain_receipts())
        try:
            await asyncio.wait_for(again.wait(), 5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert passes[0] == {"max_days": 30, "max_bytes": 1280 * 1024 ** 2}
        manager.server_log.flush()
        assert "log_retention_failed" in manager.server_log.path.read_text()


# --- the ACK line of the Runtime -----------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,lines", [("PASS", 1), ("FAIL", 0)])
async def test_only_a_verified_pass_ack_is_told(tmp_path, outcome, lines):
    async with started(tmp_path) as batch:
        output = batch.manager.output
        output.evidence_acks = tmp_path / "evidence-acks"
        request = batch.job()
        await batch.run(request, ack=None)
        with pytest.raises(ValueError):
            await batch.ack(request, "PASS", debug_evidence_sha256="bad")
        assert not output.evidence_acks.exists()  # a refused ACK tells nothing
        assert await batch.ack(request, outcome) == "ACKNOWLEDGED"
        assert await batch.ack(request, "PASS") == "EXPIRED"  # an absent Receipt is no ACK
        text = "".join(path.read_text() for path in output.evidence_acks.glob("*.log"))
        assert text.count("\n") == lines
        if lines:
            match = abi5._ACK_LINE.fullmatch(text.encode())
            assert match and match[2].decode() == request.job_id  # both sides agree on the form


@pytest.mark.asyncio
async def test_an_ack_line_that_cannot_be_written_does_not_stop_the_ack(tmp_path):
    async with started(tmp_path) as batch:
        (tmp_path / "file").write_text("")
        batch.manager.output.evidence_acks = tmp_path / "file"
        assert await batch.run(batch.job()) == "success"


def test_ack_files_leave_after_their_days(tmp_path):
    output = OutputManager(tmp_path / "output", evidence_acks=tmp_path / "acks")
    output.evidence_acks.mkdir()
    for age in (0, 6, 9):
        (output.evidence_acks / f"{day(time.time() - age * DAY)}.log").write_text("")
    output.prune_evidence_acks()
    assert len(list(output.evidence_acks.iterdir())) == 2


# --- OpenOCD evidence ------------------------------------------------------------------

class Store:
    def __init__(self, tmp_path, **options):
        self.adapter, _ = rig(tmp_path, **options)
        self.root = tmp_path / "private"
        self.acks = tmp_path / "acks"
        self.acks.mkdir()

    def job(self, job_id, result="PASS", site=2):
        self.adapter.evidence_job[site] = job_id
        self.adapter.run(site, "probe", deadline=time.monotonic() + 5,
                         cancel=worker.threading.Event())
        self.adapter.record_result(site, result)
        [path] = [path for path in self.root.glob(f"site{site}-{job_id}-*.json")][-1:]
        return path

    def ack(self, *jobs, site=2, moment=None, text=None):
        with (self.acks / f"{day(time.time())}.log").open("a") as stream:
            for job_id in jobs:
                stream.write(f"PASS {site} {job_id} {SHA} {moment or time.time_ns()}\n")
            stream.write(text or "")

    def run(self, busy=FREE):
        return self.adapter.maintain_evidence(self.acks, busy)

    def closed(self):
        return sorted(path.name for path in self.root.glob("closed/*/*.json"))

    def restart(self):
        self.adapter._evidence_read, self.adapter._evidence_closed = {}, None

    def age(self, days):
        """Every closed day becomes ``days`` older."""
        for folder in list((self.root / "closed").iterdir()):
            moment = datetime.fromisoformat(folder.name + "T12:00+00:00").timestamp()
            folder.rename(folder.with_name(day(moment - days * DAY)))
        self.restart()


def change(path, **fields):
    path.write_text(json.dumps({**json.loads(path.read_text()), **fields}))


def test_record_names_its_job_and_result(tmp_path):
    store = Store(tmp_path)
    record = json.loads(store.job("job-1").read_text())
    assert (record["job_id"], record["result"]) == ("job-1", "PASS")
    assert not list(store.root.glob("*.tmp"))


def test_pass_with_its_ack_closes_and_leaves_after_its_days(tmp_path):
    store = Store(tmp_path)
    path = store.job("job-1")
    assert store.run() == {"closed": 0, "removed": 0} and path.exists()  # no ACK yet
    store.ack("job-1")
    assert store.run() == {"closed": 1, "removed": 0}
    assert store.closed() == [path.name] and not list(store.root.glob("site*"))
    store.age(29)
    assert store.run()["removed"] == 0
    store.age(2)
    assert store.run()["removed"] == 2
    assert not list((store.root / "closed").iterdir())


@pytest.mark.parametrize("spoil", [
    lambda s, p: change(p, result="FAIL"),
    lambda s, p: change(p, result="UNKNOWN"),
    lambda s, p: change(p, schema="plasma.ppu.openocd-evidence.v1"),
    lambda s, p: change(p, schema="something.else"),
    lambda s, p: change(p, safe_off_verified=False),
    lambda s, p: change(p, openocd_rc=1),
    lambda s, p: change(p, termination_reason="OPERATION_TIMEOUT"),
    lambda s, p: change(p, job_id="job-2"),
    lambda s, p: change(p, site=1),
    lambda s, p: change(p, captured_unix_ns=time.time_ns() + 10**12),
    lambda s, p: p.write_text("{"),
    lambda s, p: p.write_text("[]"),
    lambda s, p: p.write_bytes(b"\xff"),
    lambda s, p: p.with_suffix(".stdout").write_bytes(b"changed"),
    lambda s, p: p.with_suffix(".stdout").unlink(),
    lambda s, p: (p.rename(s.root / "x"), p.symlink_to(s.root / "x")),
], ids=["fail", "unknown", "v1", "foreign", "no-safe-off", "rc", "terminated", "other-job",
        "other-site", "ack-is-older", "torn", "not-a-record", "not-text", "raw-changed",
        "raw-missing", "symlink"])
def test_everything_else_stays_even_with_an_ack_and_no_space(tmp_path, monkeypatch, spoil):
    store = Store(tmp_path)
    path = store.job("job-1")
    spoil(store, path)
    before = sorted(os.listdir(store.root))
    store.ack("job-1")
    monkeypatch.setattr(abi5, "EVIDENCE_MAX_BYTES", 0)
    monkeypatch.setattr(abi5, "EVIDENCE_DAYS", -5)
    assert store.run() == {"closed": 0, "removed": 0}
    assert sorted(os.listdir(store.root)) == before


def test_records_of_an_older_release_stay(tmp_path):
    store = Store(tmp_path)
    store.root.mkdir(mode=0o700)
    for suffix in ("json", "stdout"):
        (store.root / f"site2-abcdefgh.{suffix}").write_text("{}")
    store.ack("abcdefgh", "site2")
    assert store.run()["closed"] == 0 and len(os.listdir(store.root)) == 2


def test_failed_attempt_of_a_job_that_passed_later_stays(tmp_path):
    store = Store(tmp_path)
    failed = store.job("job-1", "FAIL")
    store.job("job-1", "PASS")
    store.ack("job-1")
    assert store.run()["closed"] == 1
    assert failed.exists() and failed.with_suffix(".stdout").exists()


def test_a_result_that_cannot_be_written_stays_unknown(tmp_path, monkeypatch):
    store = Store(tmp_path)
    monkeypatch.setattr(abi5.os, "replace", lambda *_: (_ for _ in ()).throw(OSError(28, "full")))
    path = store.job("job-1")
    assert json.loads(path.read_text())["result"] == "UNKNOWN"
    assert not list(store.root.glob("*.tmp"))


def test_ack_lines_that_are_damaged_or_still_written(tmp_path):
    store = Store(tmp_path)
    for name in ("job-1", "job-2"):
        store.job(name)
    store.ack(text="FAIL 2 job-1 " + SHA + " 9\nPASS 2 ../job-1 x\n" + "z" * 3000 + "\n")
    line = f"PASS 2 job-1 {SHA} {time.time_ns()}\n"
    store.ack(text=line[:30])
    assert store.run()["closed"] == 0
    store.ack(text=line[30:])
    store.ack("job-2")
    assert store.run()["closed"] == 2


def test_a_restart_reads_the_lines_again_and_changes_nothing(tmp_path):
    store = Store(tmp_path)
    store.job("job-1")
    store.ack("job-1")
    assert store.run()["closed"] == 1
    store.restart()
    assert store.run() == {"closed": 0, "removed": 0}
    assert len(store.closed()) == 1


def test_a_crash_between_the_two_moves_loses_nothing(tmp_path, monkeypatch):
    store = Store(tmp_path)
    path = store.job("job-1")
    store.ack("job-1")
    real, moves = os.rename, []

    def once(source, target):
        moves.append(source)
        if len(moves) == 2:
            raise OSError(5, "power cut")
        real(source, target)

    monkeypatch.setattr(abi5.os, "rename", once)
    store.run()
    monkeypatch.setattr(abi5.os, "rename", real)
    store.restart()
    store.run()
    assert store.closed() == [path.name] and path.with_suffix(".stdout").exists()


def fill(store, ages):
    for number, age in enumerate(ages):
        store.job(f"job-{number}")
        store.ack(f"job-{number}")
        store.run()
        [today] = [f for f in (store.root / "closed").iterdir() if f.name == day(time.time())]
        if age:
            today.rename(today.with_name(day(time.time() - age * DAY)))
    store.restart()


def test_size_limit_removes_the_oldest_day_first(tmp_path, monkeypatch):
    store = Store(tmp_path)
    fill(store, (5, 3, 0))
    one = sum(store.adapter._closed_sizes().values()) // 3
    monkeypatch.setattr(abi5, "EVIDENCE_MAX_BYTES", 2 * one)
    assert store.run()["removed"] == 2
    assert [name[:11] for name in store.closed()] == ["site2-job-1", "site2-job-2"]


def test_low_free_space_lowers_the_limit(tmp_path, monkeypatch):
    store = Store(tmp_path)
    fill(store, (5, 0))
    failed = store.job("bad", "FAIL")
    disk = os.statvfs(store.root)
    monkeypatch.setattr(abi5.os, "statvfs", lambda _path: SimpleNamespace(
        f_bavail=0, f_frsize=disk.f_frsize))
    assert store.run()["removed"] == 4
    assert store.closed() == [] and failed.exists()


def test_a_pass_is_bounded_and_smaller_while_a_job_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(abi5, "EVIDENCE_STEPS", 6)
    monkeypatch.setattr(abi5, "EVIDENCE_STEPS_BUSY", 2)
    store = Store(tmp_path)
    jobs = [f"job-{number}" for number in range(9)]
    for name in jobs:
        store.job(name)
    store.ack(*jobs)
    assert [store.run(BUSY)["closed"], store.run()["closed"], store.run()["closed"]] == [2, 6, 1]
    store.age(40)
    assert [store.run(BUSY)["removed"], store.run()["removed"]] == [2, 6]


def test_an_unknown_file_in_a_closed_day_stays_and_blocks_nothing(tmp_path):
    store = Store(tmp_path)
    fill(store, (40, 35))
    [first, _second] = sorted((store.root / "closed").iterdir())
    (first / "note").write_text("by hand")
    assert store.run()["removed"] == 4
    assert os.listdir(store.root / "closed") == [first.name] and os.listdir(first) == ["note"]


# --- the Worker gives the record its Job and its final result ------------------------------

@pytest.mark.parametrize("log,rc,result", [(GOOD, 0, "PASS"), (GOOD, 1, "FAIL"),
                                           (b"no proof\n", 0, "UNKNOWN")])
def test_worker_records_job_and_final_result(tmp_path, log, rc, result):
    (tmp_path / "abi5").mkdir()
    adapter, _ = rig(tmp_path / "abi5", log=log, rc=rc)
    adapter.identity = lambda: {"image_id": "one"}
    unit = Rig(tmp_path, adapter)
    try:
        child = unit.package("print(json.dumps(call({'op':'probe','site':2})))\n")
        unit.open(child)
        unit.go(child)
    finally:
        unit.close()
    [path] = (tmp_path / "abi5/private").glob("*.json")
    record = json.loads(path.read_text())
    assert (record["job_id"], record["result"]) == (JOB, result)
    assert adapter.evidence_job == {}
    acks = tmp_path / "acks"
    acks.mkdir()
    (acks / f"{day(time.time())}.log").write_text(f"PASS 2 {JOB} {SHA} {time.time_ns()}\n")
    unit.core.maintain_evidence(acks)
    assert path.exists() is (result != "PASS")
