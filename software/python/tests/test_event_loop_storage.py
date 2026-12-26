"""P1: storage work outside the QUEUED, terminal and ACK writes must not stop
STATUS either, and moving it to a thread must not change what a Job may do.

Host-only. ``RT_IO_DELAY_S`` sets the injected delay.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from plasma_core.enums import JobState, Operation
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.job_logging import OutputManager
from plasma_core.models import PROTOCOL_VERSION, new_job_id
from plasma_core.protocol import Frame

from .test_mock_programming_operations import LENGTH, LOAD_ADDRESS, read_request
from .test_receipt_unreadable import receipt, unreadable
from .test_reservation_slow_storage import Slow, ppu
from .test_runtime_activation import _m3_job, _m3_manager
from .test_runtime_slow_storage import DELAY, answered, job_state, observed, pytestmark, refusal, started

__all__ = ["pytestmark"]


class Late(Slow):
    """``Slow`` for any method: only calls that satisfy ``when`` count."""

    def __init__(self, monkeypatch, owner, name, when=lambda *_a, **_k: True, *, fail=None):
        self.started, self.done, self.fail = threading.Event(), threading.Event(), fail
        self.ended = threading.Event()
        self.during, self.on_loop = (lambda: None), []
        real = getattr(owner, name)
        slow = self.wrap(real)

        def call(*args, **kwargs):
            if not when(*args, **kwargs):
                return real(*args, **kwargs)
            self.on_loop.append(threading.current_thread() is threading.main_thread())
            return slow(*args, **kwargs)
        monkeypatch.setattr(owner, name, call)


def writes(state, **match):
    return lambda _self, _job, data: data["state"] == state and all(
        data.get(key) == value for key, value in match.items())


def read(unit, token):
    request = read_request(unit.identity, LOAD_ADDRESS, LENGTH)
    return replace(request, metadata={**request.metadata, "execution_owner_kind": "rest_client",
                                      "execution_owner_id": "batch-1",
                                      "resource_reservation_token": token})


async def finished(unit, request):
    return await unit.manager.enqueue(request)


# ------------------------------------------------------------ STATUS is answered

@pytest.mark.parametrize("step", [
    "running", "read_output", "admission_bundle", "status_bundle",
    "status_receipts", "isolated_at_admission", "isolated_by_fpga", "unproven_release", "recovery"])
def test_status_is_answered_during(tmp_path, monkeypatch, step):
    async def scenario():
        async with ppu(tmp_path) as unit:
            manager = unit.manager
            token = (await unit.reserve("acquire"))["token"]
            job = _m3_job(unit.identity, 1, token=token)
            wanted = JobState.SUCCESS

            async def act():
                return (await finished(unit, job)).state
            if step == "running":
                slow = Late(monkeypatch, OutputManager, "write_state", writes("running"))
            elif step == "read_output":
                job = read(unit, token)
                slow = Late(monkeypatch, OutputManager, "write_read_sections")
            elif step == "admission_bundle":
                slow = Late(monkeypatch, manager, "_active_resource_resolver")
            elif step in ("status_bundle", "status_receipts"):
                slow = (Late(monkeypatch, manager, "_active_resource_resolver")
                        if step == "status_bundle" else
                        Late(monkeypatch, OutputManager, "pending_evidence_ids"))
                wanted = True

                async def act():
                    return (await unit.server._dispatch(Frame(metadata={
                        "protocol_version": PROTOCOL_VERSION, "message_type": "request",
                        "operation": "status"}), "test")).metadata["ok"]
            else:
                wanted = "RECOVERY_REQUIRED"
                if step == "isolated_at_admission":
                    monkeypatch.setattr(manager, "_active_resource_resolver", lambda real=(
                        manager._active_resource_resolver): {**real(), "generation": 9})
                    slow = Slow(monkeypatch, manager, "write")

                    async def act():
                        with pytest.raises(PlasmaError, match="identity changed"):
                            await finished(unit, job)
                        return unit.state()
                elif step == "isolated_by_fpga":
                    await finished(unit, job)
                    guard = manager._guard_reserved_fpga_identity
                    guard(job.job_id, {"image_id": "one"})
                    slow = Slow(monkeypatch, manager, "write")

                    async def act():  # Providers call it on the event loop
                        with pytest.raises(PlasmaError, match="FPGA identity changed"):
                            guard(job.job_id, {"image_id": "two"})
                        return unit.state()
                else:
                    manager._reservation["job_ids"].add("job-unproven")
                    if step == "unproven_release":
                        slow = Slow(monkeypatch, manager, "write")

                        async def act():
                            with pytest.raises(PlasmaError, match="SAFE_OFF not proven"):
                                await unit.reserve("release", token=token)
                            return unit.state()
                    else:
                        with pytest.raises(PlasmaError):
                            await unit.reserve("release", token=token)
                        slow, wanted = Slow(monkeypatch, manager, "delete"), "NONE"
                        slow.during = lambda: seen.append(unit.state())
                        seen = []

                        async def act():
                            now = manager.resource_reservation_snapshot()["recovery_id"]
                            result = await asyncio.to_thread(
                                manager.recover_resource_reservation, now)
                            assert seen == ["RECOVERY_REQUIRED"]  # not free before the file is gone
                            return result["state"]
            async with observed(manager, slow) as replies:
                assert await act() == wanted
            if wanted == "RECOVERY_REQUIRED" or step == "recovery":
                worst = max(latency for _state, latency in replies)
                assert replies and worst < DELAY / 2, replies[:4]
                assert await asyncio.to_thread(slow.ended.wait, 30)  # handed off: not awaited by act
                assert unit.path.exists() is (step != "recovery")
                if unit.path.exists():
                    assert json.loads(unit.path.read_text())["state"] == "RECOVERY_REQUIRED"
            else:
                answered(replies)
                assert not any(slow.on_loop)
    asyncio.run(scenario())


def test_status_is_answered_while_every_thread_waits_for_storage(tmp_path, monkeypatch):
    """The dual-core PPU has few threads. STATUS needs none of them."""
    async def scenario():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(2))
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            slow = Late(monkeypatch, OutputManager, "write_state", lambda *_a: False)
            both, write = threading.Barrier(2), OutputManager.write_state

            def wait(self, job_id, data):
                if data["state"] == "running":
                    both.wait(10)  # both threads are inside a write
                    slow.started.set()
                    time.sleep(DELAY)
                    slow.done.set()
                return write(self, job_id, data)
            monkeypatch.setattr(OutputManager, "write_state", wait)
            async with observed(unit.manager, slow) as replies:
                results = await asyncio.gather(*(finished(unit, _m3_job(
                    unit.identity, site, token=token)) for site in (1, 2)))
            assert {item.state for item in results} == {JobState.SUCCESS}
            answered(replies)
    asyncio.run(scenario())


# ------------------------------------------------- order, cancel, failure, crash

def test_nothing_runs_before_running_is_durable_and_a_cancel_then_wins(tmp_path, monkeypatch):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            slow = Late(monkeypatch, OutputManager, "write_state", writes("running"))
            job = _m3_job(unit.identity, 1, token=token)
            waiting = unit.manager.enqueue(job)
            await started(slow)
            assert not unit.manager.interfaces[1].calls
            assert unit.manager.cancel(job.job_id)["accepted"] is True
            result = await waiting
            assert result.state is JobState.CANCELLED and result.attempts == 0
            assert slow.done.is_set() and not unit.manager.interfaces[1].calls
            assert job_state(unit.manager, job.job_id)["state"] == "cancelled"
            assert (await unit.reserve("release", token=token))["state"] == "RELEASED"
    asyncio.run(scenario())


def test_a_failed_running_write_runs_nothing(tmp_path, monkeypatch):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            Late(monkeypatch, OutputManager, "write_state", writes("running"),
                 fail=PlasmaError(ErrorCode.OUTPUT_WRITE_FAILED, "injected"))
            result = await finished(unit, _m3_job(unit.identity, 1, token=token))
            assert result.state is JobState.ERROR and not unit.manager.interfaces[1].calls
    asyncio.run(scenario())


def test_a_late_running_state_never_replaces_the_outcome(tmp_path, monkeypatch):
    """The Job is cancelled while its RUNNING state is being written."""
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            order, terminal = [], OutputManager.write_terminal
            slow = Late(monkeypatch, OutputManager, "write_state", writes("running"))
            late = OutputManager.write_state
            monkeypatch.setattr(OutputManager, "write_state", lambda *a: (
                late(*a), order.append(a[2]["state"]))[0])
            monkeypatch.setattr(OutputManager, "write_terminal", lambda *a, **k: (
                order.append("terminal"), terminal(*a, **k))[1])
            job = _m3_job(unit.identity, 1, token=token)
            waiting = unit.manager.enqueue(job)
            await started(slow)
            unit.manager.cancel(job.job_id)
            result = await waiting
            assert order.count("terminal") == 1
            assert order.index("running") < order.index("terminal")
            assert "running" not in order[order.index("terminal"):]
            saved = job_state(unit.manager, job.job_id)
            assert saved["state"] == result.state.value != "running"
            assert unit.manager.output.terminal_receipt(job.job_id)["state"] == saved["state"]
    asyncio.run(scenario())


def stage_events(unit, job):
    path = unit.manager.output.root / job.job_id / "events.jsonl"
    return [json.loads(line)["event"] for line in path.read_text().splitlines()]


def test_a_failed_stage_of_a_job_that_still_ends_well_is_in_its_trail(tmp_path, monkeypatch):
    """A Provider may report a failed stage and still finish the Job."""
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            handler = unit.manager.workers[1].handler
            execute = handler.execute

            async def recovered(request, stage_callback):
                output = await execute(request, stage_callback)
                await stage_callback("verify", "failed", {})
                return output
            monkeypatch.setattr(handler, "execute", recovered)
            job = _m3_job(unit.identity, 1, token=token)
            assert (await unit.manager.enqueue(job)).state is JobState.SUCCESS
            assert unit.manager.output.terminal_receipt(job.job_id)["state"] == "success"
            events = stage_events(unit, job)
            assert events.index("stage_failed") < events.index("job_completed")
    asyncio.run(scenario())


def test_a_failed_stage_keeps_its_error_and_writes_no_state_of_its_own(tmp_path, monkeypatch):
    """The trail outlasts the Job deadline: still the stage's error, not a timeout."""
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            unit.manager.interfaces[1].failures["program"] = 1
            states, real, slow = [], OutputManager.write_state, []
            monkeypatch.setattr(OutputManager, "write_state", lambda *a: (
                states.append(a[2]["state"]), real(*a))[1])
            append = Path.open

            def opened(path, mode="r", *args, **kwargs):
                if (path.name == "events.jsonl" and mode == "a" and not slow
                        and unit.manager.interfaces[1].calls):
                    slow.append(1)
                    time.sleep(DELAY)
                return append(path, mode, *args, **kwargs)
            monkeypatch.setattr(Path, "open", opened)
            job = replace(_m3_job(unit.identity, 1, token=token), timeout_s=DELAY / 2)
            result = await finished(unit, job)
            assert slow and result.state is JobState.FAILED
            assert "program failure" in result.error.message
            assert states == ["queued", "running", "failed"]
            saved = job_state(unit.manager, job.job_id)
            assert (saved["state"], saved["stage_state"]) == ("failed", "failed")
            assert "stage_failed" in stage_events(unit, job)
    asyncio.run(scenario())


def retrying(unit, token):
    job = _m3_job(unit.identity, 1, token=token)
    plain = {key: job.metadata[key] for key in (
        "execution_owner_kind", "execution_owner_id", "resource_reservation_token")}
    return replace(job, operation=Operation.ERASE, image=b"", max_retries=1, metadata=plain)


@pytest.mark.parametrize("fail", [None, OSError(28, "full")])
def test_a_retry_starts_only_after_the_trail_of_the_failed_attempt(tmp_path, monkeypatch, fail):
    """A trail that cannot be written stops the retry and keeps the real error."""
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            interface = unit.manager.interfaces[1]
            interface.failures["erase"] = 1
            calls, real = [], Path.open

            def opened(path, mode="r", *args, **kwargs):
                if path.name == "events.jsonl" and mode == "a" and interface.calls and not calls:
                    time.sleep(DELAY)
                    calls.append(interface.calls["erase"])
                    if fail is not None:
                        raise fail
                return real(path, mode, *args, **kwargs)
            monkeypatch.setattr(Path, "open", opened)
            result = await finished(unit, retrying(unit, token))
            assert calls == [1]
            if fail is None:
                assert result.state is JobState.SUCCESS and result.attempts == 2
                assert interface.calls["erase"] == 2
                return
            assert result.state is JobState.FAILED and result.attempts == 1
            assert interface.calls["erase"] == 1
            assert "erase failure" in result.error.message
            assert result.error.context["retry_stopped_by"] == ErrorCode.OUTPUT_WRITE_FAILED.value
            assert not result.attempt_history[0].retry_scheduled
    asyncio.run(scenario())


def test_a_restart_judges_a_job_alike_with_and_without_a_failed_stage(tmp_path):
    """Why the stage-failed state write could go: a crash after RUNNING, or after
    a stage failed, ends the Job the same way."""
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            job = _m3_job(unit.identity, 1, token=token)
            assert (await finished(unit, job)).state is JobState.SUCCESS
            output, verdicts = unit.manager.output, []
            saved = job_state(unit.manager, job.job_id)
            for stage in ({"stage": None, "stage_state": None, "stage_states": {}},
                          {"stage": "program", "stage_state": "failed",
                           "stage_states": {"erase": "completed", "program": "failed"}}):
                output.write_state(job.job_id, {**saved, **stage, "state": "running"})
                assert output.recover_incomplete() == [job.job_id]
                receipt_ = output.terminal_receipt(job.job_id)
                verdicts.append((receipt_["state"], receipt_["result"]["error"]["error_code"],
                                 job_state(unit.manager, job.job_id)["state"]))
            assert verdicts[0] == verdicts[1]
            assert verdicts[0] == ("aborted", ErrorCode.JOB_ABORTED.value, "aborted")
    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["damaged", "changed"])
def test_a_bad_bundle_found_at_admission_isolates_before_the_answer(tmp_path, monkeypatch, kind):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            real = unit.manager._active_resource_resolver

            def bad():
                if kind == "damaged":
                    raise RuntimeError("ASSET_SET_CORRUPT")
                return {**real(), "generation": 9}
            monkeypatch.setattr(unit.manager, "_active_resource_resolver", bad)
            job = _m3_job(unit.identity, 1, token=token)
            with pytest.raises(PlasmaError):
                await unit.submit(job)
            assert json.loads(unit.path.read_text())["state"] == "RECOVERY_REQUIRED"
            assert not unit.manager.interfaces[1].calls
            assert not unit.manager.output.has_record(job.job_id)
            assert unit.manager.execution_lease_snapshot()["busy"] is False
    asyncio.run(scenario())


def test_a_receipt_found_unreadable_at_admission_isolates_before_the_answer(tmp_path):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            damaged = receipt(unit.manager, new_job_id())
            unit.manager.output.maintain_receipts()  # indexed while it was still readable
            with unreadable(damaged):
                with pytest.raises(PlasmaError):
                    await unit.submit(_m3_job(unit.identity, 1, token=token))
                saved = json.loads(unit.path.read_text())
            assert (saved["state"], saved["reason"]) == ("RECOVERY_REQUIRED", "RECEIPT_STORAGE_UNREADABLE")
            assert not unit.manager.interfaces[1].calls
    asyncio.run(scenario())


def test_a_job_that_ends_during_a_slow_status_is_shown_with_its_result(tmp_path, monkeypatch):
    """One answer never says that a Job ended without carrying its evidence."""
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            slow = Late(monkeypatch, OutputManager, "pending_evidence_ids")
            unit.manager.interfaces[1].default_delay_s = DELAY / 20
            job = _m3_job(unit.identity, 1, token=token)
            running = unit.manager.enqueue(job)  # already known when the observation starts
            asking = asyncio.create_task(unit.server._dispatch(Frame(metadata={
                "protocol_version": PROTOCOL_VERSION, "message_type": "request",
                "operation": "status"}), "test"))
            await started(slow)
            assert not running.done()
            assert (await running).state is JobState.SUCCESS
            assert not slow.done.is_set()  # the Job ended inside the observation
            answer = await asking
            assert answer.metadata["sites"][0]["latest_job"]["state"] == "success"
            [evidence] = answer.map_data["terminal_evidence"]
            assert evidence["job_id"] == job.job_id and evidence["result"]["state"] == "success"
    asyncio.run(scenario())


def test_a_second_submission_is_not_accepted_on_an_undecided_first(tmp_path, monkeypatch):
    """Same ID, other content, while the first is checked and then refused."""
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            slow = Late(monkeypatch, unit.manager, "_active_resource_resolver",
                        fail=RuntimeError("ASSET_SET_CORRUPT"))
            job = _m3_job(unit.identity, 1, token=token)

            def frame(**extra):
                return Frame(metadata={
                    "protocol_version": PROTOCOL_VERSION, "message_type": "request",
                    "operation": "jobs"}, map_data={"jobs": [{"map_data": {}, "metadata": {
                        **job.metadata, "protocol_version": PROTOCOL_VERSION,
                        "message_type": "request", "operation": "programming",
                        "job_id": job.job_id, "site_id": 1, "target": job.target,
                        "wait_for_completion": False, **extra}}]}, binary=job.image)
            first = asyncio.create_task(unit.server._dispatch(frame(), "test"))
            await started(slow)
            monkeypatch.setattr(unit.manager, "_active_resource_resolver", lambda: (
                _ for _ in ()).throw(RuntimeError("ASSET_SET_CORRUPT")))
            other = await unit.server._dispatch(frame(timeout_s=-1), "test")
            row = other.metadata["admissions"][0]
            assert row["accepted"] is False
            assert (await first).metadata["admissions"][0]["accepted"] is False
            assert unit.manager.registry.all() == []
    asyncio.run(scenario())


def test_damage_found_during_a_recovery_is_not_accepted_by_it(tmp_path, monkeypatch):
    async def scenario():
        async with ppu(tmp_path) as unit:
            manager = unit.manager
            token = (await unit.reserve("acquire"))["token"]
            manager._reservation["job_ids"].add("job-unproven")
            with pytest.raises(PlasmaError):
                await unit.reserve("release", token=token)
            old = manager.resource_reservation_snapshot()["recovery_id"]
            damaged = receipt(manager, new_job_id())
            slow = Slow(monkeypatch, manager, "delete")

            def during():
                manager.output.maintain_receipts()
                assert unit.state() == "RECOVERY_REQUIRED"
                assert "active" in refusal(lambda: manager.recover_resource_reservation(
                    manager.resource_reservation_snapshot()["recovery_id"])).message
            slow.during = during
            with unreadable(damaged):
                await asyncio.to_thread(manager.recover_resource_reservation, old)
                now = manager.resource_reservation_snapshot()
                assert now["state"] == "RECOVERY_REQUIRED" and now["recovery_id"] != old
                assert json.loads(unit.path.read_text())["recovery_id"] == now["recovery_id"]
    asyncio.run(scenario())


def test_a_crash_before_the_isolation_is_written_still_isolates(tmp_path, monkeypatch):
    async def scenario():
        async with ppu(tmp_path) as unit:
            token = (await unit.reserve("acquire"))["token"]
            await finished(unit, _m3_job(unit.identity, 1, token=token))
            on_disk = []
            slow = Slow(monkeypatch, unit.manager, "write")
            slow.during = lambda: on_disk.append(unit.path.read_text())
            monkeypatch.setattr(unit.manager, "_active_resource_resolver", lambda real=(
                unit.manager._active_resource_resolver): {**real(), "generation": 9})
            with pytest.raises(PlasmaError):
                await finished(unit, _m3_job(unit.identity, 1, token=token))
        restarted, _identity, _expected = _m3_manager(tmp_path / "crash")
        restarted._reservation_path.parent.mkdir(parents=True, exist_ok=True)
        restarted._reservation_path.write_text(on_disk[0])
        again, _identity, _expected = _m3_manager(tmp_path / "crash")
        assert again.resource_reservation_snapshot()["state"] == "RECOVERY_REQUIRED"
    asyncio.run(scenario())
