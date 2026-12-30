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
from plasma_server.runtime_control import RuntimeControlServer

from .test_ppu_site_adapter_evidence import GOOD, abi5, rig, worker
from .test_ppu_stage_c3_site_worker import JOB, Rig
from .test_receipt_end_of_life import started

DAY = 86400
SHA = "a" * 64


def day(moment):
    return datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%d")


# --- server.log ---------------------------------------------------------------------

def prune(log, **limits):
    paths = log.expired(**limits)
    log.remove(paths)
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
    for age in (0, 29, 32):
        (output.evidence_acks / f"{day(time.time() - age * DAY)}.log").write_text("")
    assert [path.stem for path in output.expired_evidence_acks()] == [day(time.time() - 32 * DAY)]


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

    def run(self, may_go_on=lambda: True):
        return self.adapter.maintain_evidence(self.acks, may_go_on)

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

    async def clean(self):
        await asyncio.to_thread(self.manager._maintain_logs)
        return await asyncio.to_thread(
            self.unit.core.maintain_evidence, self.store.acks, self.gate)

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
        unit.batch.acquire()
        assert (await unit.manager.enqueue(unit.batch.job(2))).state.value == "success"


@pytest.mark.asyncio
async def test_no_job_or_batch_begins_while_the_worker_cleans(tmp_path, monkeypatch):
    async with ppu(tmp_path) as unit:
        unit.batch.release()
        cleaning, go_on = threading.Event(), threading.Event()
        real = unit.store.adapter.maintain_evidence

        def slow(*args):
            cleaning.set()
            assert go_on.wait(20)
            return real(*args)

        monkeypatch.setattr(unit.store.adapter, "maintain_evidence", slow)
        monkeypatch.setattr(unit.unit.core.maintain_evidence.__func__, "__defaults__", (30.0,))
        work = asyncio.create_task(unit.clean())
        try:
            assert await asyncio.to_thread(cleaning.wait, 10)
            with pytest.raises(PlasmaError) as refused:
                unit.batch.acquire()
            assert refused.value.code is ErrorCode.PPU_BUSY
        finally:
            go_on.set()
        assert await work is True
        assert unit.state() == CLEANED
        await gate_free(unit.manager)
        unit.batch.acquire()
        assert (await unit.manager.enqueue(unit.batch.job(1))).state.value == "success"


@pytest.mark.asyncio
async def test_no_job_or_batch_begins_while_the_runtime_cleans(tmp_path, monkeypatch):
    async with ppu(tmp_path) as unit:
        unit.batch.release()
        real, seen = unit.manager.server_log.remove, []

        def remove(paths):
            with pytest.raises(PlasmaError) as refused:
                unit.batch.acquire()
            seen.append(refused.value.code)
            real(paths)

        monkeypatch.setattr(unit.manager.server_log, "remove", remove)
        await asyncio.to_thread(unit.manager._maintain_logs)
        assert seen == [ErrorCode.PPU_BUSY] and not unit.old_log.exists()
        unit.batch.acquire()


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
async def test_many_races_never_clean_beside_a_batch(tmp_path):
    """Both sides hurry for the same lock; whoever loses is refused."""
    async with ppu(tmp_path) as unit:
        unit.batch.release()
        beside, cleaned, batches = [], 0, 0
        real = unit.store.adapter.maintain_evidence

        def watched(*args):
            beside.append(unit.manager.resource_reservation_snapshot()["state"])
            return real(*args)

        unit.store.adapter.maintain_evidence = watched
        for number in range(40):
            unit.store.ack(f"nobody-{number}")
            work = asyncio.create_task(unit.clean())
            await asyncio.sleep(0.0005 * (number % 8))
            try:
                unit.batch.acquire()
                batches += 1
                unit.batch.release()
            except PlasmaError as exc:
                assert exc.code is ErrorCode.PPU_BUSY
            cleaned += await work
            await gate_free(unit.manager)
        assert cleaned and batches and set(beside) == {"NONE"}


@pytest.mark.asyncio
async def test_a_runtime_that_goes_away_stops_the_pass(tmp_path):
    async with ppu(tmp_path) as unit:
        unit.batch.release()

        def use():
            with unit.gate() as held:
                assert held() is True
                unit.manager.runtime_quiesce_snapshot()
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
        assert unit.core.maintain_evidence(store.acks, gate, window_s=0) is True
        assert store.closed() == []  # the time was over at once
        assert unit.core.maintain_evidence(store.acks, gate) is True and len(store.closed()) == 1
        assert unit.core.maintain_evidence(store.acks, gate) is False and len(asked) == 2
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
