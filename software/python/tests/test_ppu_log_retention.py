"""#1870: limits of the PPU's server.log and OpenOCD evidence. Host-only.

Only a proven PASS with an explicit ACK line may ever leave the PPU, and only
while every Site is idle."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import threading
import time
from datetime import datetime, timezone
from functools import partial
from types import SimpleNamespace

import pytest

from plasma_core import job_logging
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.job_logging import OutputManager, ServerEventLogger
from plasma_core.models import new_job_id
from plasma_server import site_manager
from plasma_server.runtime_control import RuntimeControlServer

from .test_ppu_site_adapter_evidence import GOOD, abi5, rig, worker
from .test_ppu_stage_c3_site_worker import JOB, Rig
from .test_receipt_end_of_life import started

import ppu_site_worker_service as service  # noqa: E402  (path set by the Worker tests)

DAY = 86400
SHA = "a" * 64


def give_space(monkeypatch, real=os.statvfs):
    """The free space of the test host decides nothing; a test sets its own."""
    def roomy(path):
        disk = real(path)
        return SimpleNamespace(**{
            **{name: getattr(disk, name) for name in dir(disk) if name.startswith("f_")},
            "f_bavail": 100 * 1024 ** 3 // disk.f_frsize})
    monkeypatch.setattr(os, "statvfs", roomy)


@pytest.fixture(autouse=True)
def enough_space(monkeypatch):
    give_space(monkeypatch)


def day(moment):
    return datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%d")


# --- server.log ---------------------------------------------------------------------

def prune(log, **limits):
    paths = log.expired(**{"now": time.time(), **limits})
    for path in paths:
        log.remove(path)
    return len(paths)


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
    assert prune(log, max_days=30, max_bytes=10**9) == 1
    assert not old.parent.exists()
    assert young.exists() and foreign.exists() and (tmp_path / "other/server.log").exists()
    assert prune(log, max_days=0.0001, max_bytes=1, now=time.time() + 90 * DAY) == 1  # clock jump
    assert not young.exists() and "now" in log.path.read_text()


@pytest.mark.parametrize("name", [
    "server.log.backup", "server.log.1.backup", "server.log.bak", "server.log.1.gz", "server.log.gz",
    "server.log.", "server.log.0", "server.log.01", "server.log.-1", "server.log.1\n", "server.log2",
    "server.log~", "server.log.\u0661", "my-server.log", "SERVER.LOG"])
def test_only_names_of_the_logger_leave_or_count(tmp_path, name):
    log = ServerEventLogger(tmp_path)
    kept = old_log(tmp_path, 40, size=5000, name=name)
    young = old_log(tmp_path, 2)
    # Neither the age nor the size of such a file removes anything.
    assert prune(log, max_days=30, max_bytes=2000) == 0
    assert kept.stat().st_size == 5000 and young.exists()
    # The logger's own files of the same day still leave; the folder stays.
    own = [old_log(tmp_path, 40, name=part) for part in ("server.log", "server.log.1", "server.log.12")]
    assert prune(log, max_days=30, max_bytes=10**9) == 3
    assert not any(path.exists() for path in own) and kept.exists() and young.exists()


def test_log_leaves_oldest_first_at_the_size_limit(tmp_path):
    log = ServerEventLogger(tmp_path)
    files = [old_log(tmp_path, age) for age in (3, 2, 1)]
    assert prune(log, max_days=30, max_bytes=2000) == 1
    assert [path.exists() for path in files] == [False, True, True]


def test_the_folder_in_use_stays_when_its_last_part_leaves(tmp_path):
    log = ServerEventLogger(tmp_path)  # nothing written yet: only a part is there
    (log.path.parent / "server.log.1").write_bytes(b"x" * 100)
    assert prune(log, max_days=30, max_bytes=10) == 1
    log.event("INFO", "goes on")
    assert "goes on" in log.path.read_text()


def test_one_pass_removes_a_bounded_number_of_logs(tmp_path):
    log = ServerEventLogger(tmp_path)
    for age in range(40, 60):
        old_log(tmp_path, age)
    assert prune(log, max_days=30, max_bytes=10**9) == job_logging.SERVER_LOG_REMOVALS


@pytest.mark.asyncio
async def test_a_failing_log_pass_does_not_stop_the_maintenance(tmp_path, monkeypatch):
    async with started(tmp_path) as batch:
        manager, passes, again = batch.manager, [], asyncio.Event()
        loop = asyncio.get_running_loop()

        batch.release()

        def expired(**limits):
            passes.append(limits)
            if len(passes) == 1:
                raise ValueError("unexpected")
            loop.call_soon_threadsafe(again.set)
            return []

        monkeypatch.setattr(manager.server_log, "expired", expired)
        monkeypatch.setattr(manager.config.server, "receipt_maintenance_interval_s", 0.01)
        task = asyncio.create_task(manager._keep_logs())
        try:
            await asyncio.wait_for(again.wait(), 5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert passes[0] == {"max_days": 30, "max_bytes": 1280 * 1024 ** 2, "now": None}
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
    for age in (0, 29, 32):
        (output.evidence_acks / f"{day(time.time() - age * DAY)}.log").write_text("")
    assert [path.stem for path in output.expired_evidence_acks(time.time())] == [day(time.time() - 32 * DAY)]


# --- OpenOCD evidence ------------------------------------------------------------------

class Store:
    def __init__(self, tmp_path, tool="openocd", **options):
        self.adapter, _ = rig(tmp_path, **options)
        self.adapter.tool = tool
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
            for job_id in (*jobs, *[new_job_id()] * bool(jobs)):  # the last one proves the clock
                stream.write(f"PASS {site} {job_id} {SHA} {moment or time.time_ns()}\n")
            stream.write(text or "")

    def run(self, may_go_on=lambda: True):
        done = self.adapter.maintain_evidence(self.acks, may_go_on)
        return {key: done[key] for key in ("closed", "removed")}

    def closed(self):
        return sorted(path.name for path in self.root.glob("closed/*/*.json"))

    def restart(self):
        self.adapter._evidence_state = None

    def age(self, days):
        """Every closed day becomes ``days`` older."""
        for folder in list((self.root / "closed").iterdir()):
            moment = datetime.fromisoformat(folder.name + "T12:00+00:00").timestamp()
            self.move(folder, day(moment - days * DAY))

    def move(self, folder, name):
        folder.rename(folder.with_name(name))
        sizes = self.adapter._retention()["closed"]
        sizes[name] = sizes.pop(folder.name)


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
    assert not store.adapter.evidence_due(store.acks)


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
    before = sorted([*os.listdir(store.root), "retention.json"])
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
    assert store.run()["closed"] == 0 and len(list(store.root.glob("site2-*"))) == 2


@pytest.mark.parametrize("tool,other", [("openocd", "native"), ("native", "openocd")])
def test_each_program_closes_its_own_records_only(tmp_path, tool, other):
    store = Store(tmp_path, tool)
    own, failed, foreign, old, wrong = (
        store.job(f"job-{n}", "FAIL" if n == 2 else "PASS") for n in range(1, 6))
    record = json.loads(own.read_text())
    assert record["schema"] == f"plasma.ppu.{tool}-evidence.v2" and record[f"{tool}_rc"] == 0
    change(foreign, schema=f"plasma.ppu.{other}-evidence.v2")
    change(old, schema=f"plasma.ppu.{tool}-evidence.v1")
    change(wrong, **{f"{tool}_rc": 1})
    store.ack(*(f"job-{n}" for n in range(1, 6)))
    assert store.run()["closed"] == 1 and store.closed() == [own.name]
    assert all(path.exists() and path.with_suffix(".stdout").exists()
               for path in (failed, foreign, old, wrong))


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
            store.move(today, day(time.time() - age * DAY))


def test_size_limit_removes_the_oldest_day_first(tmp_path, monkeypatch):
    store = Store(tmp_path)
    fill(store, (5, 3, 0))
    one = sum(store.adapter._retention()["closed"].values()) // 3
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


def test_a_pass_is_bounded_and_stops_when_it_may_not_go_on(tmp_path, monkeypatch):
    monkeypatch.setattr(abi5, "EVIDENCE_STEPS", 6)
    store = Store(tmp_path)
    jobs = [f"job-{number}" for number in range(9)]
    for name in jobs:
        store.job(name)
    store.ack(*jobs)
    asked = iter([True, True, False])
    assert store.run(lambda: next(asked, False)) == {"closed": 2, "removed": 0}
    assert [store.run()["closed"], store.run()["closed"]] == [6, 1]
    store.age(40)
    assert store.run(lambda: False)["removed"] == 0
    assert store.run()["removed"] == 6


def test_a_torn_last_line_of_an_older_day_is_not_read_for_ever(tmp_path):
    store = Store(tmp_path)
    store.job("job-1")
    (store.acks / f"{day(time.time() - DAY)}.log").write_text("PASS 2 job")
    store.ack("job-1")
    assert store.run()["closed"] == 1
    assert not store.adapter.evidence_due(store.acks)


@pytest.mark.parametrize("text", ["{", "[]", '{"read": 1, "closed": {}}',
                                  '{"read": {}, "closed": {"2020-01-01": -1}}'])
def test_a_damaged_retention_file_removes_nothing_young(tmp_path, text):
    store = Store(tmp_path)
    fill(store, (3, 0))
    (store.root / "retention.json").write_text(text)
    store.restart()
    assert store.run() == {"closed": 0, "removed": 0} and len(store.closed()) == 2
    store.age(40)
    assert store.run()["removed"] == 4


def test_an_unknown_file_in_a_closed_day_stays_and_blocks_nothing(tmp_path):
    store = Store(tmp_path)
    fill(store, (5, 3))
    store.age(40)
    [first, _second] = sorted((store.root / "closed").iterdir())
    (first / "note").write_text("by hand")
    assert store.run()["removed"] == 4
    assert os.listdir(store.root / "closed") == [first.name] and os.listdir(first) == ["note"]


def foreign(store, name="site2-foreign-r1.json"):
    """A folder that is not the store's, with a file that has a name of the store."""
    folder = store.root.parent / "elsewhere"
    folder.mkdir()
    (folder / name).write_text("not of the store")
    return folder


@pytest.mark.parametrize("key", ["../../elsewhere", "{outside}", "..", ".", "", "2020-01-01/../../../elsewhere",
                                 "2020-01-01\n", "2020-1-1", "\u0662020-01-01"])
def test_a_retention_file_that_names_no_day_removes_nothing(tmp_path, key):
    store = Store(tmp_path)
    fill(store, (3, 0))
    kept = [store.job("bad", "FAIL"), store.job("lost", "UNKNOWN"), store.job("silent")]
    outside = foreign(store)
    (store.root / "closed" / "site2-stray-r1.json").write_text("by hand")
    path = store.root / "retention.json"
    state = json.loads(path.read_text())
    state["closed"][key.replace("{outside}", str(outside))] = 10 ** 15  # over every limit
    path.write_text(json.dumps(state))
    store.restart()
    assert store.run() == {"closed": 0, "removed": 0}
    assert len(store.closed()) == 2 and all(record.exists() for record in kept)
    assert os.listdir(outside) == ["site2-foreign-r1.json"]
    assert (store.root / "closed" / "site2-stray-r1.json").exists()


@pytest.mark.parametrize("cache", ["kept", "lost"])
@pytest.mark.parametrize("link", ["day", "closed"])
def test_a_link_in_the_closed_store_is_never_followed(tmp_path, monkeypatch, link, cache):
    store = Store(tmp_path)
    fill(store, (3, 0))
    outside, closed = foreign(store), store.root / "closed"
    old, today = sorted(folder.name for folder in closed.iterdir())
    if link == "day":  # both days: one to remove, one to close into
        for name in (old, today):
            (closed / name).rename(store.root / f"was-{name}")
            (closed / name).symlink_to(outside)
    else:
        for name in (old, today):
            (outside / name).mkdir()
            (outside / name / "site2-foreign-r1.json").write_text("not of the store")
        closed.rename(store.root / "was-closed")
        closed.symlink_to(outside)
    before = sorted(str(path) for path in outside.rglob("*"))
    if cache == "lost":
        (store.root / "retention.json").unlink()
    store.restart()
    waiting = store.job("next")
    store.ack("next")
    disk = os.statvfs(store.root)
    monkeypatch.setattr(abi5.os, "statvfs", lambda _path: SimpleNamespace(
        f_bavail=0, f_frsize=disk.f_frsize))  # every closed day may leave
    assert store.run() == {"closed": 0, "removed": 0}
    assert sorted(str(path) for path in outside.rglob("*")) == before
    assert waiting.exists() and waiting.with_suffix(".stdout").exists()
    assert not store.adapter.evidence_due(store.acks)  # and it does not ask for ever


def test_a_file_in_the_place_of_a_closed_day_stops_nothing(tmp_path):
    store = Store(tmp_path)
    fill(store, (5, 3))
    store.age(40)
    first = min((store.root / "closed").iterdir())
    first.rename(store.root / "moved")
    first.write_text("by hand")
    assert store.run()["removed"] == 2 and first.read_text() == "by hand"


@contextlib.contextmanager
def open_gate(held=lambda: True):
    yield held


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
        session = unit.open(child)
        unit.go(child)
        unit.client.close_session(session["session_id"])
    finally:
        unit.close()
    [path] = (tmp_path / "abi5/private").glob("*.json")
    record = json.loads(path.read_text())
    assert (record["job_id"], record["result"]) == (JOB, result)
    assert adapter.evidence_job == {}
    acks = tmp_path / "acks"
    acks.mkdir()
    (acks / f"{day(time.time())}.log").write_text(f"PASS 2 {JOB} {SHA} {time.time_ns()}\n")
    assert unit.core.maintain_evidence(acks, open_gate) is True
    assert path.exists() is (result != "PASS")


# --- only while every Site is idle ----------------------------------------------------------

class Ppu:
    """The real Runtime, its real control socket and a real Worker core."""
    def __init__(self, tmp_path, batch):
        self.batch, self.manager = batch, batch.manager
        (tmp_path / "abi5").mkdir()
        self.store = Store(tmp_path / "abi5")
        self.store.job("done")
        self.store.ack("done")
        self.unit = Rig(tmp_path / "unit", self.store.adapter)
        self.path = tmp_path / "rt.sock"
        self.gate = partial(worker.runtime_idle_gate, self.path)
        self.output = self.manager.output
        self.output.evidence_acks = tmp_path / "runtime-acks"
        self.output.evidence_acks.mkdir()
        self.old_ack = self.output.evidence_acks / f"{day(time.time() - 40 * DAY)}.log"
        self.old_ack.write_text("")
        self.old_log = old_log(self.manager.server_log._root, 40)
        self.output._controller_time = time.time()
        self.manager._log_task.cancel()  # the tests call each round themselves

    async def clean(self):
        self.manager._retention_not_before = 0
        await asyncio.to_thread(self.manager._maintain_logs)
        return await asyncio.to_thread(
            self.unit.core.maintain_evidence, self.store.acks, self.gate)

    async def granted(self):
        """Is the gate given to retention now? Not on the loop: it must answer."""
        def ask():
            with self.gate() as held:
                return held is not None and held()
        started_at = time.monotonic()
        answer = await asyncio.to_thread(ask)
        assert time.monotonic() - started_at < 4  # an answer, not a timeout
        await gate_free(self.manager)
        return answer

    def state(self):
        return (self.old_log.exists(), self.old_ack.exists(), self.store.closed() == [])


KEPT, CLEANED = (True, True, True), (False, False, False)


@contextlib.asynccontextmanager
async def ppu(tmp_path, sites=(1, 2)):
    async with started(tmp_path, sites) as batch:
        control = RuntimeControlServer(batch.manager, tmp_path / "rt.sock")
        await control.start()
        rig_ = Ppu(tmp_path, batch)
        try:
            yield rig_
        finally:
            rig_.unit.close()
            await control.close()


async def gate_free(manager):
    for _ in range(200):
        if not manager.runtime_quiesce_snapshot()["active"]:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the gate was not given back")


@pytest.mark.asyncio
async def test_one_busy_site_keeps_everything_and_its_job_goes_on(tmp_path, monkeypatch):
    async with ppu(tmp_path) as unit:
        running, go_on = asyncio.Event(), asyncio.Event()
        interface = unit.manager.interfaces[1]
        real = interface.safe_shutdown

        async def slow():
            running.set()
            await asyncio.wait_for(go_on.wait(), 20)
            await real()

        monkeypatch.setattr(interface, "safe_shutdown", slow)
        job = unit.manager.enqueue(unit.batch.job(1))
        try:
            await asyncio.wait_for(running.wait(), 10)
            assert await unit.clean() is False
            assert unit.state() == KEPT
        finally:
            go_on.set()
        assert (await job).state.value == "success"
        assert await unit.clean() is False  # the Batch still owns the PPU between its Jobs
        assert unit.state() == KEPT
        unit.batch.release()
        assert await unit.clean() is True
        assert unit.state() == CLEANED


@pytest.mark.asyncio
async def test_all_sites_idle_cleans_everything_and_gives_the_gate_back(tmp_path):
    async with ppu(tmp_path) as unit:
        unit.batch.release()
        assert await unit.clean() is True
        assert unit.state() == CLEANED
        await gate_free(unit.manager)
        await asyncio.to_thread(unit.batch.acquire)
        assert (await unit.manager.enqueue(unit.batch.job(2))).state.value == "success"


@pytest.mark.asyncio
async def test_a_batch_that_comes_during_a_worker_round_waits_and_is_not_refused(tmp_path, monkeypatch):
    async with ppu(tmp_path) as unit:
        unit.batch.release()
        store = unit.store
        for number in range(30):
            store.job(f"more-{number}")
        store.ack(*(f"more-{number}" for number in range(30)))
        began, seen, real = threading.Event(), [], store.adapter._close_record

        def slow(*args):
            began.set()
            time.sleep(0.02)
            seen.append(unit.manager.resource_reservation_snapshot()["state"])
            return real(*args)

        monkeypatch.setattr(store.adapter, "_close_record", slow)
        monkeypatch.setattr(unit.unit.core.maintain_evidence.__func__, "__defaults__", (30.0,))
        work = asyncio.create_task(unit.clean())
        assert await asyncio.to_thread(began.wait, 10)
        assert unit.manager.runtime_quiesce_snapshot()["active"] is False  # no maintenance to a reader
        await asyncio.to_thread(unit.batch.acquire)  # not refused, not sent again
        assert await work is True
        assert set(seen) == {"NONE"} and 0 < len(seen) < 31  # it gave way, and nothing ran beside
        count = len(store.closed())
        unit.manager._retention_not_before = 0
        assert await unit.granted() is False  # no new round while the Batch lives
        assert (await unit.manager.enqueue(unit.batch.job(1))).state.value == "success"
        assert len(store.closed()) == count


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [("openocd", "native"), ("native", "openocd")])
async def test_one_request_ends_the_round_for_every_program(tmp_path, monkeypatch, order):
    """The Runtime asks once. Nothing begins after that: no other day, no
    removal, no other program."""
    async with ppu(tmp_path) as unit:
        unit.batch.release()
        stores = {}
        for tool in order:
            (tmp_path / f"both-{tool}").mkdir()
            store = stores[tool] = Store(tmp_path / f"both-{tool}", tool)
            fill(store, (40,))
            store.job("a")
            store.job("b")
            store.ack("a", "b")
            (store.acks / f"{day(time.time() - DAY)}.log").write_text(
                f"PASS 2 a {SHA} {time.time_ns()}\n")  # a second file to go on with
        first, second = (stores[tool] for tool in order)
        unit.unit.core._adapters = (first.adapter, second.adapter)
        monkeypatch.setattr(unit.unit.core.maintain_evidence.__func__, "__defaults__", (30.0,))
        loop, steps, waiting = asyncio.get_running_loop(), [], []

        def step(name, real):
            def run(*args, **options):
                if str(args[0]).endswith("/retention.tmp"):
                    return real(*args, **options)  # the size list is written at the end
                steps.append((name if name != "unlink" else str(args[0]), unit.manager.resource_reservation_snapshot()["state"]))
                if len(steps) == 1:  # production comes during the first step of all
                    waiting.append(asyncio.run_coroutine_threadsafe(
                        asyncio.to_thread(unit.batch.acquire), loop))
                    until = time.monotonic() + 10
                    while unit.manager._retention_not_before < time.monotonic() < until:
                        time.sleep(0.005)
                    time.sleep(0.2)  # the one byte is on its way
                return real(*args, **options)
            return run

        for tool in order:
            adapter = stores[tool].adapter
            monkeypatch.setattr(adapter, "_close_job", step(tool, adapter._close_job))
        monkeypatch.setattr(abi5.os, "unlink", step("unlink", os.unlink))
        unit.manager._retention_not_before = 0
        core_ = unit.unit.core
        assert await asyncio.to_thread(core_.maintain_evidence, first.acks, unit.gate) is True
        assert steps == [(order[0], "NONE")]
        await asyncio.wrap_future(waiting[0])  # the Batch got the PPU, and was not refused
        assert not any(lock.locked() for lock in core_._site_locks.values())
        assert (await unit.manager.enqueue(unit.batch.job(1))).state.value == "success"
        assert steps == [(order[0], "NONE")]


@pytest.mark.asyncio
async def test_a_batch_that_comes_during_a_runtime_round_waits(tmp_path, monkeypatch):
    async with ppu(tmp_path) as unit:
        unit.batch.release()
        for age in range(50, 57):
            old_log(unit.manager.server_log._root, age)
        real, began = unit.manager.server_log.remove, threading.Event()

        def remove(path):
            began.set()
            time.sleep(0.05)
            assert unit.manager.resource_reservation_snapshot()["state"] == "NONE"
            real(path)

        monkeypatch.setattr(unit.manager.server_log, "remove", remove)
        unit.manager._retention_not_before = 0
        work = asyncio.create_task(asyncio.to_thread(unit.manager._maintain_logs))
        assert await asyncio.to_thread(began.wait, 10)
        await asyncio.to_thread(unit.batch.acquire)
        assert await work is True
        assert unit.old_ack.exists()  # it gave way before the end of its list


@pytest.mark.asyncio
async def test_a_holder_that_does_not_answer_still_keeps_the_batch_out(tmp_path, monkeypatch):
    """Safety before speed: never a Job beside a step that goes on."""
    monkeypatch.setattr(site_manager, "RETENTION_WAIT_S", 0.05)
    async with ppu(tmp_path) as unit:
        unit.batch.release()
        unit.manager._retention_not_before = 0
        token = unit.manager.hold_for_retention(lambda: None)["token"]
        with pytest.raises(PlasmaError) as refused:
            await asyncio.to_thread(unit.batch.acquire)
        assert refused.value.code is ErrorCode.PPU_BUSY
        unit.manager.release_runtime_quiesce(token)
        await asyncio.to_thread(unit.batch.acquire)


@pytest.mark.asyncio
async def test_production_first_no_round_for_a_while_after_a_request(tmp_path):
    async with ppu(tmp_path) as unit:
        unit.batch.release()
        unit.manager._retention_not_before = 0
        unit.manager.end_retention()
        assert await unit.granted() is False
        unit.manager._retention_not_before = time.monotonic() - 1
        assert await unit.granted() is True


@pytest.mark.asyncio
async def test_the_short_break_after_a_short_batch_is_used(tmp_path):
    """The pause protects a request, not the time after its Batch."""
    async with ppu(tmp_path) as unit:
        assert await unit.granted() is False
        unit.batch.release()
        assert await unit.granted() is True


@pytest.mark.asyncio
@pytest.mark.parametrize("request_line", [b'{"operation":"quiesce","ttl_s":5}\n',
                                          b'{"operation":"hold_asset_activation"}\n'])
async def test_a_deployment_does_not_meet_retention_either(tmp_path, request_line):
    async with ppu(tmp_path) as unit:
        unit.batch.release()
        ended, holding = threading.Event(), threading.Event()

        def hold():
            unit.manager._retention_not_before = 0
            with unit.gate() as held:
                holding.set()
                while held():
                    time.sleep(0.001)
            ended.set()

        work = asyncio.create_task(asyncio.to_thread(hold))
        assert await asyncio.to_thread(holding.wait, 5)
        reader, writer = await asyncio.open_unix_connection(unit.path)
        writer.write(request_line)
        reply = json.loads(await asyncio.wait_for(reader.readline(), 5))
        assert reply["ok"] is True and ended.is_set()
        assert unit.manager.runtime_quiesce_snapshot()["active"] is True
        writer.close()
        await work


@pytest.mark.asyncio
async def test_a_purpose_that_is_not_known_is_refused(tmp_path):
    async with ppu(tmp_path) as unit:
        unit.batch.release()
        reader, writer = await asyncio.open_unix_connection(unit.path)
        writer.write(b'{"operation":"hold_asset_activation","purpose":"other"}\n')
        assert json.loads(await reader.readline())["ok"] is False
        writer.close()


@pytest.mark.asyncio
async def test_work_that_begins_after_the_look_wins(tmp_path, monkeypatch):
    async with ppu(tmp_path) as unit:
        unit.batch.release()
        real = unit.manager.server_log.expired

        def expired(**limits):
            found = real(**limits)
            unit.batch.acquire()
            return found

        monkeypatch.setattr(unit.manager.server_log, "expired", expired)
        assert await unit.clean() is False
        assert unit.state() == KEPT


@pytest.mark.asyncio
async def test_many_races_refuse_no_batch_and_never_clean_beside_one(tmp_path):
    async with ppu(tmp_path) as unit:
        unit.batch.release()
        beside, cleaned = [], 0
        real = unit.store.adapter.maintain_evidence

        def watched(acks, may_go_on):
            def go_on():
                beside.append(unit.manager.resource_reservation_snapshot()["state"])
                return may_go_on()
            return real(acks, go_on)

        unit.store.adapter.maintain_evidence = watched
        for number in range(60):
            unit.store.ack(*(f"nobody-{number}-{line}" for line in range(20)))
            work = asyncio.create_task(unit.clean())
            await asyncio.sleep(0.0005 * (number % 12))
            await asyncio.to_thread(unit.batch.acquire)
            await asyncio.to_thread(unit.batch.release)
            cleaned += bool(await work)
        assert cleaned and set(beside) == {"NONE"}


def test_the_worker_goes_round_after_round_and_looks_again_soon_when_busy(monkeypatch):
    answers, waits = iter([True, True, False, None, OSError(5, "disk"), None]), []

    class Stop:
        def wait(self, delay):
            waits.append(delay)
            return len(waits) > 6

    def maintain(*_args):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer
    service.maintain_evidence(SimpleNamespace(maintain_evidence=maintain, adapter=object()), Stop())
    next_, retry, idle = service.EVIDENCE_NEXT_S, service.EVIDENCE_RETRY_S, service.EVIDENCE_INTERVAL_S
    assert waits == [idle, next_, next_, retry, idle, idle, idle]


@pytest.mark.asyncio
async def test_the_runtime_goes_round_after_round(tmp_path, monkeypatch):
    async with started(tmp_path) as batch:
        batch.release()
        for age in range(40, 60):
            old_log(batch.manager.server_log._root, age)
        batch.manager.output._controller_time = time.time()
        batch.manager._log_task.cancel()
        batch.manager._retention_not_before = 0
        monkeypatch.setattr(batch.manager.config.server, "receipt_maintenance_interval_s", 60)
        task = asyncio.create_task(batch.manager._keep_logs())
        for _ in range(200):
            if len(list(batch.manager.server_log._root.iterdir())) == 1:
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("one minute for each round")
        task.cancel()


# --- a wrong clock ---------------------------------------------------------------------------

def test_a_ppu_clock_that_runs_ahead_removes_no_evidence(tmp_path, monkeypatch):
    store = Store(tmp_path)
    fill(store, (3, 0))
    real = time.time()
    monkeypatch.setattr(abi5.time, "time", lambda: real + 400 * DAY)
    assert store.run()["removed"] == 0 and not store.adapter.evidence_due(store.acks)
    store.restart()  # what the Controller said last is kept across a restart
    assert store.run()["removed"] == 0


def test_without_a_job_of_the_controller_no_age_is_judged(tmp_path):
    store = Store(tmp_path)
    fill(store, (3,))
    store.age(40)
    store.adapter._retention()["clock"].clear()
    assert store.run()["removed"] == 0
    store.ack("nobody")
    assert store.run()["removed"] == 2


def test_a_ppu_clock_that_is_behind_makes_no_record_look_old(tmp_path, monkeypatch):
    store = Store(tmp_path)
    name, real = new_job_id(), time.time_ns()
    with monkeypatch.context() as patch:
        patch.setattr(abi5.time, "time_ns", lambda: real - 500 * DAY * 10**9)
        store.job(name)
    store.ack(name)
    assert store.run() == {"closed": 1, "removed": 0}
    assert os.listdir(store.root / "closed") == [day(time.time())]


@pytest.mark.asyncio
async def test_the_runtime_judges_age_by_the_last_acknowledged_job(tmp_path, monkeypatch):
    async with started(tmp_path) as batch:
        output, log = batch.manager.output, batch.manager.server_log
        assert output.retention_now() is None and output.expired_evidence_acks(None) == []
        request = batch.job()
        await batch.run(request)
        named = output.retention_now()
        assert abs(named - time.time()) < 60
        young = old_log(log._root, 5)
        real = time.time()
        monkeypatch.setattr(job_logging.time, "time", lambda: real + 400 * DAY)
        assert output.retention_now() == named
        assert log.expired(max_days=30, max_bytes=10**9, now=output.retention_now()) == []
        monkeypatch.setattr(job_logging.time, "time", lambda: real - 400 * DAY)
        assert output.retention_now() == real - 400 * DAY
        assert log.expired(max_days=30, max_bytes=10, now=None) == [young]  # size needs no clock


# --- free space --------------------------------------------------------------------------------

def free(monkeypatch, amount):
    monkeypatch.setattr(job_logging.shutil, "disk_usage", lambda _path: SimpleNamespace(free=amount))


@pytest.mark.asyncio
async def test_a_full_disk_refuses_new_jobs_and_removes_no_diagnostics(tmp_path, monkeypatch):
    async with ppu(tmp_path) as unit:
        failed = unit.batch.job(1)
        await unit.batch.run(failed, ack="FAIL")
        kept = sorted(path.name for path in unit.batch.root.iterdir() if path.name.startswith(".diag-"))
        assert kept
        free(monkeypatch, job_logging.STORAGE_FLOOR_BYTES - 1)
        refused_job = unit.batch.job(2)
        with pytest.raises(PlasmaError) as refused:
            await unit.manager.enqueue(refused_job)
        assert refused.value.code is ErrorCode.PPU_BUSY
        assert refused.value.context["receipt_backpressure"] is True  # the Manager knows this one
        assert not (unit.batch.root / refused_job.job_id).exists()
        assert kept == sorted(path.name for path in unit.batch.root.iterdir()
                              if path.name.startswith(".diag-"))
        free(monkeypatch, 100 * 1024 ** 3)
        assert (await unit.manager.enqueue(unit.batch.job(2))).state.value == "success"


@pytest.mark.asyncio
async def test_a_ppu_without_a_site_worker_has_no_floor(tmp_path, monkeypatch):
    async with started(tmp_path) as batch:
        free(monkeypatch, 0)
        assert await batch.run(batch.job()) == "success"


@pytest.mark.asyncio
async def test_low_space_is_told_once_for_each_change(tmp_path, monkeypatch):
    async with ppu(tmp_path) as unit:
        for amount in (10, 4, 3, 0, 0, 4, 9, 9):
            free(monkeypatch, amount * 1024 ** 3)
            unit.manager._watch_storage()
        unit.manager.server_log.flush()
        text = unit.manager.server_log.path.read_text()
        assert [text.count(name) for name in ("ppu_storage_low", "ppu_storage_full",
                                              "ppu_storage_recovered")] == [2, 1, 1]


@pytest.mark.asyncio
async def test_every_storage_state_is_published_and_changes_the_revision(tmp_path, monkeypatch):
    def broken(_path):
        raise OSError(5, "Input/output error")

    async with ppu(tmp_path) as unit:
        manager, revisions = unit.manager, []
        for amount, state in ((10, "OK"), (5, "OK"), (4, "LOW"), (1, "LOW"), (0, "FULL"), (None, "UNKNOWN"),
                              (10, "OK")):
            if amount is None:
                monkeypatch.setattr(job_logging.shutil, "disk_usage", broken)
            else:
                free(monkeypatch, amount * 1024 ** 3)
            manager._watch_storage()
            snapshot = manager.ppu_snapshot()
            assert snapshot["storage_state"] == state
            revisions.append(snapshot["revision"])
        same = [first == second for first, second in zip(revisions, revisions[1:])]
        assert same == [True, False, True, False, False, False]
        assert len(set(revisions)) == 5                 # OK again is not the first OK
        assert "free" not in json.dumps(snapshot) and str(tmp_path) not in json.dumps(snapshot)
        manager.server_log.flush()
        assert manager.server_log.path.read_text().count("ppu_storage_unknown") == 1


@pytest.mark.asyncio
async def test_an_overdue_look_is_unknown_and_the_next_one_is_not(tmp_path, monkeypatch):
    async with ppu(tmp_path) as unit:
        free(monkeypatch, 10 * 1024 ** 3)
        unit.manager._watch_storage()
        before = unit.manager.ppu_snapshot()
        assert before["storage_state"] == "OK"
        limit = 2 * unit.manager.config.server.receipt_maintenance_interval_s + site_manager.STORAGE_LOOK_S
        unit.manager._storage_seen -= limit
        overdue = unit.manager.ppu_snapshot()
        assert overdue["storage_state"] == "UNKNOWN" and overdue["revision"] != before["revision"]
        unit.manager._watch_storage()
        assert unit.manager.ppu_snapshot()["storage_state"] == "OK"


@pytest.mark.asyncio
async def test_a_revision_never_comes_back_with_an_earlier_state(tmp_path, monkeypatch):
    async with ppu(tmp_path) as unit:
        manager, seen = unit.manager, []
        limit = 2 * manager.config.server.receipt_maintenance_interval_s + site_manager.STORAGE_LOOK_S

        def look(amount):
            free(monkeypatch, amount * 1024 ** 3)
            manager._watch_storage()

        def told(state):
            snapshots = [manager.ppu_snapshot() for _ in range(3)]
            assert {item["storage_state"] for item in snapshots} == {state}
            [revision] = {item["revision"] for item in snapshots}   # no change: the same one
            assert revision not in seen
            seen.append(revision)

        for _ in range(3):
            look(10); told("OK")
            look(4); told("LOW")
            look(10); told("OK")
            manager._storage_seen -= limit; told("UNKNOWN")
            look(10); told("OK")
            look(0); told("FULL")
        look(10); look(0); told("FULL")                 # OK in between, seen by nobody
        manager.registry.changes += 1; told("FULL")


@pytest.mark.asyncio
async def test_readers_beside_a_changing_state_never_get_one_revision_for_two_states(tmp_path, monkeypatch):
    async with ppu(tmp_path) as unit:
        manager, answers, stop = unit.manager, [], threading.Event()

        def read():
            mine = []
            while not stop.is_set():
                item = manager.ppu_snapshot()
                mine.append((item["revision"], item["storage_state"]))
            answers.append(mine)

        readers = [threading.Thread(target=read) for _ in range(4)]
        for reader in readers:
            reader.start()

        def change():
            for turn in range(300):
                free(monkeypatch, (10, 4, 10, 0)[turn % 4] * 1024 ** 3)
                manager._watch_storage()
                if turn % 50 == 0:
                    manager._storage_seen = 0.0 - 10**6
                    time.sleep(0.001)
        await asyncio.to_thread(change)
        stop.set()
        for reader in readers:
            reader.join(10)
        states: dict[str, set[str]] = {}
        for mine in answers:
            numbers = [int(revision.rsplit(":", 1)[1]) for revision, _state in mine]
            assert numbers == sorted(numbers)           # one reader never goes back
            for revision, state in mine:
                states.setdefault(revision, set()).add(state)
        assert len(states) > 5 and all(len(found) == 1 for found in states.values())


@pytest.mark.asyncio
async def test_the_storage_state_never_decides_an_admission(tmp_path, monkeypatch):
    async with ppu(tmp_path) as unit:
        free(monkeypatch, 0)
        unit.manager._watch_storage()
        free(monkeypatch, 10 * 1024 ** 3)       # space again, the display is older
        assert unit.manager.ppu_snapshot()["storage_state"] == "FULL"
        assert (await unit.manager.enqueue(unit.batch.job(1))).state.value == "success"
        unit.manager._watch_storage()
        free(monkeypatch, 0)                    # full now, the display still says OK
        assert unit.manager.ppu_snapshot()["storage_state"] == "OK"
        with pytest.raises(PlasmaError) as refused:
            await unit.manager.enqueue(unit.batch.job(2))
        assert refused.value.code is ErrorCode.PPU_BUSY


@pytest.mark.asyncio
async def test_a_failing_log_pass_does_not_hide_a_full_disk(tmp_path, monkeypatch):
    async with ppu(tmp_path) as unit:
        manager = unit.manager
        free(monkeypatch, 0)
        manager._log_task.cancel()

        def expired(**_limits):
            raise ValueError("unexpected")

        monkeypatch.setattr(manager.server_log, "expired", expired)
        monkeypatch.setattr(manager.config.server, "receipt_maintenance_interval_s", 0.01)
        task = asyncio.create_task(manager._keep_logs())
        try:
            for _ in range(200):
                if manager.ppu_snapshot()["storage_state"] == "FULL":
                    break
                await asyncio.sleep(0.01)
            else:
                raise AssertionError("the full disk is not told")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_ppu_without_a_site_worker_reports_no_storage_state(tmp_path):
    async with started(tmp_path) as batch:
        batch.manager._watch_storage()
        snapshot = batch.manager.ppu_snapshot()
        assert "storage_state" not in snapshot
        assert snapshot["revision"] == f"{batch.manager._runtime_epoch}:{batch.manager.registry.changes}"


def test_the_worker_tells_what_no_limit_may_remove(tmp_path, monkeypatch, capsys):
    store = Store(tmp_path)
    store.job("bad", "FAIL")
    store.job("done")
    store.ack("done")
    store.run()
    disk = SimpleNamespace(f_bavail=1, f_frsize=4096)
    monkeypatch.setattr(abi5.os, "statvfs", lambda _path: disk)
    turns = iter([False, False, False, True])

    def turn(_delay):
        end = next(turns)
        if len(list(turns_left)) == 1:
            disk.f_bavail = 10**9
        turns_left.pop()
        return end
    turns_left = [1, 2, 3, 4]
    service.maintain_evidence(SimpleNamespace(maintain_evidence=lambda *_: None, adapter=store.adapter),
                              SimpleNamespace(wait=turn))
    lines = capsys.readouterr().err.splitlines()
    assert lines[0].startswith("SITE_WORKER_EVIDENCE_STORAGE_LOW:free=4096,kept_files=2,kept_bytes=")
    assert len(lines) == 1


@pytest.mark.asyncio
async def test_a_runtime_that_goes_away_stops_the_pass(tmp_path):
    async with ppu(tmp_path) as unit:
        unit.batch.release()
        unit.manager._retention_not_before = 0

        def use():
            with unit.gate() as held:
                assert held() is True
                loop.call_soon_threadsafe(gone.set)
                until = time.monotonic() + 5
                while held() and time.monotonic() < until:
                    time.sleep(0.01)
                return held()

        loop, gone, writers = asyncio.get_running_loop(), asyncio.Event(), []
        real = asyncio.StreamWriter.drain

        async def drain(self):
            writers.append(self)
            await real(self)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(asyncio.StreamWriter, "drain", drain)
            work = asyncio.create_task(asyncio.to_thread(use))
            await asyncio.wait_for(gone.wait(), 5)
            for writer in writers:
                writer.transport.abort()
            assert await work is False
    with worker.runtime_idle_gate(tmp_path / "no.sock") as held:
        assert held is None  # no Runtime, no proof of idle


def core(tmp_path):
    (tmp_path / "abi5").mkdir()
    store = Store(tmp_path / "abi5")
    store.job("done")
    store.ack("done")
    return store, Rig(tmp_path / "unit", store.adapter)


def test_a_busy_site_of_the_worker_keeps_everything(tmp_path):
    store, unit = core(tmp_path)
    try:
        for lock in unit.core._site_locks.values():
            with lock:
                assert unit.core.maintain_evidence(store.acks, open_gate) is False
        child = unit.package("")
        session = unit.open(child)
        assert unit.core.maintain_evidence(store.acks, open_gate) is False
        assert store.closed() == []
        unit.client.close_session(session["session_id"])
        unit.reap(child)
        assert unit.core.maintain_evidence(store.acks, open_gate) is True
        assert len(store.closed()) == 1
        assert not any(lock.locked() for lock in unit.core._site_locks.values())
    finally:
        unit.close()


def test_the_gate_is_asked_for_only_with_work_and_only_for_a_short_time(tmp_path):
    store, unit = core(tmp_path)
    asked = []

    @contextlib.contextmanager
    def gate():
        asked.append(1)
        yield lambda: True
    try:
        assert unit.core.maintain_evidence(store.acks, gate, window_s=0) is None  # did not get on
        assert store.closed() == []  # the time was over at once
        assert unit.core.maintain_evidence(store.acks, gate) is True and len(store.closed()) == 1
        assert unit.core.maintain_evidence(store.acks, gate) is None and len(asked) == 2
    finally:
        unit.close()


def test_low_disk_without_an_idle_window_removes_nothing(tmp_path, monkeypatch):
    """The floor gives no right to clean beside a Job; without a window all stays."""
    store, unit = core(tmp_path)
    try:
        assert unit.core.maintain_evidence(store.acks, open_gate) is True
        failed = store.job("bad", "FAIL")
        unacked = store.job("silent")
        monkeypatch.setattr(abi5.os, "statvfs", lambda _path: SimpleNamespace(f_bavail=0, f_frsize=4096))
        assert store.adapter.evidence_due(store.acks)

        @contextlib.contextmanager
        def refused():
            yield None
        for _ in range(3):
            assert unit.core.maintain_evidence(store.acks, refused) is False
        with unit.core._site_locks[1]:
            assert unit.core.maintain_evidence(store.acks, open_gate) is False
        assert len(store.closed()) == 1
        assert unit.core.maintain_evidence(store.acks, open_gate) is True
        assert store.closed() == [] and failed.exists() and unacked.exists()
        assert not store.adapter.evidence_due(store.acks)  # nothing more may go: no gate for nothing
    finally:
        unit.close()


def test_low_disk_is_told_for_every_program_also_without_openocd(tmp_path, monkeypatch, capsys):
    stores = []
    for tool in ("openocd", "native"):
        (tmp_path / tool).mkdir()
        stores.append(Store(tmp_path / tool, tool))
    monkeypatch.setattr(abi5.os, "statvfs", lambda _path: SimpleNamespace(f_bavail=1, f_frsize=4096))
    core_ = SimpleNamespace(maintain_evidence=lambda *_: None, adapter=stores[0].adapter,
                            _adapters=(stores[0].adapter, object(), stores[1].adapter))
    for kept, writer in ((2, stores[1]), (4, stores[0])):  # native only, then both
        writer.job("bad", "FAIL")
        turns = iter([False, False, True])
        service.maintain_evidence(core_, SimpleNamespace(wait=lambda _delay: next(turns)))
        [line] = capsys.readouterr().err.splitlines()
        assert line.startswith(
            f"SITE_WORKER_EVIDENCE_STORAGE_LOW:free=4096,kept_files={kept},kept_bytes=")
