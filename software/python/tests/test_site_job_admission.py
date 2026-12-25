"""ISO-01: one Job at a time per Site, and the next only after a SAFE_OFF proof.

The same contract for a Mock and a C-3 Site. A Job that provably never asked
for hardware access does not block the next one. Host-only.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from plasma_core.enums import JobState, Operation
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.models import JobRequest
from plasma_opf import bundle_v3

from .test_c3_programming_operations import ops_body, ops_route, ops_stack
from .test_c3_rest_flash_cycle import run, short_tmp
from .test_ofe1b_resource_reuse_job_image import FW_A, submit
from .test_runtime_activation import _m3_job, _m3_manager


@asynccontextmanager
async def batch(tmp_path, sites=(1, 2)):
    manager, identity, expected = _m3_manager(tmp_path, sites=sites)
    await manager.start()

    def acquire():
        return manager.resource_reservation(
            "acquire", owner_id="batch-1", expected=expected)["token"]

    token = acquire()
    try:
        yield manager, lambda site=1, token=token: _m3_job(identity, site, token=token), token, acquire
    finally:
        await manager.shutdown()


def refused(manager, request, reason, blocking):
    before = set(manager._reservation["job_ids"])
    with pytest.raises(PlasmaError) as denied:
        manager.enqueue(request)
    error = denied.value
    assert error.code is ErrorCode.SITE_BUSY
    assert error.recoverable is (reason == "JOB_ACTIVE")
    assert (error.context["blocking_reason"], error.context["blocking_job_id"]) == (reason, blocking)
    # The refused Job leaves nothing behind.
    assert request.job_id not in manager.registry._jobs
    assert manager._reservation["job_ids"] == before
    lease = manager._execution_lease
    assert lease is None or request.job_id not in lease.job_ids
    assert not manager.output.has_record(request.job_id)


def release(manager, token):
    return manager.resource_reservation("release", owner_id="batch-1", token=token)


def test_second_job_is_refused_not_queued_while_the_first_runs(tmp_path):
    async def scenario():
        async with batch(tmp_path) as (manager, job, token, _acquire):
            manager.interfaces[1].default_delay_s = 0.05
            first = job()
            running = manager.enqueue(first)
            refused(manager, job(), "JOB_ACTIVE", first.job_id)  # admitted, not started
            await asyncio.sleep(0.02)
            refused(manager, job(), "JOB_ACTIVE", first.job_id)  # running
            assert manager.workers[1].queue.empty()
            assert (await manager.enqueue(job(2))).state is JobState.SUCCESS  # other Site
            assert (await running).state is JobState.SUCCESS
            assert (await manager.enqueue(job())).state is JobState.SUCCESS
            release(manager, token)
    asyncio.run(scenario())


@pytest.mark.parametrize("evicted", [False, True])
def test_unproven_safe_off_blocks_only_that_site_until_recovery(tmp_path, evicted):
    async def scenario():
        async with batch(tmp_path) as (manager, job, token, acquire):
            manager.interfaces[1].safe_off_fails = True
            bad = job()
            assert (await manager.enqueue(bad)).state is JobState.ERROR
            manager.interfaces[1].safe_off_fails = False
            for _ in range(131 if evicted else 1):
                assert (await manager.enqueue(job(2))).state is JobState.SUCCESS
            assert (bad.job_id in manager.registry._jobs) is not evicted
            for _ in range(2):
                refused(manager, job(), "SAFE_OFF_NOT_PROVEN", bad.job_id)
            with pytest.raises(PlasmaError, match="SAFE_OFF not proven"):
                release(manager, token)
            snapshot = manager.resource_reservation_snapshot()
            assert snapshot["unproven_job_ids"] == [bad.job_id]
            with pytest.raises(PlasmaError, match="RECOVERY_REQUIRED"):
                manager.enqueue(job())
            manager.recover_resource_reservation(snapshot["recovery_id"])
            renewed = acquire()
            assert (await manager.enqueue(job(1, renewed))).state is JobState.SUCCESS
            release(manager, renewed)
    asyncio.run(scenario())


def test_safe_failure_and_cancel_before_start_do_not_block(tmp_path):
    async def scenario():
        async with batch(tmp_path) as (manager, job, token, _acquire):
            manager.interfaces[1].failures["program"] = 1
            assert (await manager.enqueue(job())).state is JobState.FAILED  # SAFE_OFF proven
            cancelled = job()
            waiting = manager.enqueue(cancelled)
            manager.cancel(cancelled.job_id)
            assert (await waiting).state is JobState.CANCELLED
            assert (await manager.enqueue(job())).state is JobState.SUCCESS
            release(manager, token)
    asyncio.run(scenario())


@pytest.mark.parametrize("where", ["bind", "prepare"])
def test_failure_before_any_hardware_access_does_not_block(tmp_path, monkeypatch, where):
    async def scenario():
        async with batch(tmp_path) as (manager, job, token, _acquire):
            interface = type(manager.interfaces[1])
            name = {"bind": "bind_runtime_job", "prepare": "prepare_request"}[where]
            original = getattr(interface, name)

            def denied(*_args):
                raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED, "refused before hardware")

            monkeypatch.setattr(interface, name, denied)
            assert (await manager.enqueue(job())).state is not JobState.SUCCESS
            monkeypatch.setattr(interface, name, original)
            assert (await manager.enqueue(job())).state is JobState.SUCCESS
            release(manager, token)
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["timeout", "cancel", "cancel_reported_as_error",
                                  "refused_retry_after_access"])
def test_doubt_is_never_a_proof(tmp_path, monkeypatch, case):
    """The interface reports "not requested", but work may still be pending or
    an earlier attempt already had access."""
    async def scenario():
        async with batch(tmp_path) as (manager, job, _token, _acquire):
            handler = manager.workers[1].handler
            attempts = []

            async def execute(_request, _stage):
                attempts.append(1)
                interface = manager.interfaces[1]
                if case == "refused_retry_after_access":
                    interface.hardware_requested = len(attempts) == 1
                    raise PlasmaError(ErrorCode.INTERFACE_FAILURE, "x", recoverable=True)
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    if case == "cancel_reported_as_error":
                        raise PlasmaError(ErrorCode.INTERFACE_FAILURE, "late error") from None
                    raise

            request = job()
            if case == "refused_retry_after_access":
                request = JobRequest(  # a Binding Job takes no in-Job retry
                    site_id=1, operation=Operation.ERASE, max_retries=1, retry_backoff_s=0,
                    metadata={key: value for key, value in request.metadata.items()
                              if key.startswith(("execution_owner", "resource_"))})
            elif case != "cancel":
                request = replace(request, timeout_s=0.05)
            with monkeypatch.context() as patch:
                patch.setattr(type(handler), "execute", lambda _self, *args: execute(*args))
                waiting = manager.enqueue(request)
                if case == "cancel":
                    async with asyncio.timeout(10):
                        while not attempts:  # the Job itself must have begun
                            await asyncio.sleep(0.001)
                    manager.cancel(request.job_id)
                assert (await waiting).state is not JobState.SUCCESS
            assert len(attempts) == (2 if case == "refused_retry_after_access" else 1)
            refused(manager, job(), "SAFE_OFF_NOT_PROVEN", request.job_id)
    asyncio.run(scenario())


@pytest.mark.parametrize("in_process", [False, True], ids=["sockets", "in-process"])
def test_c3_refusal_before_a_session_does_not_block_and_releases(in_process):
    async def scenario():
        with short_tmp() as folder:
            stack, narrow = ops_stack(folder, ["program"], in_process=in_process)
            async with stack:
                manager = stack.manager
                resolver = manager._active_resource_resolver
                wide = bundle_v3.resource_set_descriptor(ops_route())
                active = resolver()
                manager._active_resource_resolver = lambda: {
                    **active, "resource_set": wide,
                    "resource_set_sha256": bundle_v3.resource_set_sha256(wide)}
                for _ in range(2):  # refused twice: the first did not block the second
                    status, job = await submit(
                        stack, ops_body(wide, ["erase", "program", "verify"], FW_A))
                    assert status == 202 and "OPERATION_UNSUPPORTED" in json.dumps(job), job
                assert stack.sim.argvs == [] and not stack.core._sessions
                owner, _expected, token = stack._reservation
                manager.resource_reservation("release", owner_id=owner, token=token)
                assert manager.resource_reservation_snapshot()["state"] == "NONE"
    run(scenario())


def test_c3_job_refused_by_a_sealed_site_blocks_the_next_one():
    """The Worker was asked for a session: no claim about the hardware."""
    async def scenario():
        with short_tmp() as folder:
            stack, resource = ops_stack(folder, in_process=False)
            async with stack:
                stack.core._sealed.add(2)
                body = ops_body(resource, ["erase", "program", "verify"], FW_A)
                _status, job = await submit(stack, body)
                assert "SITE_SEALED" in json.dumps(job)
                _status, answer = await submit(stack, body)
                assert "SAFE_OFF_NOT_PROVEN" in json.dumps(answer), answer
                assert stack.sim.argvs == [] and stack.core._sealed == {2}
    run(scenario())
