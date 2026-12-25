"""RT-IO-01: slow storage must not stop the Runtime from answering STATUS.

The Bootstrap's own ``runtime_admission`` asks a real Runtime control socket
while exactly one storage step is slow. Host-only: no Z2 and no real SD card.
``RT_IO_DELAY_S=7`` exceeds the Bootstrap's unchanged 5 s limit.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import threading
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import pytest

from plasma_core.enums import JobState
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.models import PROTOCOL_VERSION
from plasma_core.protocol import Frame
from plasma_server.runtime_control import RuntimeControlServer
from plasma_server.server import PlasmaServer
from plasma_server.site_manager import PPUExecutionLease

from .test_b3_runtime_control_socket import engine as bootstrap
from .test_c3_programming_operations import ops_body, ops_stack
from .test_c3_rest_flash_cycle import run, short_tmp
from .test_ofe1b_resource_reuse_job_image import FW_A, submit
from .test_runtime_activation import _m3_b3_refused, _m3_job, _m3_manager
from .test_site_job_admission import batch

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux AF_UNIX")
DELAY = float(os.environ.get("RT_IO_DELAY_S", "0.8"))
ACK = {"verified_outcome": "PASS", "safe_off_verified": True, "debug_evidence_sha256": "a" * 64}


class SlowSync:
    """Delay the first fsync of one kind of file: a Job state, or a directory."""

    def __init__(self, monkeypatch, kind: str, *, fail: bool = False) -> None:
        self.kind, self.fail, self.fsync = kind, fail, os.fsync
        self.started, self.done = threading.Event(), threading.Event()
        monkeypatch.setattr(os, "fsync", self)

    def _matches(self, fd: int) -> bool:
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if self.kind == "ack":
            return path.is_dir()
        if not path.name.startswith(".job_state.json."):
            return False
        state = json.loads(path.read_text())["state"]
        return state == "queued" if self.kind == "queued" else state not in ("queued", "running")

    def __call__(self, fd: int) -> None:
        if not self.started.is_set() and self._matches(fd):
            self.started.set()
            time.sleep(DELAY)
            self.done.set()
            if self.fail:
                raise OSError(5, "injected fsync failure")
        self.fsync(fd)


@asynccontextmanager
async def observed(manager, slow):
    """Ask STATUS from a thread, as the Bootstrap does, while ``slow`` is slow."""
    with short_tmp() as folder:
        path = Path(folder).resolve() / "run" / "runtime.sock"
        path.parent.mkdir(mode=0o700)
        control = RuntimeControlServer(manager, path)
        await control.start()
        replies: list[tuple[str, float]] = []

        def ask() -> None:
            slow.started.wait(30)
            while not slow.done.is_set():
                begun = time.monotonic()
                state = bootstrap.runtime_admission(path)["state"]
                replies.append((state, time.monotonic() - begun))
                time.sleep(0.02)

        thread = threading.Thread(target=ask)
        thread.start()
        try:
            yield replies
            await asyncio.to_thread(thread.join)
        finally:
            slow.started.set()
            slow.done.set()
            await asyncio.to_thread(thread.join)
            with suppress(Exception):
                await control.close()


def answered(replies) -> None:
    worst = max(latency for _state, latency in replies)
    print(f"replies={len(replies)} worst_s={worst:.3f} states={sorted({s for s, _ in replies})}")
    assert {state for state, _ in replies} <= {"IDLE", "BUSY"}, replies[:4]
    assert worst < DELAY / 2, replies[:4]


@pytest.mark.parametrize("kind", ["queued", "terminal"])
def test_status_is_answered_during_a_slow_job_state_write(tmp_path, monkeypatch, kind):
    async def scenario():
        async with batch(tmp_path) as (manager, job, _token, _acquire):
            slow = SlowSync(monkeypatch, kind)
            async with observed(manager, slow) as replies:
                assert (await manager.enqueue(job())).state is JobState.SUCCESS
            answered(replies)
    asyncio.run(scenario())


def test_status_is_answered_during_a_slow_acknowledgement(tmp_path, monkeypatch):
    async def scenario():
        async with batch(tmp_path) as (manager, job, _token, _acquire):
            request = job()
            assert (await manager.enqueue(request)).state is JobState.SUCCESS
            slow = SlowSync(monkeypatch, "ack")
            async with observed(manager, slow) as replies:
                verdict = await manager.acknowledge_evidence(
                    manager.config.ppu.id, 1, request.job_id, **ACK)
            assert verdict == "ACKNOWLEDGED"
            answered(replies)
    asyncio.run(scenario())


def test_status_is_answered_during_a_slow_active_set_preflight(monkeypatch):
    async def scenario():
        with short_tmp() as folder:
            stack, resource = ops_stack(folder)
            async with stack:
                assets = sys.modules["plasma_package_action_ppu_opf_reference_openocd_py"].ppu_asset_set
                read, reads = assets.read_active, []
                slow = type("Slow", (), {"started": threading.Event(), "done": threading.Event()})

                def slow_read(*args, **kwargs):
                    reads.append(threading.current_thread() is threading.main_thread())
                    if len(reads) == 1:
                        slow.started.set()
                        time.sleep(DELAY)
                        slow.done.set()
                    return read(*args, **kwargs)

                monkeypatch.setattr(assets, "read_active", slow_read)
                async with observed(stack.manager, slow) as replies:
                    status, job = await submit(
                        stack, ops_body(resource, ["erase", "program", "verify"], FW_A))
                assert status == 202 and job["state"] == "success", job
                answered(replies)
                # Every point-of-use verification remains; none runs on the event loop.
                assert reads == [False] * 3
    run(scenario())


# ---------------------------------------------- what may happen during a write

async def started(slow) -> None:
    await asyncio.wait_for(asyncio.to_thread(slow.started.wait, 10), 12)


def refusal(call) -> PlasmaError:
    with pytest.raises(PlasmaError) as denied:
        call()
    return denied.value


def job_state(manager, job_id) -> dict:
    return json.loads((manager.output.root / job_id / "job_state.json").read_text())


def test_nothing_runs_or_is_accepted_twice_before_queued_is_durable(tmp_path, monkeypatch):
    async def scenario():
        async with batch(tmp_path) as (manager, job, _token, _acquire):
            slow = SlowSync(monkeypatch, "queued")
            request = job()
            waiting = manager.enqueue(request)
            await started(slow)
            runtime = manager.registry.get(request.job_id)
            assert refusal(lambda: manager.enqueue(request)).code is ErrorCode.DUPLICATE_JOB
            assert refusal(lambda: manager.enqueue(job())).context["blocking_job_id"] == request.job_id
            assert (await manager.enqueue(job(2))).state is JobState.SUCCESS  # the other Site
            assert not slow.done.is_set()
            assert runtime.state is JobState.QUEUED and runtime.attempt == 0
            assert manager.workers[1].queue.empty() and not runtime.admission.done()
            assert not (manager.output.root / request.job_id / "job_state.json").exists()
            assert (await waiting).state is JobState.SUCCESS
            assert slow.done.is_set()
    asyncio.run(scenario())


def test_the_submitter_is_told_accepted_only_after_the_write(tmp_path, monkeypatch):
    """Through the wire handler: a refused write is a refusal, never an acceptance."""
    async def scenario(fail):
        async with batch(tmp_path / str(fail)) as (manager, job, _token, _acquire):
            server = PlasmaServer.__new__(PlasmaServer)
            server.manager, server.config = manager, manager.config
            request = job()
            frame = Frame(metadata={
                **request.metadata, "protocol_version": PROTOCOL_VERSION,
                "message_type": "request", "operation": request.operation.value,
                "job_id": request.job_id, "site_id": 1, "target": request.target,
                "wait_for_completion": False}, binary=request.image)
            with monkeypatch.context() as patch:
                slow = SlowSync(patch, "queued", fail=fail)
                reply = asyncio.create_task(server._dispatch(frame, "test"))
                await started(slow)
                assert not reply.done()
                if fail:
                    with pytest.raises(PlasmaError) as denied:
                        await reply
                    assert denied.value.code is ErrorCode.OUTPUT_WRITE_FAILED
                    assert request.job_id not in manager.registry._jobs
                else:
                    assert (await reply).metadata["accepted"] is True
                    assert job_state(manager, request.job_id)["job_id"] == request.job_id
                    await manager.registry.get(request.job_id).future
    for fail in (False, True):
        asyncio.run(scenario(fail))


def test_cancel_during_the_queued_write_never_starts_the_job(tmp_path, monkeypatch):
    async def scenario():
        async with batch(tmp_path) as (manager, job, token, _acquire):
            slow = SlowSync(monkeypatch, "queued")
            request = job()
            waiting = manager.enqueue(request)
            await started(slow)
            assert manager.cancel(request.job_id)["accepted"] is True
            result = await waiting
            assert result.state is JobState.CANCELLED and result.attempts == 0
            assert job_state(manager, request.job_id)["state"] == "cancelled"
            assert (await manager.enqueue(job())).state is JobState.SUCCESS
            manager.resource_reservation("release", owner_id="batch-1", token=token)
    asyncio.run(scenario())


def test_a_failed_queued_write_runs_nothing_and_frees_the_site(tmp_path, monkeypatch):
    async def scenario():
        async with batch(tmp_path) as (manager, job, token, _acquire):
            request = job()
            with monkeypatch.context() as patch:
                SlowSync(patch, "queued", fail=True)
                with pytest.raises(PlasmaError) as denied:
                    await manager.enqueue(request)
            assert denied.value.code is ErrorCode.OUTPUT_WRITE_FAILED
            assert request.job_id not in manager.registry._jobs
            assert manager._execution_lease is None
            assert request.job_id not in manager._reservation["job_ids"]
            assert (await manager.enqueue(job())).state is JobState.SUCCESS
            manager.resource_reservation("release", owner_id="batch-1", token=token)
    asyncio.run(scenario())


def test_shutdown_during_the_queued_write_ends_the_job_cancelled(tmp_path, monkeypatch):
    async def scenario():
        async with batch(tmp_path) as (manager, job, _token, _acquire):
            slow = SlowSync(monkeypatch, "queued")
            request = job()
            waiting = manager.enqueue(request)
            await started(slow)
            await asyncio.wait_for(manager.shutdown(), 10)
            assert waiting.done() and waiting.result().state is JobState.CANCELLED
            assert job_state(manager, request.job_id)["state"] == "cancelled"
    asyncio.run(scenario())


def test_no_outcome_is_visible_or_cancellable_before_it_is_durable(tmp_path, monkeypatch):
    async def scenario():
        async with batch(tmp_path) as (manager, job, token, _acquire):
            slow = SlowSync(monkeypatch, "terminal")
            request = job()
            waiting = manager.enqueue(request)
            await started(slow)
            seen = manager.status(job_id=request.job_id)["job"]
            assert seen["state"] == "running" and "result" not in seen
            assert manager.status()["terminal_evidence"] == []
            assert manager.admission_snapshot()["execution"]["busy"] is True
            assert manager.cancel(request.job_id)["accepted"] is False
            assert "active" in refusal(lambda: manager.resource_reservation(
                "release", owner_id="batch-1", token=token)).message
            assert refusal(lambda: manager.enqueue(job())).context["blocking_reason"] == "JOB_ACTIVE"
            assert not waiting.done()
            assert (await waiting).state is JobState.SUCCESS
            assert manager.output.terminal_receipt(request.job_id)["state"] == "success"
    asyncio.run(scenario())


def test_a_visible_outcome_no_longer_holds_the_execution_lease(tmp_path):
    async def scenario():
        async with batch(tmp_path) as (manager, job, token, _acquire):
            request = job()
            seen = []
            manager.enqueue(request)
            runtime = manager.registry.get(request.job_id)
            runtime.future.add_done_callback(lambda _future: seen.append("future"))

            def look():  # at every turn of the event loop
                if runtime.state.terminal:
                    assert manager._execution_lease is None
                    manager.resource_reservation("release", owner_id="batch-1", token=token)
                    seen.append("released")
                else:
                    asyncio.get_running_loop().call_soon(look)
            look()
            while len(seen) < 2:
                await asyncio.sleep(0)
    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_a_failed_terminal_write_is_never_reported_as_success(tmp_path, monkeypatch):
    async def scenario():
        async with batch(tmp_path) as (manager, job, _token, _acquire):
            with monkeypatch.context() as patch:
                SlowSync(patch, "terminal", fail=True)
                result = await manager.enqueue(job())
            assert result.state is JobState.ERROR
            assert result.error.error_code == ErrorCode.OUTPUT_WRITE_FAILED.value
    asyncio.run(scenario())


@pytest.mark.parametrize("kind,expected", [("queued", None), ("terminal", "aborted")])
def test_a_crash_during_a_write_never_leaves_a_success(tmp_path, monkeypatch, kind, expected):
    """The files exactly as a killed Runtime leaves them, read by the next one."""
    async def scenario():
        async with batch(tmp_path) as (manager, job, _token, _acquire):
            slow = SlowSync(monkeypatch, kind)
            request = job()
            waiting = manager.enqueue(request)
            await started(slow)
            shutil.copytree(manager.output.root, tmp_path / "crashed")
            assert not slow.done.is_set()
            await waiting
        restarted, identity, _expected = _m3_manager(tmp_path, root="crashed")
        await restarted.start()
        try:
            path = restarted.output.root / request.job_id / "job_state.json"
            assert (job_state(restarted, request.job_id)["state"] if path.exists() else None) == expected
            assert restarted.resource_reservation_snapshot()["reason"] == "RUNTIME_RESTARTED"
            assert restarted.output.has_record(request.job_id)  # the ID stays refused
            assert refusal(lambda: restarted.enqueue(_m3_job(identity, 1))).code is ErrorCode.PPU_BUSY
        finally:
            await restarted.shutdown()
    asyncio.run(scenario())


def test_receipts_are_scanned_and_acknowledged_during_writes(tmp_path, monkeypatch):
    async def scenario():
        async with batch(tmp_path) as (manager, job, _token, _acquire):
            done = [job() for _ in range(2)]
            for request in done:
                await manager.enqueue(request)
            slow = SlowSync(monkeypatch, "ack")
            ack = lambda request: asyncio.create_task(manager.acknowledge_evidence(  # noqa: E731
                manager.config.ppu.id, 1, request.job_id, **ACK))
            first, again = ack(done[0]), ack(done[0])
            await started(slow)
            assert (await manager.enqueue(job(2))).state is JobState.SUCCESS  # scans the store
            assert not slow.done.is_set() and not first.done()
            assert [await first, await again] == ["ACKNOWLEDGED", "EXPIRED"]
            assert await ack(done[1]) == "ACKNOWLEDGED"
            assert not manager.output.unreadable and len(manager.output._live) == 1
            assert manager.output.maintain_receipts()["receipt_count"] == 1
            assert manager.resource_reservation_snapshot()["state"] == "ACTIVE"
    asyncio.run(scenario())


def during_measurement(monkeypatch, output, job_id, act):
    """Run ``act`` once, when the store scan has begun to measure this Receipt."""
    real, once = type(output)._tree_bytes, []

    def measured(directory):
        if directory.name == job_id and not once:
            once.append(act(directory))
        return real(directory)
    monkeypatch.setattr(type(output), "_tree_bytes", staticmethod(measured))
    return once


def test_a_receipt_ended_by_its_ack_while_it_is_measured_is_normal(tmp_path, monkeypatch):
    async def scenario():
        async with batch(tmp_path) as (manager, job, _token, _acquire):
            done, answers = job(), []
            await manager.enqueue(done)
            slow = SlowSync(monkeypatch, "ack")  # renamed, but the ACK has not returned
            ack = threading.Thread(target=lambda: answers.append(manager.output.acknowledge_evidence(
                manager.config.ppu.id, 1, done.job_id, **ACK)))

            def act(_directory):
                ack.start()
                assert slow.started.wait(10)
            assert not (seen := during_measurement(monkeypatch, manager.output, done.job_id, act))
            assert (await manager.enqueue(job(2))).state is JobState.SUCCESS
            assert seen and not slow.done.is_set()
            await asyncio.to_thread(ack.join)
            assert answers == ["ACKNOWLEDGED"] and not manager.output.unreadable
            assert refusal(lambda: manager.enqueue(done)).code is ErrorCode.DUPLICATE_JOB
            assert manager.registry.get(done.job_id).state is JobState.SUCCESS
    asyncio.run(scenario())


@pytest.mark.parametrize("lost", ["receipt", "result.json"])
def test_a_receipt_lost_without_an_ack_is_never_ignored(tmp_path, monkeypatch, lost):
    """Admission refuses and runs nothing; the periodic scan reports it."""
    async def scenario():
        async with batch(tmp_path) as (manager, job, _token, _acquire):
            done, refused = job(), job(2)
            await manager.enqueue(done)
            real = Path.rglob

            def lose(directory):
                if lost == "receipt":
                    os.rename(directory, tmp_path / "taken")
                    return

                def listed_then_lost(self, pattern):
                    names = list(real(self, pattern))
                    if self == directory:
                        (self / lost).unlink(missing_ok=True)
                    return iter(names)
                monkeypatch.setattr(Path, "rglob", listed_then_lost)
            during_measurement(monkeypatch, manager.output, done.job_id, lose)
            with pytest.raises(FileNotFoundError):
                await manager.enqueue(refused)
            with pytest.raises(PlasmaError):
                manager.registry.get(refused.job_id)
            assert not (manager.output.root / refused.job_id).exists()
            assert manager._execution_lease is None
    asyncio.run(scenario())


def test_only_a_finished_writes_temporary_file_may_disappear(tmp_path, monkeypatch):
    async def scenario():
        async with batch(tmp_path) as (manager, job, _token, _acquire):
            done, real = job(), Path.rglob
            await manager.enqueue(done)
            temporary = manager.output.root / done.job_id / ".job_state.json.1.tmp"
            temporary.write_text("{}")

            def listed_then_renamed(self, pattern):
                names = list(real(self, pattern))
                temporary.unlink(missing_ok=True)
                return iter(names)
            monkeypatch.setattr(Path, "rglob", listed_then_renamed)
            assert manager.output.maintain_receipts()["receipt_count"] == 1
            assert not temporary.exists()
    asyncio.run(scenario())


# --------------------------------------------------- what STATUS may not touch

def test_control_status_never_reads_the_operation_state_file(tmp_path, monkeypatch):
    """Asked over the real control socket; the Gateway's own status still reads it."""
    async def scenario():
        async with batch(tmp_path) as (manager, _job, _token, _acquire):
            reads = []
            monkeypatch.setattr(manager, "_operation_state", lambda: reads.append(1) or "IDLE")
            with short_tmp() as folder:
                path = Path(folder).resolve() / "run" / "runtime.sock"
                path.parent.mkdir(mode=0o700)
                control = RuntimeControlServer(manager, path)
                await control.start()
                observed = await asyncio.to_thread(bootstrap.runtime_admission, path)
                await control.close()
            assert observed == {"state": "BUSY", "resource_reservation": "ACTIVE",
                                "execution_busy": False, "executing_sites": [],
                                "quiesce_active": False}
            assert reads == []
            assert manager.ppu_snapshot()["operation_state"] == "BUSY" and reads == [1]
    asyncio.run(scenario())


@pytest.mark.parametrize("removed", ["fpga_identity", "expired"])
def test_a_restart_decides_the_same_without_the_two_removed_writes(tmp_path, removed):
    """Old files hold the FPGA pin or EXPIRED; new files stay as acquired."""
    async def scenario():
        async with batch(tmp_path) as (manager, _job, _token, _acquire):
            kept = json.loads(manager._reservation_path.read_text())
            assert kept["state"] == "ACTIVE"
            with manager._execution_lock:
                if removed == "fpga_identity":
                    manager._reservation["job_ids"].add("job-1")
                    manager._guard_reserved_fpga_identity("job-1", {"image_id": "image-a"})
                    assert manager._reservation["fpga_identity"] == {"image_id": "image-a"}
                    with pytest.raises(PlasmaError, match="FPGA identity changed"):
                        manager._guard_reserved_fpga_identity("job-1", {"image_id": "image-b"})
                    old = {**kept, "job_ids": ["job-1"], "fpga_identity": {"image_id": "image-a"}}
                else:
                    manager._execution_lease = PPUExecutionLease("rest_client", "batch-1", {"job-1"})
                    manager._reservation["job_ids"].add("job-1")
                    manager._reservation["deadline"] = 0
                    assert manager._reservation_now()["state"] == "EXPIRED"
                    assert json.loads(manager._reservation_path.read_text()) == kept
                    old = {**kept, "job_ids": ["job-1"], "state": "EXPIRED"}
                    manager._execution_lease = None
        decided = []
        for name, record in (("new", kept), ("old", old)):
            (tmp_path / name).mkdir()
            restarted, _identity, expected = _m3_manager(tmp_path, root=name)
            restarted._reservation_path.write_text(json.dumps(record))
            restarted, _identity, expected = _m3_manager(tmp_path, root=name)
            view = restarted.resource_reservation_snapshot()
            assert view["state"] == "RECOVERY_REQUIRED" and _m3_b3_refused(restarted)
            assert refusal(lambda: restarted.resource_reservation(  # noqa: B023
                "acquire", owner_id="batch-2", expected=expected)).code is ErrorCode.PPU_BUSY  # noqa: B023
            persisted = json.loads(restarted._reservation_path.read_text())
            for item in (view, persisted):
                item.pop("recovery_id")
                item.pop("epoch", None)
            decided.append((view, persisted))
        assert decided[0] == decided[1]
    asyncio.run(scenario())
