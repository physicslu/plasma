"""#1902: STATUS never waits for the file or clock work of a Batch start or end.

The Reservation file, the control socket and the Root loader's check are the
real ones. ``RT_IO_DELAY_S=7`` repeats the original event at full length.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from pl.hil import fpga_image_root as root
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.models import PROTOCOL_VERSION, new_job_id
from plasma_core.protocol import Frame
from plasma_manager.programming import BundleProgrammingWorkflow
from plasma_server import site_manager
from plasma_server.server import PlasmaServer

from .test_receipt_unreadable import receipt, unreadable
from .test_runtime_activation import _m3_b3_refused, _m3_job, _m3_manager
from .test_runtime_slow_storage import DELAY, answered, observed, pytestmark, refusal, started

__all__ = ["pytestmark"]
STEPS = ["check", "write", "delete", "worker", "clock"]
SYNCED = {"status": "SYNCED", "warning_code": None, "adjustment_performed": False}


class Slow:
    """Delays the first call of one step; ``during`` runs inside that call."""

    def __init__(self, monkeypatch, manager, step, *, fail=None):
        self.started, self.done, self.fail = threading.Event(), threading.Event(), fail
        self.ended = threading.Event()  # the delayed call itself has returned
        self.during, name = (lambda: None), manager._reservation_path.name
        if step == "check":
            manager._active_resource_resolver = self.wrap(manager._active_resource_resolver)
        elif step == "write":
            real = site_manager.atomic_write_json
            slow = self.wrap(real)
            monkeypatch.setattr(site_manager, "atomic_write_json", lambda path, *a, **k: (
                slow if path.name == name else real)(path, *a, **k))
        elif step == "delete":
            kind, gone = type(manager._reservation_path), type(manager._reservation_path).unlink
            slow = self.wrap(gone)
            monkeypatch.setattr(kind, "unlink", lambda path, *a, **k: (
                slow if path.name == name else gone)(path, *a, **k))
        elif step == "worker":
            manager._site_worker_status_reader = self.wrap(lambda _timeout_s: {
                "epoch": "e1", "supported_sites": [1, 2], "sessions": [], "sealed_sites": [], "admission_record_sites": [], "not_ready": None})
        if step in ("worker", "clock"):
            clock = lambda **_kwargs: dict(SYNCED)  # noqa: E731
            manager._time_sync.execute = self.wrap(clock) if step == "clock" else clock
        if step == "clock":
            manager._site_worker_status_reader = None  # an all-Mock PPU

    def wrap(self, real):
        def call(*args, **kwargs):
            if not self.started.is_set():
                self.started.set()
                time.sleep(DELAY)
                self.during()
                self.done.set()
                try:
                    if self.fail is not None:
                        raise self.fail
                    return real(*args, **kwargs)
                finally:
                    self.ended.set()
            return real(*args, **kwargs)
        return call


class Ppu:
    def __init__(self, tmp_path, root_name="out"):
        self.manager, self.identity, self.expected = _m3_manager(tmp_path, root=root_name)
        self.path = self.manager._reservation_path
        self.server = PlasmaServer(self.manager.config, self.manager)

    async def ask(self, message, **fields):
        reply = await self.server._dispatch(Frame(metadata={
            "protocol_version": PROTOCOL_VERSION, "message_type": message, **fields}), "test")
        return reply.metadata

    async def submit(self, request):
        return await self.server._dispatch(Frame(metadata={
            **request.metadata, "protocol_version": PROTOCOL_VERSION, "message_type": "request",
            "operation": request.operation.value, "job_id": request.job_id, "site_id": 1,
            "target": request.target, "wait_for_completion": False}, binary=request.image), "test")

    def reserve(self, action, owner="batch-1", token=None):
        return self.ask("resource_reservation", action=action, owner_id=owner, token=token,
                        expected=self.expected if action == "acquire" else None)

    def sync(self, token=None):
        return self.ask("pre_start_time_sync", owner_id="batch-1", token=token,
                        threshold_ms=100, budget_ms=1000)

    def state(self):
        return self.manager.admission_snapshot()["resource_reservation"]["state"]

    def loader(self):
        try:
            root.refuse_while_runtime_reserved(self.path)
            return "allowed"
        except root.ImageDeploymentDenied as exc:
            return str(exc)

    def nothing_is_admitted(self):
        assert _m3_b3_refused(self.manager)
        assert refusal(lambda: self.manager.acquire_runtime_quiesce(2)).code is ErrorCode.PPU_BUSY
        assert refusal(lambda: self.manager.package_action_scope("a" * 32).__enter__()
                       ).code is ErrorCode.PPU_BUSY
        assert refusal(lambda: self.manager.resource_reservation(
            "acquire", owner_id="batch-2", expected=self.expected)).code is ErrorCode.PPU_BUSY


@asynccontextmanager
async def ppu(tmp_path):
    unit = Ppu(tmp_path)
    await unit.manager.start()
    try:
        yield unit
    finally:
        await unit.manager.shutdown()


@pytest.mark.parametrize("step", STEPS)
def test_status_is_answered_and_nothing_else_is_admitted(tmp_path, monkeypatch, step):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = None if step in ("check", "write") else (await unit.reserve("acquire"))["token"]
            slow = Slow(monkeypatch, unit.manager, step)
            async with observed(unit.manager, slow) as replies:
                work = asyncio.create_task(
                    unit.reserve("acquire") if token is None
                    else unit.reserve("release", token=token) if step == "delete" else unit.sync(token))
                await started(slow)
                assert unit.state() == {"check": "ACQUIRING", "write": "ACQUIRING",
                                        "delete": "RELEASING"}.get(step, "ACTIVE")
                assert unit.loader() == ("allowed" if token is None
                                         else "RUNTIME_RESOURCE_RESERVATION_ACTIVE")
                unit.nothing_is_admitted()
                assert not work.done() and not slow.done.is_set()
                reply = await work
            answered(replies)
            assert {state for state, _ in replies} == {"BUSY"}
            if step == "delete":
                assert (reply["state"], unit.state(), unit.loader()) == ("RELEASED", "NONE", "allowed")
                assert not _m3_b3_refused(unit.manager)
            else:
                assert unit.state() == "ACTIVE"
                assert unit.loader() == "RUNTIME_RESOURCE_RESERVATION_ACTIVE"
                token = token or reply["token"]
                assert (await unit.manager.enqueue(_m3_job(
                    unit.identity, 1, token=token))).state.value == "success"
    asyncio.run(scenario())


@pytest.mark.parametrize("step", ["worker", "clock"])
def test_a_job_behind_a_slow_clock_correction_waits_and_runs(tmp_path, monkeypatch, step):
    """The submitter gave up on the correction; its Job must neither fail nor overlap it."""
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            slow = Slow(monkeypatch, unit.manager, step)
            sync = asyncio.create_task(unit.sync(token))
            await started(slow)
            sync.cancel()
            request = _m3_job(unit.identity, 1, token=token)
            answer = await unit.submit(request)
            assert slow.done.is_set() and answer.metadata["accepted"] is True
            assert (await unit.manager.registry.get(request.job_id).future).state.value == "success"
            assert unit.manager.runtime_quiesce_snapshot()["active"] is False
    asyncio.run(scenario())


@pytest.mark.parametrize("step", ["worker", "clock"])
def test_the_controller_does_not_take_a_clock_correction_for_maintenance(tmp_path, monkeypatch, step):
    """It gives up after 1.2 s and reads STATUS; a maintenance verdict would end its Batch."""
    async def scenario():
        async with ppu(tmp_path) as unit:
            grant = await unit.reserve("acquire")
            slow = Slow(monkeypatch, unit.manager, step)
            controller = SimpleNamespace(_batch_session=lambda *_a: {"reservation": grant})

            async def verdict():
                status = {"ok": True, **await unit.ask("request", operation="status")}
                assert status["ppu"]["operation_state"] == "BUSY"
                return BundleProgrammingWorkflow._site_ready(
                    controller, status, 1, "mock", "batch-1", "z2")
            sync = asyncio.create_task(unit.sync(grant["token"]))
            await started(slow)
            assert await verdict()
            unit.nothing_is_admitted()
            assert not slow.done.is_set()
            await sync
            # Real maintenance still reads as such.
            unit.manager._runtime_quiesce.acquire(2)
            with pytest.raises(Exception, match="PPU_RUNTIME_QUIESCED"):
                await verdict()
    asyncio.run(scenario())


def test_requests_about_a_job_behind_the_clock_keep_their_order(tmp_path, monkeypatch):
    """Not registered yet is not unknown: repeat, question and cancel all find it."""
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            slow = Slow(monkeypatch, unit.manager, "clock")
            sync = asyncio.create_task(unit.sync(token))
            await started(slow)
            request = _m3_job(unit.identity, 1, token=token)
            about = dict(target_job_id=request.job_id)
            work = [asyncio.create_task(item) for item in (
                unit.submit(request), unit.submit(request),
                unit.ask("request", operation="status", **about),
                unit.ask("request", operation="cancel", **about))]
            await asyncio.sleep(0.05)
            assert not slow.done.is_set() and not any(task.done() for task in work)
            first, again, seen, cancel = await asyncio.gather(*work, return_exceptions=True)
            await sync
            assert first.metadata["accepted"] is True
            assert isinstance(again, PlasmaError) and again.code is ErrorCode.DUPLICATE_JOB
            assert seen["job"]["job_id"] == request.job_id
            assert (cancel["accepted"], cancel["cancel_requested"]) == (True, True)
            result = await unit.manager.registry.get(request.job_id).future
            assert result.state.value == "cancelled"
    asyncio.run(scenario())


def test_a_clock_that_always_fails_holds_nothing_and_stops_no_job(tmp_path, monkeypatch):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]

            def broken(**_kwargs):
                raise RuntimeError("clock")
            monkeypatch.setattr(unit.manager._time_sync, "execute", broken)
            unit.manager._site_worker_status_reader = None  # an all-Mock PPU
            for _ in range(3):
                with pytest.raises(RuntimeError):
                    await unit.sync(token)
                assert unit.manager.runtime_quiesce_snapshot()["active"] is False
                assert unit.manager._clock_correction is False
            result = await unit.manager.enqueue(_m3_job(unit.identity, 1, token=token))
            assert result.state.value == "success"
    asyncio.run(scenario())


@pytest.mark.parametrize("step,fail", [
    ("check", ValueError("damaged Bundle")),
    ("write", PlasmaError(ErrorCode.OUTPUT_WRITE_FAILED, "disk")), ("check", KeyboardInterrupt())])
def test_a_failed_acquire_leaves_no_claim_file_or_token(tmp_path, monkeypatch, step, fail):
    unit = Ppu(tmp_path)
    with monkeypatch.context() as patch:
        Slow(patch, unit.manager, step, fail=fail)
        with pytest.raises((PlasmaError, KeyboardInterrupt)):
            unit.manager.resource_reservation("acquire", owner_id="batch-1", expected=unit.expected)
    assert (unit.state(), unit.loader(), unit.path.exists()) == ("NONE", "allowed", False)
    assert unit.manager._reservation_claim is None and not _m3_b3_refused(unit.manager)
    assert unit.manager.resource_reservation("acquire", owner_id="batch-2", expected=unit.expected)["token"]


def test_a_failed_clock_correction_ends_its_exclusion(tmp_path, monkeypatch):
    unit = Ppu(tmp_path)
    Slow(monkeypatch, unit.manager, "clock", fail=RuntimeError("clock"))
    with pytest.raises(RuntimeError):
        unit.manager.pre_start_time_sync(owner_id="batch-1", token=None, threshold_ms=100, budget_ms=1000)
    assert not _m3_b3_refused(unit.manager)


@pytest.mark.parametrize("step", ["check", "write", "delete"])
def test_isolation_during_the_file_work_wins_and_is_durable(tmp_path, monkeypatch, step):
    unit = Ppu(tmp_path)
    manager = unit.manager
    acquire = lambda: manager.resource_reservation(  # noqa: E731
        "acquire", owner_id="batch-1", expected=unit.expected)
    token = acquire()["token"] if step == "delete" else None
    damaged = receipt(manager, new_job_id())
    slow, seen = Slow(monkeypatch, manager, step), []

    def isolate():
        before = unit.path.read_text() if unit.path.exists() else None
        with unreadable(damaged):
            manager.output.maintain_receipts()
        seen.append(manager.resource_reservation_snapshot())
        # Never a second writer beside the running file work.
        assert (unit.path.read_text() if unit.path.exists() else None) == before
        # An operator may not free the PPU while the file is being changed.
        assert refusal(lambda: manager.recover_resource_reservation(
            seen[0]["recovery_id"])).code is ErrorCode.PPU_BUSY
    slow.during = isolate
    denied = refusal(acquire if token is None else lambda: manager.resource_reservation(
        "release", owner_id="batch-1", token=token))
    assert denied.code is ErrorCode.PPU_BUSY and seen[0]["state"] == "RECOVERY_REQUIRED"
    now = manager.resource_reservation_snapshot()
    assert (now["state"], now["recovery_id"]) == ("RECOVERY_REQUIRED", seen[0]["recovery_id"])
    assert json.loads(unit.path.read_text())["recovery_id"] == now["recovery_id"]
    assert _m3_b3_refused(manager)
    manager.recover_resource_reservation(now["recovery_id"])
    assert (unit.state(), unit.path.exists()) == ("NONE", False)


@pytest.mark.parametrize("step,after_restart", [("check", "NONE"), ("write", "NONE"),
                                                ("delete", "RECOVERY_REQUIRED")])
def test_a_crash_during_the_file_work(tmp_path, monkeypatch, step, after_restart):
    """The next Runtime reads the file exactly as the killed one left it."""
    unit = Ppu(tmp_path)
    call = lambda action, token=None: unit.manager.resource_reservation(  # noqa: E731
        action, owner_id="batch-1", token=token, expected=unit.expected)
    token = call("acquire")["token"] if step == "delete" else None
    slow, left = Slow(monkeypatch, unit.manager, step), []
    slow.during = lambda: left.append(unit.path.read_text() if unit.path.exists() else None)
    call("release", token) if token else call("acquire")
    monkeypatch.undo()
    (tmp_path / "crashed").mkdir()
    if left[0] is not None:
        (tmp_path / "crashed" / unit.path.name).write_text(left[0])
    restarted = Ppu(tmp_path, "crashed")
    assert restarted.state() == after_restart
    assert _m3_b3_refused(restarted.manager) is (after_restart != "NONE")


def test_two_batches_at_once_get_one_token(tmp_path, monkeypatch):
    async def scenario():
        async with ppu(tmp_path) as unit:
            Slow(monkeypatch, unit.manager, "write")
            replies = await asyncio.gather(*(unit.reserve("acquire", f"batch-{n}") for n in range(8)),
                                           return_exceptions=True)
            tokens = [reply["token"] for reply in replies if isinstance(reply, dict)]
            assert len(tokens) == 1 and unit.manager._reservation["token"] == tokens[0]
            assert all(reply.code is ErrorCode.PPU_BUSY for reply in replies
                       if not isinstance(reply, dict))
    asyncio.run(scenario())


def test_status_reports_an_expired_reservation_without_file_work(tmp_path, monkeypatch):
    unit = Ppu(tmp_path)
    unit.manager.resource_reservation("acquire", owner_id="batch-1", expected=unit.expected)
    unit.manager._reservation["deadline"] = 0
    kept = unit.path.read_text()
    with monkeypatch.context() as patch:
        patch.setattr(type(unit.path), "unlink", lambda *_a, **_k: pytest.fail("STATUS deleted"))
        for _ in range(3):
            assert unit.state() == "EXPIRED"
    assert unit.path.read_text() == kept and _m3_b3_refused(unit.manager)
    assert unit.loader() == "RUNTIME_RESOURCE_RESERVATION_ACTIVE"
    # The next Batch settles it; nobody has to wait for the maintenance.
    assert unit.manager.resource_reservation(
        "acquire", owner_id="batch-2", expected=unit.expected)["owner_id"] == "batch-2"


@pytest.mark.parametrize("fails", [0, 2])
def test_maintenance_settles_after_the_owner_vanished(tmp_path, monkeypatch, fails):
    """Bound: one interval, the round and the settling; a failed delete adds rounds."""
    async def scenario():
        unit, interval = Ppu(tmp_path), 0.2
        unit.manager.config.server.receipt_maintenance_interval_s = interval
        real, failed = type(unit.path).unlink, []

        def unlink(path, *args, **kwargs):
            if path == unit.path and len(failed) < fails:
                failed.append(unit.state())
                raise OSError(30, "read-only")
            return real(path, *args, **kwargs)
        monkeypatch.setattr(type(unit.path), "unlink", unlink)
        await unit.manager.start()
        await unit.reserve("acquire")
        unit.manager._reservation["deadline"], begun = 0, time.monotonic()
        while unit.state() != "NONE":
            assert unit.state() in ("EXPIRED", "RELEASING") and _m3_b3_refused(unit.manager)
            assert time.monotonic() - begun < 20
            await asyncio.sleep(0.01)
        waited = time.monotonic() - begun
        print(f"interval_s={interval} failed_deletes={len(failed)} waited_s={waited:.3f}")
        assert failed == ["RELEASING"] * fails and waited >= interval * fails
        assert not unit.path.exists() and not _m3_b3_refused(unit.manager)
        await unit.manager.shutdown()
    asyncio.run(scenario())


def test_an_expired_reservation_is_kept_while_its_job_runs(tmp_path, monkeypatch):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            entered, leave = asyncio.Event(), asyncio.Event()
            interface = unit.manager.interfaces[1]
            real = interface.safe_shutdown

            async def still_running():
                entered.set()
                await leave.wait()
                await real()
            monkeypatch.setattr(interface, "safe_shutdown", still_running)
            work = unit.manager.enqueue(_m3_job(unit.identity, 1, token=token))
            await asyncio.wait_for(entered.wait(), 10)
            unit.manager._reservation["deadline"] = 0
            unit.manager.settle_expired_reservation()
            assert (unit.state(), unit.loader()) == ("EXPIRED", "RUNTIME_RESOURCE_RESERVATION_ACTIVE")
            unit.nothing_is_admitted()
            leave.set()
            assert (await work).state.value == "success"
            unit.manager.settle_expired_reservation()
            assert (unit.state(), unit.loader()) == ("NONE", "allowed")
    asyncio.run(scenario())
