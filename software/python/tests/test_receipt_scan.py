"""Persistence P3: the look at the Receipts. STATUS never waits for it, Jobs and
ACKs wait a limited time, one command looks once, and damage still refuses."""

import asyncio
from contextlib import suppress
from dataclasses import replace
import errno
import os
import shutil
import threading
import time

import pytest

from plasma_core import job_logging
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.job_logging import OutputManager
from plasma_core.models import PROTOCOL_VERSION, JobRequest, JobState, Operation, new_job_id
from plasma_core.protocol import Frame
from plasma_server import site_manager

from .test_event_loop_storage import Late
from .test_receipt_unreadable import receipt, unreadable
from .test_reservation_slow_storage import ppu
from .test_runtime_activation import _m3_job, _m3_manager
from .test_runtime_slow_storage import DELAY, after_listing, answered, observed, pytestmark, started

__all__ = ["pytestmark"]


def ack(manager, job_id):
    return manager.acknowledge_evidence(
        manager.config.ppu.id, 1, job_id, verified_outcome="PASS", safe_off_verified=True,
        debug_evidence_sha256="b" * 64)


def command(identity, token, sites):
    jobs = [_m3_job(identity, site, token=token) for site in sites]
    return jobs, Frame(metadata={"protocol_version": PROTOCOL_VERSION, "message_type": "request",
                                 "operation": "jobs"},
                       map_data={"jobs": [{"map_data": {}, "metadata": {
                           **job.metadata, "protocol_version": PROTOCOL_VERSION,
                           "message_type": "request", "operation": "programming",
                           "job_id": job.job_id, "site_id": job.site_id, "target": job.target,
                           "wait_for_completion": False}} for job in jobs]}, binary=jobs[0].image)


@pytest.mark.parametrize("step", ["admission", "periodic"])
def test_status_is_answered_during_a_slow_scan(tmp_path, monkeypatch, step):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            slow = Late(monkeypatch, OutputManager, "measure_receipts")
            async with observed(unit.manager, slow) as replies:
                if step == "admission":
                    job = _m3_job(unit.identity, 1, token=token)
                    assert (await unit.manager.enqueue(job)).state is JobState.SUCCESS
                else:
                    unit.manager._retention_task.cancel()
                    unit.manager.config.server.receipt_maintenance_interval_s = 0.01
                    unit.manager._retention_task = asyncio.create_task(
                        unit.manager._maintain_receipts())
            answered(replies)
            assert not any(slow.on_loop)
    asyncio.run(scenario())


def test_a_storage_that_does_not_answer_refuses_in_time_and_runs_nothing(tmp_path, monkeypatch):
    async def scenario():
        async with ppu(tmp_path) as unit:
            manager = unit.manager
            token = (await unit.reserve("acquire"))["token"]
            done = receipt(manager, new_job_id()).name
            manager.output.maintain_receipts()
            monkeypatch.setattr(site_manager, "RECEIPT_WAIT_S", DELAY / 4)
            slow = Late(monkeypatch, OutputManager, "measure_receipts")
            jobs, frame = command(unit.identity, token, [1])
            begun = time.monotonic()
            reply = (await unit.server._dispatch(frame, "test")).metadata["admissions"][0]
            assert time.monotonic() - begun < DELAY * 0.8 and not slow.done.is_set()
            assert (reply["accepted"], reply["not_enqueued"]) == (False, True)
            assert reply["error"]["error_code"] == ErrorCode.PPU_BUSY.value
            assert reply["error"]["context"]["receipt_storage_timeout"] is True
            async with manager._receipt_end:  # held by a periodic scan of that storage
                with pytest.raises(PlasmaError, match="did not answer in time"):
                    await ack(manager, done)  # the Manager keeps it pending and asks again
            assert manager.output.has_record(done)
            assert manager.execution_lease_snapshot()["busy"] is False
            await asyncio.to_thread(slow.ended.wait, 30)
            assert not manager.interfaces[1].calls
            assert not manager.output.has_record(jobs[0].job_id)
            assert await ack(manager, done) == "ACKNOWLEDGED"
            assert (await manager.enqueue(jobs[0])).state is JobState.SUCCESS  # it recovers by itself
    asyncio.run(scenario())


def test_one_command_looks_once_and_the_next_one_again(tmp_path, monkeypatch):
    async def scenario():
        manager, identity, expected = _m3_manager(tmp_path, sites=(1, 2, 3, 4))
        await manager.start()
        from plasma_server.server import PlasmaServer
        server = PlasmaServer(manager.config, manager)
        token = manager.resource_reservation("acquire", owner_id="batch-1", expected=expected)["token"]
        looks, real = [], OutputManager.measure_receipts
        monkeypatch.setattr(OutputManager, "measure_receipts",
                            lambda self: (looks.append(1), real(self))[1])
        for wanted in (1, 2):
            jobs, frame = command(identity, token, (1, 2, 3, 4))
            reply = await server._dispatch(frame, "test")
            assert [item["accepted"] for item in reply.metadata["admissions"]] == [True] * 4
            for job in jobs:
                assert (await manager.registry.get(job.job_id).future).state is JobState.SUCCESS
            assert len(looks) == wanted
        await manager.shutdown()
    asyncio.run(scenario())


def test_the_jobs_of_one_command_share_the_room_that_is_left(tmp_path):
    async def scenario():
        manager, identity, expected = _m3_manager(tmp_path, sites=(1, 2, 3, 4))
        await manager.start()
        from plasma_server.server import PlasmaServer
        manager.output.max_receipts = 2
        token = manager.resource_reservation("acquire", owner_id="batch-1", expected=expected)["token"]
        jobs, frame = command(identity, token, (1, 2, 3, 4))
        reply = await PlasmaServer(manager.config, manager)._dispatch(frame, "test")
        rows = reply.metadata["admissions"]
        assert [item["accepted"] for item in rows] == [True, True, False, False]
        assert all(item["error"]["context"]["receipt_backpressure"] is True for item in rows[2:])
        for job in jobs[:2]:
            await manager.registry.get(job.job_id).future
        await manager.shutdown()
    asyncio.run(scenario())


def test_room_made_by_an_ack_during_the_command_is_used(tmp_path, monkeypatch):
    """No Job is refused on an old look."""
    async def scenario():
        async with ppu(tmp_path) as unit:
            manager = unit.manager
            token = (await unit.reserve("acquire"))["token"]
            old = receipt(manager, new_job_id()).name
            manager.output.maintain_receipts()
            manager.output.max_receipts = 1
            scan = manager.scan_receipts()
            assert (await scan.task).full(admission=True, required_bytes=0)
            assert await ack(manager, old) == "ACKNOWLEDGED"
            job = _m3_job(unit.identity, 1, token=token)
            assert (await manager.enqueue(job, scan=scan)).state is JobState.SUCCESS
    asyncio.run(scenario())


def test_an_isolation_by_the_look_names_no_job_that_only_waited_for_it(tmp_path):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            damaged = receipt(unit.manager, new_job_id())
            unit.manager.output.maintain_receipts()
            with unreadable(damaged):
                with pytest.raises(PlasmaError, match="RECOVERY_REQUIRED"):
                    await unit.manager.enqueue(_m3_job(unit.identity, 1, token=token))
            assert unit.manager.resource_reservation_snapshot()["unproven_job_ids"] == []
            assert not unit.manager._receipts_unchecked
    asyncio.run(scenario())


def test_a_job_without_a_bundle_is_refused_by_its_own_look_too(tmp_path):
    """No later admission step asks for the Reservation again for such a Job."""
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            bound = _m3_job(unit.identity, 1, token=token)
            job = JobRequest(site_id=1, operation=Operation.ERASE, metadata={
                key: value for key, value in bound.metadata.items()
                if key.startswith(("execution_owner", "resource_"))})
            damaged = receipt(unit.manager, new_job_id())
            unit.manager.output.maintain_receipts()
            with unreadable(damaged):
                with pytest.raises(PlasmaError, match="RECOVERY_REQUIRED"):
                    await unit.manager.enqueue(job)
            assert not unit.manager.interfaces[1].calls
            assert not unit.manager.output.has_record(job.job_id)
    asyncio.run(scenario())


def test_an_existing_receipt_is_a_duplicate_whatever_the_memory_says(tmp_path):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            job = _m3_job(unit.identity, 1, token=token)
            before = sorted(p.name for p in receipt(unit.manager, job.job_id).iterdir())  # not listed yet
            with pytest.raises(PlasmaError) as error:
                await unit.manager.enqueue(job)
            assert error.value.code is ErrorCode.DUPLICATE_JOB
            assert not unit.manager.interfaces[1].calls
            assert sorted(os.listdir(unit.manager.output.root / job.job_id)) == before
            asked = replace(job, job_id=new_job_id())
            with suppress(OSError):
                unit.manager.output.terminal_receipt(asked.job_id)  # a question about it
            assert (await unit.manager.enqueue(asked)).state is JobState.SUCCESS
    asyncio.run(scenario())


def test_a_receipt_begun_while_the_store_is_listed_is_not_forgotten(tmp_path, monkeypatch):
    manager, _identity, _expected = _m3_manager(tmp_path)
    output, new = manager.output, new_job_id()
    output.maintain_receipts()
    listed, go = threading.Event(), threading.Event()
    real = OutputManager._list_receipts

    def slow(self):
        result = real(self)
        listed.set()
        assert go.wait(10)
        return result
    monkeypatch.setattr(OutputManager, "_list_receipts", slow)
    scan = threading.Thread(target=output.maintain_receipts)
    scan.start()
    assert listed.wait(10)
    output.write_state(new, {"job_id": new, "state": "queued"})
    go.set()
    scan.join()
    assert output.holds_receipt(new)
    assert new in output.pending_evidence_ids()


def test_a_job_that_measures_during_a_listing_still_counts_every_diagnostic(tmp_path, monkeypatch):
    manager, _identity, _expected = _m3_manager(tmp_path)
    output = manager.output
    kept = receipt(manager, new_job_id())
    kept.rename(kept.with_name(job_logging.DIAGNOSTICS_PREFIX + kept.name))
    output.maintain_receipts()
    assert output.measure_receipts().diagnostics == 1
    seen, real = [], os.scandir

    def listing(path):
        entries = real(path)
        if path == output.root and not seen:
            seen.append(0)
            seen.append(output.measure_receipts().diagnostics)
        return entries
    monkeypatch.setattr(job_logging.os, "scandir", listing)
    output.maintain_receipts()
    assert seen[1] == 1
    shutil.rmtree(kept.with_name(job_logging.DIAGNOSTICS_PREFIX + kept.name))
    assert output.maintain_receipts() and output.measure_receipts().diagnostics == 0


def test_a_look_counts_every_file_and_lists_each_folder_once(tmp_path, monkeypatch):
    manager, _identity, _expected = _m3_manager(tmp_path)
    output = manager.output
    folder = receipt(manager, new_job_id())
    (folder / "read" / "deep").mkdir(parents=True)
    (folder / "read" / "deep" / "data.bin").write_bytes(b"x" * 5000)
    (folder / "link").symlink_to(folder / "read")
    listed, real = [], os.scandir
    monkeypatch.setattr(job_logging.os, "scandir", lambda path: listed.append(str(path)) or real(path))
    assert output._tree_bytes(folder) == sum(
        os.lstat(path).st_size for path in (folder, *folder.rglob("*")) if not path.is_symlink())
    listed.clear()
    output._tree_bytes(folder)
    assert sorted(listed) == sorted(map(str, (folder, folder / "read", folder / "read" / "deep")))
    # No remembered size: growth, and one file that cannot be read, show at once.
    before = output.measure_receipts().used
    with open(folder / "result.json", "a") as file:
        file.write("x" * 4096)
    assert output.measure_receipts().used == before + 4096


def test_one_file_with_a_bad_inode_isolates_at_the_next_look(tmp_path, monkeypatch):
    manager, _identity, _expected = _m3_manager(tmp_path)
    output, folder = manager.output, receipt(manager, new_job_id())
    output.maintain_receipts()

    class Damaged:
        name, path = "result.json", str(folder / "result.json")

        def is_symlink(self):
            return False

        def stat(self, **_options):
            raise OSError(errno.EBADMSG, "Bad message", self.path)
    after_listing(monkeypatch, folder, lambda listed: listed.append(Damaged()))
    assert output.measure_receipts().names == {folder.name}  # still counted
    assert output.unreadable == {folder.name}
