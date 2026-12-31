"""ISO-01 R2: one unreadable Receipt isolates the PPU instead of stopping it.

Read errors are injected at the ``os`` level (EBADMSG, as ext4 reports a bad
checksum) for one path; they model no real SD card. Host-only.
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.models import new_job_id
from plasma_server.mock_resources import install_mock_resources
from plasma_server.site_manager import SiteManager

from .test_runtime_activation import _m3_b3_refused, _m3_job, _m3_manager

UNREADABLE = ("RECOVERY_REQUIRED", "RECEIPT_STORAGE_UNREADABLE")
KINDS = ["content", "inode"]


@contextlib.contextmanager
def unreadable(path, kind="content"):
    """``content``: nothing inside can be read; ``inode``: nor the entry itself."""
    target, real = str(path), {name: getattr(os, name) for name in ("stat", "lstat", "scandir", "listdir")}

    def guarded(name):
        own = kind == "inode" or name in ("scandir", "listdir")

        def call(item=".", *args, **kwargs):
            text = item if isinstance(item, int) else os.fspath(item)
            if isinstance(text, str) and (text.startswith(target + "/") or own and text == target):
                raise OSError(errno.EBADMSG, "Bad message", text)
            return real[name](item, *args, **kwargs)
        return call

    try:
        for name in real:
            setattr(os, name, guarded(name))
        yield
    finally:
        for name, function in real.items():
            setattr(os, name, function)


def receipt(manager, job_id, *, acked_days_ago=None):
    directory = manager.output.root / job_id
    directory.mkdir(parents=True)
    finished = datetime.now(timezone.utc) - timedelta(days=acked_days_ago or 0)
    ppu = manager.config.ppu.id
    body = json.dumps({"job_id": job_id, "site_id": 1, "operation": "programming", "state": "success",
                       "finished_at": finished.isoformat(), "job_binding": {"ppu_id": ppu}})
    for name in ("job_state.json", "result.json"):
        (directory / name).write_text(body)
    if acked_days_ago is not None:
        (directory / "manager-evidence-ack.json").write_text(json.dumps({
            "ppu_id": ppu, "site_id": 1, "job_id": job_id, "verified_outcome": "PASS",
            "safe_off_verified": True, "debug_evidence_sha256": "a" * 64}))
    return directory


def content(directory):
    return {path.name: path.read_bytes() for path in directory.iterdir()}


def state(manager):
    snapshot = manager.resource_reservation_snapshot()
    return snapshot["state"], snapshot.get("reason")


def acquire(manager, expected, owner="batch-1"):
    return manager.resource_reservation("acquire", owner_id=owner, expected=expected)["token"]


def refused(manager, request, match, code=ErrorCode.PPU_BUSY):
    queued = [worker.queue.qsize() for worker in manager.workers.values()]
    with pytest.raises(PlasmaError, match=match) as error:
        manager.enqueue(request)
    assert error.value.code is code
    assert request.job_id not in {job.request.job_id for job in manager.registry.all()}
    assert [worker.queue.qsize() for worker in manager.workers.values()] == queued


def isolated(manager, identity, expected, damaged, healthy):
    """RECOVERY: nothing new runs, diagnosis and healthy evidence still work."""
    status = manager.status()
    reservation = manager.ppu_snapshot()["resource_reservation"]
    assert (reservation["state"], reservation["reason"]) == UNREADABLE
    assert reservation["unreadable_receipts"] == [damaged]
    assert reservation["unreadable_receipt_count"] == 1
    assert healthy in {item["job_id"] for item in status["terminal_evidence"]}
    assert manager.output.terminal_receipt(healthy)["state"] == "success"
    assert manager.output.acknowledge_evidence(
        manager.config.ppu.id, 1, healthy, verified_outcome="PASS", safe_off_verified=True,
        debug_evidence_sha256="b" * 64) == "ACKNOWLEDGED"
    with pytest.raises(PlasmaError, match="RECOVERY_REQUIRED"):
        acquire(manager, expected)
    refused(manager, _m3_job(identity, 1), "RECOVERY_REQUIRED")
    with pytest.raises(PlasmaError, match="RECOVERY_REQUIRED"):
        with manager.package_action_scope("a" * 32):
            pytest.fail("Package Action admitted")
    assert _m3_b3_refused(manager)
    assert not manager.reservation_path.exists()  # the start-up scan finds it again


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("when", ["at_start", "while_running"])
@pytest.mark.parametrize("acked_days_ago", [None, 20], ids=["unacked", "acked_and_expired"])
def test_isolation_recovery_and_replay_protection(tmp_path, kind, when, acked_days_ago):
    async def scenario():
        manager, identity, expected = _m3_manager(tmp_path)
        damaged, healthy = new_job_id(), new_job_id()
        receipt(manager, healthy)
        if when == "while_running":
            await manager.start()
        directory = receipt(manager, damaged, acked_days_ago=acked_days_ago)
        before = content(directory)
        with unreadable(directory, kind):
            if when == "at_start":
                await manager.start()
            else:
                manager.output.maintain_receipts()  # the existing periodic scan
            try:
                isolated(manager, identity, expected, damaged, healthy)
                recovery_id = manager.resource_reservation_snapshot()["recovery_id"]
                manager.output.maintain_receipts()
                assert manager.resource_reservation_snapshot()["recovery_id"] == recovery_id
                with pytest.raises(PlasmaError, match="no matching"):
                    manager.recover_resource_reservation("0" * 32)
                assert manager.recover_resource_reservation(recovery_id)["state"] == "NONE"
                # The operator accepted this damage: Jobs run, the old ID never does.
                token = acquire(manager, expected)
                job = _m3_job(identity, 1, token=token)
                refused(manager, replace(job, job_id=damaged), "already exists", ErrorCode.DUPLICATE_JOB)
                assert (await manager.enqueue(job)).state.value == "success"
                manager.output.maintain_receipts()
                assert manager.resource_reservation("release", owner_id="batch-1",
                                                    token=token)["state"] == "RELEASED"
            finally:
                await manager.shutdown()
            # A restart does not remember the acceptance.
            again = SiteManager(manager.config)
            install_mock_resources(again)
            await again.start()
            assert state(again) == UNREADABLE
            await again.shutdown()
        assert content(directory) == before
        # Repaired storage: the next start finds nothing to isolate.
        repaired = SiteManager(manager.config)
        await repaired.start()
        assert repaired.resource_reservation_snapshot()["state"] == "NONE"
        await repaired.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", KINDS)
def test_damage_during_a_batch_ends_it_in_recovery(tmp_path, kind):
    """Found by the next admission itself, without waiting for the periodic scan."""
    async def scenario():
        manager, identity, expected = _m3_manager(tmp_path)
        await manager.start()
        token = acquire(manager, expected)
        first = await manager.enqueue(_m3_job(identity, 1, token=token))
        assert first.state.value == "success"
        admitted = _m3_job(identity, 2, token=token)
        running = manager.enqueue(admitted)
        await asyncio.wait({manager.registry.get(admitted.job_id).admission})
        with unreadable(manager.output.root / first.job_id, kind):
            late = _m3_job(identity, 1, token=token)
            with pytest.raises(PlasmaError, match="RECOVERY_REQUIRED") as error:
                await manager.enqueue(late)  # refused by its own look at the Receipts
            assert error.value.code is ErrorCode.PPU_BUSY
            assert late.job_id not in {job.request.job_id for job in manager.registry.all()}
            assert not manager.output.has_record(late.job_id)
            assert state(manager) == UNREADABLE
            waiting = manager.resource_reservation_snapshot()
            assert len(waiting["unproven_job_ids"]) == 1  # still running: not proven yet
            with pytest.raises(PlasmaError, match="execution is active"):
                manager.recover_resource_reservation(waiting["recovery_id"])
            assert (await running).state.value == "success"  # an admitted Job is not cut off
            for action in ("check", "release"):
                with pytest.raises(PlasmaError, match="RECOVERY_REQUIRED"):
                    manager.resource_reservation(action, owner_id="batch-1", token=token)
        await manager.shutdown()

    asyncio.run(scenario())


def test_new_damage_needs_a_new_recovery(tmp_path):
    async def scenario():
        manager, _identity, expected = _m3_manager(tmp_path)
        first, second = (receipt(manager, new_job_id()) for _ in range(2))
        with unreadable(first):
            await manager.start()
            stale = manager.resource_reservation_snapshot()["recovery_id"]
            with unreadable(second):
                manager.output.maintain_receipts()
                with pytest.raises(PlasmaError, match="no matching"):
                    manager.recover_resource_reservation(stale)
                snapshot = manager.resource_reservation_snapshot()
                assert snapshot["unreadable_receipts"] == sorted([first.name, second.name])
                manager.recover_resource_reservation(snapshot["recovery_id"])
                third = receipt(manager, new_job_id())
                acquire(manager, expected)
                with unreadable(third):
                    manager.output.maintain_receipts()
                    assert state(manager) == UNREADABLE  # an ACTIVE Reservation is isolated too
        await manager.shutdown()

    asyncio.run(scenario())


def test_an_earlier_recovery_keeps_its_reason(tmp_path):
    async def scenario():
        manager, _identity, expected = _m3_manager(tmp_path)
        await manager.start()
        token = acquire(manager, expected)
        manager._reservation["job_ids"].add("job-unproven")
        with pytest.raises(PlasmaError, match="SAFE_OFF not proven"):
            manager.resource_reservation("release", owner_id="batch-1", token=token)
        directory = receipt(manager, new_job_id())
        with unreadable(directory):
            manager.output.maintain_receipts()
            snapshot = manager.resource_reservation_snapshot()
        assert (snapshot["state"], snapshot["reason"]) == (
            "RECOVERY_REQUIRED", "RELEASE_SAFE_OFF_NOT_PROVEN")
        assert snapshot["owner_id"] == "batch-1"
        assert snapshot["unreadable_receipts"] == [directory.name]
        await manager.shutdown()

    asyncio.run(scenario())


def test_an_unreadable_interrupted_prune_is_isolated(tmp_path):
    async def scenario():
        manager, _identity, _expected = _m3_manager(tmp_path)
        leftover = manager.output.root / (".pruned-" + new_job_id())
        leftover.mkdir(parents=True)
        with unreadable(leftover):
            await manager.start()
            assert state(manager) == UNREADABLE
        await manager.shutdown()

    asyncio.run(scenario())


def test_an_unreadable_receipt_counts_and_is_never_removed(tmp_path):
    manager, _identity, _expected = _m3_manager(tmp_path)
    output, directory = manager.output, receipt(manager, new_job_id(), acked_days_ago=0)
    before, later = content(directory), datetime.now(timezone.utc) + timedelta(days=60)
    output.max_receipts = 1
    with unreadable(directory):
        assert output.maintain_receipts(now=later.timestamp())["receipt_count"] == 1
        with pytest.raises(PlasmaError) as full:
            output.maintain_receipts(admission=True, now=later.timestamp())
        assert full.value.context["receipt_backpressure"] is True
        assert output.has_record(directory.name)
    assert content(directory) == before


def test_an_unreadable_store_still_prevents_the_start(tmp_path):
    async def scenario():
        manager, _identity, _expected = _m3_manager(tmp_path)
        receipt(manager, new_job_id())
        with unreadable(manager.output.root):
            with pytest.raises((OSError, PlasmaError)):
                await manager.start()

    asyncio.run(scenario())


def test_an_unreadable_store_is_never_reported_as_one_receipt(tmp_path):
    async def scenario():
        manager, _identity, _expected = _m3_manager(tmp_path)
        receipt(manager, new_job_id())
        await manager.start()
        with unreadable(manager.output.root):
            with pytest.raises(OSError):
                manager.output.pending_evidence_ids()
        assert not manager.output.unreadable
        await manager.shutdown()

    asyncio.run(scenario())


def test_a_vanished_file_is_not_damage(tmp_path, monkeypatch):
    manager, _identity, _expected = _m3_manager(tmp_path)
    receipt(manager, new_job_id())

    def vanished(_directory):
        raise FileNotFoundError(errno.ENOENT, "gone")
    monkeypatch.setattr(type(manager.output), "_tree_bytes", staticmethod(vanished))
    with pytest.raises(FileNotFoundError):
        manager.output.maintain_receipts()
    assert not manager.output.unreadable


def test_a_job_state_left_as_it_is_at_the_start_is_told(tmp_path):
    """#2024 F5: such a Job stays `running` on the disk and can never become a
    PASS. The start said nothing about it."""
    async def scenario():
        manager, _identity, _expected = _m3_manager(tmp_path)
        jobs = {name: new_job_id() for name in ("damaged", "list", "field", "foreign", "whole")}
        running = {"job_id": jobs["whole"], "site_id": 1, "operation": "programming", "state": "running"}
        bodies = {"damaged": "{", "list": "[]", "whole": json.dumps(running),
                  "field": json.dumps({**running, "job_id": jobs["field"], "site_id": None}),
                  "foreign": json.dumps(running)}
        for name, body in bodies.items():
            directory = manager.output.root / jobs[name]
            directory.mkdir(parents=True)
            (directory / "job_state.json").write_text(body)
        told, event = {}, manager.server_log.event

        def record(level, name, **fields):
            if name == "ppu_job_state_unrecovered":
                told[fields["job_id"]] = (level, fields["reason"])
            return event(level, name, **fields)

        manager.server_log.event = record
        assert await manager.start() == [jobs["whole"]]
        await manager.shutdown()
        assert told == {jobs["damaged"]: ("WARNING", "JSONDecodeError"),
                        jobs["list"]: ("WARNING", "not an object"),
                        jobs["field"]: ("WARNING", "invalid identity"),
                        jobs["foreign"]: ("WARNING", "identity of another Job")}
        for name in ("damaged", "list", "field", "foreign"):   # never repaired by a guess
            directory = manager.output.root / jobs[name]
            assert content(directory) == {"job_state.json": bodies[name].encode()}
    asyncio.run(scenario())
