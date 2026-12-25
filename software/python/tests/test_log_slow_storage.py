"""Persistence P2: log lines. STATUS never waits for them, their number in memory
is limited, and no decision, result or recovery record depends on them."""

import asyncio
import json
import threading
import time
from pathlib import Path

import pytest

from plasma_core import job_logging
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.job_logging import JobEventLogger, OutputManager, ServerEventLogger
from plasma_core.models import JobState, new_job_id

from .test_reservation_slow_storage import ppu
from .test_runtime_activation import _m3_job
from .test_runtime_slow_storage import DELAY, answered, observed, pytestmark, started

__all__ = ["pytestmark"]


class SlowAppend:
    """The first append to a log named ``name`` takes ``DELAY``."""

    def __init__(self, monkeypatch, name, *, when=lambda: True, fail=None):
        self.started, self.done, self.on_loop = threading.Event(), threading.Event(), []
        real = Path.open

        def opened(path, mode="r", *args, **kwargs):
            if path.name == name and mode == "a" and when():
                self.on_loop.append(threading.current_thread() is threading.main_thread())
                if not self.started.is_set():
                    self.started.set()
                    time.sleep(DELAY)
                    self.done.set()
                if fail is not None:
                    raise fail
            return real(path, mode, *args, **kwargs)
        monkeypatch.setattr(Path, "open", opened)


def trail(manager, job):
    path = manager.output.root / job.job_id / "events.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.mark.parametrize("name", ["events.jsonl", "server.log"])
def test_status_is_answered_during_a_slow_append(tmp_path, monkeypatch, name):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            slow = SlowAppend(monkeypatch, name)
            job = _m3_job(unit.identity, 1, token=token)
            async with observed(unit.manager, slow) as replies:
                assert (await unit.manager.enqueue(job)).state is JobState.SUCCESS
            answered(replies)
            assert not any(slow.on_loop)
            events = [item["event"] for item in trail(unit.manager, job)]
            assert events[0] == "job_started" and events[-1] == "job_completed"
    asyncio.run(scenario())


def test_status_is_answered_during_a_line_written_under_the_lock(tmp_path, monkeypatch):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            unit.manager._reservation["job_ids"].add("job-unproven")
            await asyncio.to_thread(unit.manager.server_log.flush)
            slow = SlowAppend(monkeypatch, "server.log")
            async with observed(unit.manager, slow) as replies:
                with pytest.raises(PlasmaError, match="SAFE_OFF not proven"):
                    await unit.reserve("release", token=token)
            assert max(latency for _state, latency in replies) < DELAY / 2
            assert unit.state() == "RECOVERY_REQUIRED"
            assert json.loads(unit.path.read_text())["state"] == "RECOVERY_REQUIRED"
    asyncio.run(scenario())


def test_nothing_runs_before_the_trail_can_be_kept_and_a_cancel_then_wins(tmp_path, monkeypatch):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            slow = SlowAppend(monkeypatch, "events.jsonl")
            job = _m3_job(unit.identity, 1, token=token)
            waiting = unit.manager.enqueue(job)
            await started(slow)
            assert not unit.manager.interfaces[1].calls
            unit.manager.cancel(job.job_id)
            assert (await waiting).state is JobState.CANCELLED
            assert not unit.manager.interfaces[1].calls
    asyncio.run(scenario())


def test_a_trail_that_cannot_be_written_never_ends_in_success(tmp_path, monkeypatch):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            calls = unit.manager.interfaces[1].calls
            SlowAppend(monkeypatch, "events.jsonl", when=lambda: bool(calls), fail=OSError(28, "full"))
            job = _m3_job(unit.identity, 1, token=token)
            result = await unit.manager.enqueue(job)
            assert result.state is not JobState.SUCCESS
            assert result.error.error_code == ErrorCode.OUTPUT_WRITE_FAILED.value
    asyncio.run(scenario())


def test_one_lost_line_during_the_attempt_never_ends_in_success(tmp_path, monkeypatch):
    """The disk refuses one append only; everything after it works again."""
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            calls, refused, real = unit.manager.interfaces[1].calls, [], Path.open

            def opened(path, mode="r", *args, **kwargs):
                if path.name == "events.jsonl" and mode == "a" and calls and not refused:
                    refused.append(1)
                    raise OSError(28, "full")
                return real(path, mode, *args, **kwargs)
            monkeypatch.setattr(Path, "open", opened)
            job = _m3_job(unit.identity, 1, token=token)
            result = await unit.manager.enqueue(job)
            assert refused and result.state is not JobState.SUCCESS
            assert result.error.error_code == ErrorCode.OUTPUT_WRITE_FAILED.value
            assert "log_lines_lost" in [item["event"] for item in trail(unit.manager, job)]
    asyncio.run(scenario())


@pytest.fixture
def last_line_lost(monkeypatch):
    """The disk refuses the line that names the outcome, and nothing before it."""
    named, event = [], JobEventLogger.event
    outcomes = {"job_completed", "job_failed", "job_cancelled"}
    monkeypatch.setattr(JobEventLogger, "event", lambda log, name, **fields: (
        named.append(name) if name in outcomes else None, event(log, name, **fields))[1])
    SlowAppend(monkeypatch, "events.jsonl", when=lambda: bool(named), fail=OSError(28, "full"))
    return named


@pytest.mark.parametrize("outcome", ["success", "failed", "cancelled"])
def test_a_lost_last_line_is_settled_before_the_outcome_is_durable(
        tmp_path, monkeypatch, last_line_lost, outcome):
    """One terminal write. A success becomes an error that still proves SAFE_OFF
    and does not block the Site; any other outcome keeps its own error."""
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            manager, written, terminal = unit.manager, [], OutputManager.write_terminal
            monkeypatch.setattr(OutputManager, "write_terminal", lambda *a: (
                written.append(a[1]["state"]), terminal(*a))[1])
            if outcome == "failed":
                manager.interfaces[1].failures["program"] = 1
            job = _m3_job(unit.identity, 1, token=token)
            waiting = manager.enqueue(job)
            if outcome == "cancelled":
                manager.cancel(job.job_id)
            result = await waiting
            assert last_line_lost
            assert written == [result.state.value]
            assert manager.output.terminal_receipt(job.job_id)["state"] == result.state.value
            if outcome == "success":
                assert result.state is JobState.ERROR
                assert result.error.error_code == ErrorCode.OUTPUT_WRITE_FAILED.value
                assert any(isinstance(item, dict) and item.get("safe_off") is True
                           for item in result.details.values())
            else:
                assert result.state.value == outcome
                assert result.error.error_code != ErrorCode.OUTPUT_WRITE_FAILED.value
            assert manager._job_safe_off_proven(job.job_id)
            assert (await unit.reserve("release", token=token))["state"] == "RELEASED"
    asyncio.run(scenario())


def test_an_outcome_that_is_not_durable_is_told_in_the_trail(tmp_path, monkeypatch):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]

            def refuse(*_args):
                raise PlasmaError(ErrorCode.OUTPUT_WRITE_FAILED, "injected")
            monkeypatch.setattr(OutputManager, "write_terminal", refuse)
            job = _m3_job(unit.identity, 1, token=token)
            result = await unit.manager.enqueue(job)
            assert result.state is JobState.ERROR
            events = [item["event"] for item in trail(unit.manager, job)]
            assert events[-2:] == ["job_completed", "terminal_write_failed"]
    asyncio.run(scenario())


def test_the_outcome_is_published_after_its_whole_trail(tmp_path, monkeypatch):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            unit.manager.interfaces[1].failures["program"] = 1
            job = _m3_job(unit.identity, 1, token=token)
            order, terminal = [], OutputManager.write_terminal
            monkeypatch.setattr(OutputManager, "write_terminal", lambda *a, **k: (
                order.append(trail(unit.manager, job)[-1]["event"]), terminal(*a, **k))[1])
            assert (await unit.manager.enqueue(job)).state is JobState.FAILED
            events = [item["event"] for item in trail(unit.manager, job)]
            assert "stage_failed" in events and events[-1] == "job_failed"
            assert order == ["job_failed"]
    asyncio.run(scenario())


def test_an_operator_recovery_is_on_the_disk_before_it_is_answered(tmp_path):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            unit.manager._reservation["job_ids"].add("job-unproven")
            with pytest.raises(PlasmaError):
                await unit.reserve("release", token=token)
            recovery = unit.manager.resource_reservation_snapshot()["recovery_id"]
            read = await asyncio.to_thread(lambda: (
                unit.manager.recover_resource_reservation(recovery),
                unit.manager.server_log.path.read_text())[1])
            assert "ppu_resource_reservation_recovered" in read and recovery in read
    asyncio.run(scenario())


def test_the_lines_in_memory_are_limited_counted_and_in_order(tmp_path, monkeypatch):
    async def scenario():
        monkeypatch.setattr(job_logging, "LOG_LINES_HELD", 10)
        monkeypatch.setattr(job_logging, "LOG_LINES_HELD_IMPORTANT", 14)
        log = ServerEventLogger(tmp_path)
        slow = SlowAppend(monkeypatch, "server.log")
        log.event("INFO", "first")
        await started(slow)
        for number in range(30):
            log.event("INFO", "line", number=number)
        for number in range(6):
            log.event("ERROR", "important", number=number)
        assert len(log._file._held) == 14
        await asyncio.to_thread(log.flush)
        log.event("INFO", "last")
        await asyncio.to_thread(log.flush)
        lines = [line.split(" ", 1)[1].split() for line in log.path.read_text().splitlines()]
        assert [line[1] for line in lines] == (
            ["first"] + ["line"] * 10 + ["important"] * 4 + ["log_lines_lost", "last"])
        assert [line[2] for line in lines[1:11]] == [f"number={n}" for n in range(10)]
        assert lines[-2][2] == "count=22"
    asyncio.run(scenario())


def test_a_failed_append_is_told_once_and_the_next_line_reports_it(tmp_path, monkeypatch):
    async def scenario():
        broken = [True]
        directory = tmp_path / "job"
        directory.mkdir()
        log = JobEventLogger(directory, 1, new_job_id())
        SlowAppend(monkeypatch, "events.jsonl", when=lambda: broken[0], fail=OSError(28, "full"))
        log.event("one")
        with pytest.raises(PlasmaError) as error:
            await log.written()
        assert error.value.code is ErrorCode.OUTPUT_WRITE_FAILED
        broken[0] = False
        log.event("two")
        await log.written()
        lines = [json.loads(line) for line in log.path.read_text().splitlines()]
        assert [line["event"] for line in lines] == ["two", "log_lines_lost"]
        assert lines[1]["count"] == 1
    asyncio.run(scenario())


def test_lines_of_many_threads_all_arrive(tmp_path):
    async def scenario():
        log = ServerEventLogger(tmp_path)
        log.event("INFO", "loop")
        await asyncio.gather(*(asyncio.to_thread(lambda n=n: [
            log.event("WARNING", "thread", n=n, i=i) for i in range(50)]) for n in range(8)))
        await asyncio.to_thread(log.flush)
        lines = log.path.read_text().splitlines()
        assert len(lines) == 401
        for n in range(8):
            mine = [line for line in lines if f" n={n} " in line]
            assert [line.rsplit("i=", 1)[1] for line in mine] == [str(i) for i in range(50)]
    asyncio.run(scenario())


def test_without_an_event_loop_the_caller_writes(tmp_path):
    log = ServerEventLogger(tmp_path)
    log.event("INFO", "direct")
    assert "direct" in log.path.read_text()
