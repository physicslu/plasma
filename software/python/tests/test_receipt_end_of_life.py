"""ISO-01 option D: the Reservation token is the replay authority; an
acknowledged Receipt leaves the PPU. Host-only."""
from __future__ import annotations

import asyncio
import errno
import json
import os
import shutil
import time
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from plasma_client.client import PlasmaClient
from plasma_core.enums import JobState
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.job_logging import CLEANUP_PER_SCAN, DIAGNOSTICS_PREFIX, OutputManager, atomic_write_json
from plasma_core.models import new_job_id
from plasma_server.mock_resources import install_mock_resources
from plasma_server.server import PlasmaServer
from plasma_server.site_manager import SiteManager

from .test_receipt_unreadable import unreadable
from .test_runtime_activation import _m3_job, _m3_manager

SHA = "a" * 64


class Batch:
    def __init__(self, tmp_path, sites=(1,)):
        self.manager, self.identity, self.expected = _m3_manager(tmp_path, sites=sites)
        self.root = self.manager.output.root

    def acquire(self):
        self.token = self.manager.resource_reservation(
            "acquire", owner_id="batch-1", expected=self.expected)["token"]
        return self.token

    def release(self):
        self.manager.resource_reservation("release", owner_id="batch-1", token=self.token)

    def job(self, site=1):
        return _m3_job(self.identity, site, token=self.token)

    async def run(self, request, *, ack="PASS"):
        result = await self.manager.enqueue(request)
        if ack:
            assert await self.ack(request, ack) == "ACKNOWLEDGED"
        return result.state

    def ack(self, request, outcome="PASS", **change):
        return self.manager.acknowledge_evidence(
            self.manager.config.ppu.id, request.site_id, request.job_id,
            **{"verified_outcome": outcome, "safe_off_verified": True,
               "debug_evidence_sha256": SHA, **change})

    def forget(self):
        """The bounded RAM registry no longer knows any earlier Job."""
        self.manager.registry._jobs.clear()

    def refused(self, request, code=ErrorCode.PPU_BUSY, match=""):
        for _ in range(2):  # a refusal must not open the door for the next try
            with pytest.raises(PlasmaError, match=match) as denied:
                self.manager.enqueue(request)
            assert denied.value.code is code

    async def restart(self):
        await self.manager.shutdown()
        self.manager = SiteManager(self.manager.config)
        install_mock_resources(self.manager)
        await self.manager.start()

    def recover(self):
        self.manager.recover_resource_reservation(
            self.manager.resource_reservation_snapshot()["recovery_id"])


@asynccontextmanager
async def started(tmp_path, sites=(1,)):
    batch = Batch(tmp_path, sites)
    await batch.manager.start()
    batch.acquire()
    try:
        yield batch
    finally:
        await batch.manager.shutdown()


# ------------------------------------------------------------ replay contract

def test_same_token_never_runs_an_acknowledged_job_again(tmp_path):
    async def scenario():
        async with started(tmp_path) as batch:
            old = batch.job()
            await batch.run(old)
            assert not (batch.root / old.job_id).exists()
            batch.refused(old, ErrorCode.DUPLICATE_JOB)
            batch.forget()
            batch.manager.output.maintain_receipts()
            batch.refused(old, ErrorCode.DUPLICATE_JOB)
            assert await batch.run(batch.job()) is JobState.SUCCESS
            batch.refused(old, ErrorCode.DUPLICATE_JOB)
            batch.release()
    asyncio.run(scenario())


def test_long_repeat_on_two_sites_leaves_nothing_and_refuses_every_old_job(tmp_path):
    async def scenario():
        async with started(tmp_path, (1, 2)) as batch:
            async def lane(site):
                done = [batch.job(site) for _ in range(140)]
                for request in done:
                    assert await batch.run(request) is JobState.SUCCESS
                return done
            jobs = [job for lane_ in await asyncio.gather(lane(1), lane(2)) for job in lane_]
            assert [p.name for p in batch.root.iterdir()] == ["ppu-resource-reservation.json"]
            for request in jobs:
                batch.refused(request, ErrorCode.DUPLICATE_JOB)
            batch.release()
            assert list(batch.root.iterdir()) == []
            batch.refused(jobs[0], match="expired")
    asyncio.run(scenario())


def test_release_and_next_batch_refuse_the_old_request(tmp_path):
    async def scenario():
        async with started(tmp_path) as batch:
            old = batch.job()
            await batch.run(old)
            batch.release()
            batch.forget()
            batch.refused(old, match="expired")
            batch.acquire()
            batch.refused(old, match="belongs to another execution")
    asyncio.run(scenario())


def test_manager_restart_before_and_after_the_ttl(tmp_path):
    """The Manager forgets its token; the PPU still holds the Reservation."""
    async def scenario():
        async with started(tmp_path) as batch:
            old = batch.job()
            await batch.run(old)
            batch.forget()
            batch.refused(old, ErrorCode.DUPLICATE_JOB)
            batch.manager._reservation["deadline"] = time.monotonic() - 1
            batch.refused(old, ErrorCode.DUPLICATE_JOB)
            batch.manager.settle_expired_reservation()
            assert batch.manager.resource_reservation_snapshot()["state"] == "NONE"
            batch.refused(old, match="expired")
            # A lost ACK reply: the Manager repeats it and is told to stop.
            assert await batch.ack(old) == "EXPIRED"
    asyncio.run(scenario())


@pytest.mark.parametrize("acknowledged", [True, False])
def test_ppu_restart_and_manual_recovery_refuse_the_old_request(tmp_path, acknowledged):
    async def scenario():
        async with started(tmp_path) as batch:
            old = batch.job()
            await batch.run(old, ack="PASS" if acknowledged else None)
            await batch.restart()
            code = ErrorCode.PPU_BUSY if acknowledged else ErrorCode.DUPLICATE_JOB
            batch.refused(old, code)
            assert (batch.manager.output.pending_evidence_ids()
                    == ([] if acknowledged else [old.job_id]))
            batch.recover()
            batch.refused(old, code)
            batch.acquire()
            batch.refused(old, code)
            assert await batch.ack(old) == ("EXPIRED" if acknowledged else "ACKNOWLEDGED")
            batch.refused(old, match="belongs to another execution")
    asyncio.run(scenario())


def test_restored_storage_image_revives_no_old_request(tmp_path):
    async def scenario():
        async with started(tmp_path) as batch:
            early = batch.job()
            await batch.run(early, ack=None)
            shutil.copytree(batch.root, tmp_path / "image")
            late = batch.job()
            await batch.run(late)
            await batch.ack(early)
            batch.release()
            await batch.manager.shutdown()
            shutil.rmtree(batch.root)
            shutil.copytree(tmp_path / "image", batch.root)
            await batch.restart()
            assert batch.manager.resource_reservation_snapshot()["state"] == "RECOVERY_REQUIRED"
            batch.refused(late, match="RECOVERY_REQUIRED")
            batch.recover()
            batch.acquire()
            batch.refused(late, match="belongs to another execution")
            batch.refused(early, ErrorCode.DUPLICATE_JOB)
            assert await batch.ack(early) == "ACKNOWLEDGED"  # its evidence is offered again
    asyncio.run(scenario())


def test_boundary_a_new_token_is_a_new_authorization(tmp_path):
    """Owner decision: the holder of a new Reservation answers for the Job IDs
    it sends. While evidence is unacknowledged the PPU refuses even then."""
    async def scenario():
        async with started(tmp_path) as batch:
            old = batch.job()
            await batch.run(old, ack=None)
            await batch.run(batch.job())
            batch.release()
            batch.acquire()
            batch.forget()
            renewed = replace(old, metadata={**old.metadata,
                                             "resource_reservation_token": batch.token})
            batch.refused(renewed, ErrorCode.DUPLICATE_JOB)
            await batch.ack(old)
            assert await batch.run(renewed) is JobState.SUCCESS
            batch.refused(renewed, ErrorCode.DUPLICATE_JOB)
    asyncio.run(scenario())


def test_a_client_without_the_token_cannot_run_or_replay(tmp_path):
    async def scenario():
        batch = Batch(tmp_path)
        server = PlasmaServer(batch.manager.config, batch.manager)
        await server.start()
        try:
            client = PlasmaClient(*server.address, response_timeout_s=2.0)
            batch.acquire()
            old = batch.job()
            assert (await client.submit(old))["result"]["state"] == "success"
            await batch.ack(old)
            batch.forget()
            for token, code in ((batch.token, ErrorCode.DUPLICATE_JOB), ("0" * 32, ErrorCode.PPU_BUSY),
                                (None, ErrorCode.PPU_BUSY)):
                metadata = {**old.metadata, "resource_reservation_token": token}
                other = old.job_id if token == batch.token else new_job_id()
                with pytest.raises(PlasmaError) as denied:
                    await client.submit(replace(old, job_id=other, metadata={
                        k: v for k, v in metadata.items() if v is not None}))
                assert denied.value.code is code
        finally:
            await server.close()
    asyncio.run(scenario())


# ------------------------------------------------------------- end of a Receipt

@pytest.mark.parametrize("change", [
    {"safe_off_verified": False}, {"safe_off_verified": 1}, {"debug_evidence_sha256": "A" * 64},
    {"debug_evidence_sha256": None}, {"verified_outcome": "UNKNOWN"}])
def test_an_incomplete_ack_keeps_the_receipt(tmp_path, change):
    async def scenario():
        async with started(tmp_path) as batch:
            request = batch.job()
            await batch.run(request, ack=None)
            with pytest.raises((ValueError, PlasmaError)):
                await batch.ack(request, **change)
            assert batch.manager.output.pending_evidence_ids() == [request.job_id]
            assert [e["job_id"] for e in batch.manager.status()["terminal_evidence"]] == [request.job_id]
            await batch.ack(request)
            assert batch.manager.status()["terminal_evidence"] == []
    asyncio.run(scenario())


@pytest.mark.parametrize("step", ["rename", "fsync", "delete"])
def test_an_interrupted_ack_keeps_or_finishes_the_receipt(tmp_path, monkeypatch, step):
    async def scenario():
        async with started(tmp_path) as batch:
            request = batch.job()
            await batch.run(request, ack=None)

            def fail(*_args, **_kwargs):
                raise OSError(errno.EIO, "injected")
            with monkeypatch.context() as patch:
                patch.setattr({"rename": "os.rename", "delete": "shutil.rmtree",
                               "fsync": "plasma_core.job_logging._fsync_directory"}[step], fail)
                if step == "delete":
                    assert await batch.ack(request) == "ACKNOWLEDGED"
                else:
                    with pytest.raises(OSError):
                        await batch.ack(request)
            if step == "rename":  # nothing happened: still offered
                assert batch.manager.output.pending_evidence_ids() == [request.job_id]
            await batch.restart()
            assert not list(batch.root.glob(".pruned-*"))
            assert await batch.ack(request) == ("ACKNOWLEDGED" if step == "rename" else "EXPIRED")
    asyncio.run(scenario())


async def failed_job(batch):
    request = batch.job()
    batch.manager.interfaces[1].failures["program"] = 1
    assert await batch.run(request, ack="FAIL") is JobState.FAILED
    return request, batch.root / (DIAGNOSTICS_PREFIX + request.job_id)


def test_fail_diagnostics_stay_30_days_and_are_no_receipt(tmp_path):
    async def scenario():
        async with started(tmp_path) as batch:
            request, kept = await failed_job(batch)
            assert {"events.jsonl", "job_state.json", "result.json"} == {p.name for p in kept.iterdir()}
            await batch.restart()
            output = batch.manager.output
            assert output.pending_evidence_ids() == [] and output._live == set()
            now = kept.stat().st_mtime
            output.maintain_receipts(now=now + 29 * 86400)
            assert kept.exists()
            output.maintain_receipts(now=now + 30 * 86400)
            assert not kept.exists()
            assert request.job_id
    asyncio.run(scenario())


@pytest.mark.parametrize("limit", ["max_receipts", "max_storage_bytes"])
def test_diagnostics_give_way_to_a_job_but_open_evidence_does_not(tmp_path, limit):
    async def scenario():
        async with started(tmp_path) as batch:
            _request, kept = await failed_job(batch)
            output = batch.manager.output
            if limit == "max_receipts":
                output.max_receipts = 1
                need = 0
            else:
                need = output.max_storage_bytes - output.maintain_receipts()["storage_bytes"] + 1
            output.maintain_receipts(admission=True, required_bytes=need)
            assert not kept.exists()
            open_job = batch.job()
            await batch.run(open_job, ack=None)
            with pytest.raises(PlasmaError) as full:
                output.maintain_receipts(admission=True, required_bytes=output.max_storage_bytes)
            assert full.value.context["receipt_backpressure"] is True
            assert (batch.root / open_job.job_id).is_dir()
    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["content", "inode"])
def test_unreadable_diagnostics_are_logged_once_and_block_nothing(tmp_path, kind):
    async def scenario():
        async with started(tmp_path) as batch:
            _request, kept = await failed_job(batch)
            with unreadable(kept, kind):
                await batch.restart()
                batch.recover()  # the restart ended an ACTIVE Reservation
                batch.acquire()
                for _ in range(3):
                    batch.manager.output.maintain_receipts()
                assert await batch.run(batch.job()) is JobState.SUCCESS
                batch.manager.output.maintain_receipts(now=time.time() + 31 * 86400)
                assert batch.manager.output.unreadable == set()
                batch.release()
                assert batch.manager.resource_reservation_snapshot()["state"] == "NONE"
            lines = [line for path in batch.manager.config.server.log_root.rglob("server.log")
                     for line in path.read_text().splitlines()
                     if "ppu_job_diagnostics_unreadable" in line]
            assert len(lines) == 1 and kept.name in lines[0] and "EBADMSG" in lines[0]
    asyncio.run(scenario())


def test_a_reused_id_that_fails_again_keeps_the_newer_diagnostics(tmp_path):
    output = OutputManager(tmp_path / "out")
    name = new_job_id()
    ack = {"verified_outcome": "FAIL", "safe_off_verified": True, "debug_evidence_sha256": SHA}
    for run in ("first", "second"):
        old_receipt(output, state="failed", outcome="FAIL", name=name)
        (output.root / name / "events.jsonl").write_text(run)
        assert output.acknowledge_evidence("ppu-a", 1, name, **ack) == "ACKNOWLEDGED"
    assert (output.root / (DIAGNOSTICS_PREFIX + name) / "events.jsonl").read_text() == "second"
    # Old diagnostics that cannot be removed do not hold back an ACK.
    old_receipt(output, state="failed", outcome="FAIL", name=name)
    with unreadable(output.root / (DIAGNOSTICS_PREFIX + name)):
        assert output.acknowledge_evidence("ppu-a", 1, name, **ack) == "ACKNOWLEDGED"
    assert not output.has_record(name)


# ------------------------------------------------------------------- upgrade

def old_receipt(output, *, state="success", outcome="PASS", name=None):
    """A Receipt as an earlier release left it after a Manager ACK."""
    name = name or new_job_id()
    job = {"job_id": name, "site_id": 1, "operation": "programming", "state": state}
    atomic_write_json(output.root / name / "job_state.json", {**job, "job_binding": {"ppu_id": "ppu-a"}})
    atomic_write_json(output.root / name / "result.json", job)
    ack = {"ppu_id": "ppu-a", "site_id": 1, "job_id": name, "verified_outcome": outcome,
           "safe_off_verified": True, "debug_evidence_sha256": SHA}
    atomic_write_json(output.root / name / "manager-evidence-ack.json", ack)
    return name, ack


def edit(path, **change):
    atomic_write_json(path, {**json.loads(path.read_text()), **change})


@pytest.mark.parametrize("kind, kept", [
    ("pass", False), ("fail", "diagnostics"), ("tombstone", False),
    ("other_ppu", True), ("other_site", True), ("other_job", True), ("no_safe_off", True),
    ("bad_digest", True), ("short_ack", True), ("ack_not_json", True), ("pass_of_a_failed_job", True),
    ("result_differs", True), ("result_missing", True), ("not_terminal", True), ("nested", True),
    ("tombstone_other_job", True), ("tombstone_corrupt", True), ("package_action_id", True)])
def test_upgrade_ends_only_a_receipt_whose_ack_matches_its_own_result(tmp_path, kind, kept):
    output = OutputManager(tmp_path / "out")
    fail = kind == "fail"
    name, ack = old_receipt(
        output, state="failed" if fail or kind == "pass_of_a_failed_job" else "success",
        outcome="FAIL" if fail else "PASS", name="b" * 32 if kind == "package_action_id" else None)
    directory = output.root / name
    marker, result = directory / "manager-evidence-ack.json", directory / "result.json"
    if kind.startswith("tombstone"):
        for child in directory.iterdir():
            child.unlink()
        atomic_write_json(directory / "retired-receipt.json", {
            "job_id": new_job_id() if kind == "tombstone_other_job" else name, "ack": ack})
        if kind == "tombstone_corrupt":
            (directory / "retired-receipt.json").write_bytes(b"\xff{")
    elif kind == "short_ack":
        atomic_write_json(marker, {"job_id": name})
    elif kind == "ack_not_json":
        marker.write_bytes(b"\xff")
    elif kind == "result_missing":
        result.unlink()
    elif kind == "nested":
        (directory / "sub").mkdir()
    elif kind == "not_terminal":
        edit(result, state="running")
        edit(directory / "job_state.json", state="running")
    else:
        change = {"other_ppu": (marker, {"ppu_id": "ppu-b"}), "other_site": (marker, {"site_id": 2}),
                  "other_job": (marker, {"job_id": new_job_id()}),
                  "no_safe_off": (marker, {"safe_off_verified": False}),
                  "bad_digest": (marker, {"debug_evidence_sha256": "x" * 64}),
                  "result_differs": (result, {"state": "failed"})}.get(kind)
        if change:
            edit(change[0], **change[1])
    before = sorted(p.name for p in directory.iterdir())
    for _ in range(2):
        output.maintain_receipts()
    assert directory.exists() is (kept is True)
    assert (output.root / (DIAGNOSTICS_PREFIX + name)).exists() is (kept == "diagnostics")
    if kept is True:
        assert sorted(p.name for p in directory.iterdir()) == before
        assert output.has_record(name)  # the ID stays refused


def test_upgrade_cleanup_is_bounded_and_leaves_old_floor_files_alone(tmp_path):
    output = OutputManager(tmp_path / "out")
    for _ in range(CLEANUP_PER_SCAN + 3):
        old_receipt(output)
    floor = output.root / "replay-floor.json"
    floor.write_bytes(b"\xff damaged")  # no longer read, never deleted
    assert output.maintain_receipts()["receipt_count"] == 3
    assert output.maintain_receipts()["receipt_count"] == 0
    assert [p.name for p in output.root.iterdir()] == [floor.name]
    assert floor.read_bytes() == b"\xff damaged"
    assert os.path.isdir(output.root)


@pytest.mark.parametrize("limit", ["max_receipts", "max_storage_bytes"])
@pytest.mark.parametrize("state", ["success", "failed"])
def test_upgrade_of_a_full_store_admits_the_next_job_at_once(tmp_path, monkeypatch, limit, state):
    """Leftovers of the bounded scan are ended on demand, only as many as needed;
    open evidence among them is kept and still refuses Jobs when it alone is full."""
    monkeypatch.setattr("plasma_core.job_logging.CLEANUP_PER_SCAN", 5)
    output = OutputManager(tmp_path / "out")
    outcome = "PASS" if state == "success" else "FAIL"
    names = [old_receipt(output, state=state, outcome=outcome)[0] for _ in range(60)]
    waiting = [new_job_id() for _ in range(3)]
    for name in waiting:
        old_receipt(output, name=name)
        (output.root / name / "manager-evidence-ack.json").unlink()
    if limit == "max_receipts":
        output.max_receipts = 20
    else:
        output.max_storage_bytes = OutputManager(output.root).maintain_receipts()["storage_bytes"] // 2
    output.maintain_receipts()  # Runtime start
    result = output.maintain_receipts(admission=True, required_bytes=1024)
    assert result["storage_bytes"] + 1024 <= output.max_storage_bytes
    assert result["receipt_count"] < output.max_receipts
    if state == "success":
        assert 0 < sum((output.root / name).exists() for name in names) < 55
    assert set(waiting) <= set(output.pending_evidence_ids())
    output.max_receipts = 3
    with pytest.raises(PlasmaError) as full:
        output.maintain_receipts(admission=True)
    assert full.value.context["receipt_backpressure"] is True
    assert sorted(output.pending_evidence_ids()) == sorted(waiting)
