"""ISO-01 P1 (F1): a Batch Reservation of any length settles on real proof.

The Job registry keeps the last 128 terminal Jobs. SAFE_OFF proven by a Job's
own result must outlive that window, and a Job without proof must still isolate
the PPU however long ago it ran. Host-only: a Mock Site models no hardware.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from plasma_core.enums import JobState, Operation
from plasma_core.errors import PlasmaError
from plasma_core.models import JobResult
from plasma_manager.programming_batch import MAX_REPEAT, MAX_RETRY_LIMIT
from plasma_server.job_manager import JobRegistry

from .test_mock_programming_operations import IMAGE_A, IMAGE_B, programming_request
from .test_runtime_activation import _m3_b3_refused, _m3_logged_reasons, _m3_manager


def acquire(manager, expected, owner="batch-1"):
    return manager.resource_reservation("acquire", owner_id=owner, expected=expected)["token"]


def finish(manager, token, index, *, safe_off=True, site=1):
    """One Job through the real admission, registry and lease settlement."""
    job_id = f"job-{index}"
    request = SimpleNamespace(job_id=job_id, site_id=site, metadata={
        "execution_owner_kind": "rest_client", "execution_owner_id": "batch-1",
        "resource_reservation_token": token})
    manager._reserve_execution_job(request)
    runtime = manager.registry.create(request)
    runtime.state, runtime.attempt = JobState.SUCCESS, 1
    runtime.result = JobResult(job_id=job_id, site_id=site, operation=Operation.PROGRAMMING,
                               state=JobState.SUCCESS,
                               details={"programming": {"result": "PASS", "safe_off": safe_off}})
    manager._release_execution_job(job_id)


@pytest.mark.parametrize("sites, jobs", [(1, 129), (2, 130), (8, 256)])
def test_real_mock_jobs_with_retries_release_normally(tmp_path, sites, jobs):
    """Every tenth Cycle fails Verify first and is retried by a new Job."""
    async def scenario():
        manager, identity, expected = _m3_manager(tmp_path, sites=range(1, sites + 1))
        await manager.start()
        try:
            token = acquire(manager, expected)

            async def job(site, operations, image):
                request = programming_request(identity, operations, image, site_id=site)
                return (await manager.enqueue(replace(request, metadata={
                    **request.metadata, "execution_owner_kind": "rest_client",
                    "execution_owner_id": "batch-1",
                    "resource_reservation_token": token}))).state

            async def lane(site, count):
                states = []
                for index in range(count):
                    failing = index % 10 == 1 and index + 1 < count
                    states.append(await job(site, ("verify",) if failing
                                            else ("erase", "program", "verify"),
                                            IMAGE_B if failing else IMAGE_A))
                return states

            counts = [jobs // sites + (site < jobs % sites) for site in range(sites)]
            states = [state for done in await asyncio.gather(*(
                lane(site, count) for site, count in enumerate(counts, 1))) for state in done]
            assert len(states) == jobs and len(manager.registry.all()) <= 129 + sites
            assert states.count(JobState.FAILED) >= sites
            assert set(states) == {JobState.SUCCESS, JobState.FAILED}
            assert manager.resource_reservation("release", owner_id="batch-1",
                                                token=token)["state"] == "RELEASED"
            assert manager.resource_reservation_snapshot()["state"] == "NONE"
            assert not _m3_b3_refused(manager)
        finally:
            await manager.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("position", [0, 100, 255])
def test_one_unproven_job_still_isolates_the_ppu(tmp_path, position):
    async def scenario():
        manager, _identity, expected = _m3_manager(tmp_path)
        token = acquire(manager, expected)
        for index in range(256):
            finish(manager, token, index, safe_off=index != position)
        with pytest.raises(PlasmaError, match="SAFE_OFF not proven"):
            manager.resource_reservation("release", owner_id="batch-1", token=token)
        snapshot = manager.resource_reservation_snapshot()
        assert snapshot["state"] == "RECOVERY_REQUIRED"
        assert snapshot["unproven_job_ids"] == [f"job-{position}"]
        assert _m3_b3_refused(manager)

    asyncio.run(scenario())


def test_maximum_repeat_on_eight_sites_with_every_retry_releases(tmp_path):
    """The contract maximum per PPU, simulated: no device and no Job payload."""
    total = MAX_REPEAT * 8 * (1 + MAX_RETRY_LIMIT)

    async def scenario():
        manager, _identity, expected = _m3_manager(tmp_path, sites=range(1, 9))
        token = acquire(manager, expected)
        for index in range(256):
            finish(manager, token, index, site=1 + index % 8)
        # The rest differ only in their ID: settle them as finish() does.
        for index in range(256, total):
            manager._reservation["job_ids"].add(f"job-{index}")
            manager._safe_off_settled.add(f"job-{index}")
        started = time.monotonic()
        assert manager.resource_reservation("release", owner_id="batch-1",
                                            token=token)["state"] == "RELEASED"
        assert time.monotonic() - started < 5
        token = acquire(manager, expected)
        assert not manager._safe_off_settled  # nothing leaks into the next Batch
        finish(manager, token, 0, safe_off=False)
        with pytest.raises(PlasmaError, match="SAFE_OFF not proven"):
            manager.resource_reservation("release", owner_id="batch-1", token=token)

    asyncio.run(scenario())


def test_long_batch_keeps_ttl_lease_and_clock_rules(tmp_path):
    async def scenario():
        manager, _identity, expected = _m3_manager(tmp_path)
        token = acquire(manager, expected)
        for index in range(200):
            finish(manager, token, index)
        # Clock correction stays refused after the Batch's first Job.
        synced = manager.pre_start_time_sync(owner_id="batch-1", token=token,
                                             threshold_ms=100, budget_ms=100, adjust_ms=0)
        assert synced["status"] == "SKIPPED_BUSY"
        # A running Job still holds the lease and prevents the release.
        request = SimpleNamespace(job_id="running", site_id=1, metadata={
            "execution_owner_kind": "rest_client", "execution_owner_id": "batch-1",
            "resource_reservation_token": token})
        manager._reserve_execution_job(request)
        with pytest.raises(PlasmaError, match="active Jobs"):
            manager.resource_reservation("release", owner_id="batch-1", token=token)
        manager._reservation["deadline"] = time.monotonic() - 1
        assert manager.resource_reservation_snapshot()["state"] == "EXPIRED"
        manager.registry.create(request)  # never finished: no proof
        manager._release_execution_job("running")
        manager.settle_expired_reservation()
        assert manager.resource_reservation_snapshot()["unproven_job_ids"] == ["running"]
        assert _m3_logged_reasons(manager)[-1][1] == "RESERVATION_EXPIRED_SAFE_OFF_NOT_PROVEN"

    asyncio.run(scenario())


def test_a_job_id_admitted_again_needs_its_own_proof(tmp_path):
    async def scenario():
        manager, _identity, expected = _m3_manager(tmp_path)
        token = acquire(manager, expected)
        for index in range(140):
            finish(manager, token, index)
        assert "job-0" not in {job.request.job_id for job in manager.registry.all()}
        finish(manager, token, 0, safe_off=False)
        with pytest.raises(PlasmaError, match="SAFE_OFF not proven"):
            manager.resource_reservation("release", owner_id="batch-1", token=token)

    asyncio.run(scenario())


def test_registry_window_is_unchanged():
    async def scenario():
        registry = JobRegistry()
        for index in range(300):
            registry.create(SimpleNamespace(job_id=str(index))).state = JobState.SUCCESS
        assert len(registry.all()) == 129

    asyncio.run(scenario())
