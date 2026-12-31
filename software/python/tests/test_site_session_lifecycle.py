"""#1938: a Session that a Job loses while it is being opened never keeps its Site.

The Runtime waits for the answer and closes the Session; if the answer itself is
lost, the Site Worker gives the Site back once the unused Session has expired.
Real ``SiteWorkerCore`` and ``SiteWorkerServer``; only the adapter is a stand-in.
"""
import asyncio
import os
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace

import pytest

from plasma_core.errors import ErrorCode, PlasmaError
from plasma_interfaces.site_worker_c3 import (
    SiteWorkerControlClient, SiteWorkerRefused, run_job_operations)

from .test_c3_rest_flash_cycle import short_tmp
from .test_opf_3b_session_integration import Adapter as BaseAdapter, worker
from .test_runtime_activation import _m3_job, _m3_manager

ME = (os.getpid(), os.getuid(), os.getgid())


class Adapter(BaseAdapter):
    def __init__(self):
        super().__init__()
        self.running, self.finish = threading.Event(), threading.Event()
        self.finish.set()

    def run(self, *args, **kwargs):
        self.running.set()
        assert self.finish.wait(10)
        return super().run(*args, **kwargs)


class Bench:
    """``hold``: the Worker has done the open, its answer is still on the way."""

    def __init__(self, tmp_path, folder):
        self.now, self.adapter = 0.0, Adapter()
        self.core = worker.SiteWorkerCore(
            self.adapter, runtime_pid=os.getpid, lease_verifier=lambda job, kind: True,
            seal_dir=tmp_path / "seals", clock=lambda: self.now)
        self.ops, self.opened, self.hold = [], threading.Event(), threading.Event()
        self.hold.set()
        handle = self.core.handle

        def answer(request, *args, **kwargs):
            reply = handle(request, *args, **kwargs)
            self.ops.append(request["op"])
            if request["op"] == "open_job_session":
                self.opened.set()
                self.hold.wait(10)
            return reply
        self.core.handle = answer
        self.images = tmp_path / "images"
        path = os.path.join(folder, "w.sock")
        self.server = worker.SiteWorkerServer(self.core, self.images.__class__(path),
                                              role="control", mode=0o600)
        self.server.start()
        self.client = SiteWorkerControlClient(path, timeout_s=5)

    def open(self, job="job-a", **fields):
        return self.client.call("open_job_session", job_id=job, sites=[1], max_runtime_s=10, **fields)

    def direct(self, op, **fields):
        reply = self.core.handle({"protocol": worker.PROTOCOL, "op": op, **fields}, ME, "control")
        return reply["result"] if reply["ok"] else reply["error"]

    def next_job(self, job="job-b"):
        return self.direct("open_job_session", job_id=job, sites=[1], max_runtime_s=10)

    def job(self, factory=None):
        return run_job_operations(
            self.client, operation="programming", operations=("program",), job_id="job-a",
            site_id=1, icpn="part", image=b"1234", image_root=self.images, max_runtime_s=10,
            session_factory=factory or self.open, address=0, length=4)

    def nothing_left(self):
        assert self.core._sessions == {} and self.core._site_owners == {}
        assert list(self.images.iterdir()) == []


@pytest.fixture
def bench(tmp_path):
    with short_tmp() as folder:
        item = Bench(tmp_path, folder)
        try:
            yield item
        finally:
            item.hold.set()
            item.adapter.finish.set()
            item.server.close()


async def until(event):
    for _ in range(1000):
        if event.is_set():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("never happened")


async def cancelled(task):
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(asyncio.shield(task), 10)
    assert task.cancelled()


# --- A: the Runtime finishes the open, then closes ---------------------------------

@pytest.mark.parametrize("cancels", [1, 3])
def test_cancel_while_opening_waits_and_closes_once(bench, cancels):
    async def scenario():
        bench.hold.clear()
        task = asyncio.create_task(bench.job())
        await until(bench.opened)
        for _ in range(cancels):
            task.cancel()
            await asyncio.sleep(0.02)
        assert not task.done() and bench.ops == ["open_job_session"]
        bench.hold.set()
        await cancelled(task)
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(scenario())
    assert bench.ops == ["open_job_session", "close_session"]
    bench.nothing_left()
    assert isinstance(bench.next_job(), dict)


def test_job_limit_while_opening_stays_a_timeout_and_closes(bench):
    async def scenario():
        bench.hold.clear()
        task = asyncio.create_task(bench.job())
        asyncio.get_running_loop().call_later(0.2, bench.hold.set)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(task, 0.1)

    asyncio.run(scenario())
    assert bench.ops == ["open_job_session", "close_session"]
    bench.nothing_left()


def test_cancel_at_any_moment_leaves_no_session(bench):
    async def one(delay):
        task = asyncio.create_task(bench.job())
        await asyncio.sleep(delay)
        task.cancel()
        # The adapter has no Profile: a Job that gets as far as the bind is refused there.
        await asyncio.wait({task})
        if not task.cancelled():
            assert "PROFILE_NOT_BOUND" in str(task.exception())
        for _ in range(1000):  # a cancel during the close: the close still ends by itself
            if not bench.core._sessions:
                break
            await asyncio.sleep(0.005)
        bench.nothing_left()

    async def scenario():
        for step in range(120):
            await one(step * 0.00005)

    asyncio.run(scenario())
    assert bench.ops.count("open_job_session") == bench.ops.count("close_session") > 0


def test_cancel_before_a_thread_is_free_opens_nothing_and_does_not_wait(bench):
    async def scenario():
        loop, busy = asyncio.get_running_loop(), threading.Event()
        loop.set_default_executor(ThreadPoolExecutor(1))
        blocker = loop.run_in_executor(None, busy.wait, 10)
        task = asyncio.create_task(bench.job())
        await asyncio.sleep(0.02)
        task.cancel()
        try:
            await cancelled(task)
            assert not blocker.done()
        finally:
            busy.set()
            await blocker

    asyncio.run(scenario())
    assert bench.ops == []
    bench.nothing_left()


def test_open_that_starts_just_after_the_cancel_sends_nothing(bench):
    class Late(ThreadPoolExecutor):
        """The thread already has the work (too late to cancel), but has not begun it."""

        def submit(self, fn, /, *args, **kwargs):
            self.future, self.work = Future(), lambda: fn(*args, **kwargs)
            assert self.future.set_running_or_notify_cancel()
            return self.future

    async def scenario():
        late = Late(1)
        asyncio.get_running_loop().set_default_executor(late)
        task = asyncio.create_task(bench.job())
        await asyncio.sleep(0.02)
        task.cancel()
        await cancelled(task)
        with pytest.raises(SiteWorkerRefused):
            late.work()

    asyncio.run(scenario())
    assert bench.ops == []


def after_cancel(bench, factory):
    entered, go = threading.Event(), threading.Event()

    def held():
        entered.set()
        assert go.wait(10)
        return factory()

    async def scenario():
        task = asyncio.create_task(bench.job(held))
        await until(entered)
        task.cancel()
        await asyncio.sleep(0.02)
        go.set()
        await asyncio.wait({task}, timeout=10)
        assert task.done()
        return None if task.cancelled() else task.exception()

    return asyncio.run(scenario())


def test_refused_open_after_a_cancel_stays_cancelled(bench):
    other = bench.next_job()
    assert after_cancel(bench, bench.open) is None
    assert "close_session" not in bench.ops
    assert list(bench.core._sessions) == [other["session_id"]]


def test_unconfirmed_open_after_a_cancel_is_unknown(bench):
    def lost():
        bench.open()
        raise SiteWorkerRefused("SITE_WORKER_UNREACHABLE:TimeoutError")

    error = after_cancel(bench, lost)
    assert isinstance(error, PlasmaError) and error.context["outcome_unknown"] is True
    assert error.context["site_worker_stage"] == "open" and not error.recoverable


def test_receipt_check_that_failed_after_a_cancel_is_not_closed_twice(bench):
    def mismatch():  # as open_provider_job_session: closes by itself, then raises
        bench.client.call("close_session", session_id=bench.open()["session_id"])
        raise ValueError("SESSION_BINDING_MISMATCH")

    assert after_cancel(bench, mismatch) is None
    assert bench.ops == ["open_job_session", "close_session"]
    bench.nothing_left()


def test_unconfirmed_close_after_a_cancel_is_unknown(bench):
    def gone():
        opened = bench.open()
        bench.direct("close_session", session_id=opened["session_id"])
        return opened

    error = after_cancel(bench, gone)
    assert isinstance(error, PlasmaError) and error.context["outcome_unknown"] is True
    assert error.context["site_worker_stage"] == "close"


@pytest.mark.parametrize("cancel_when, want", [
    (None, "timeout"), ("running", "cancelled"), ("limit reached", "timeout")])
def test_result_names_what_came_first_when_the_clean_up_outlasts_the_job_limit(
        tmp_path, cancel_when, want):
    """The wait for the open can end after the Job limit of 0.2 s.

    The limit counts from the start of the Job, not from ``enqueue``: the cancel
    waits for what the Job does, not for a time."""
    async def scenario():
        reached = {"running": asyncio.Event(), "limit reached": asyncio.Event()}

        manager, identity, expected = _m3_manager(tmp_path, sites=(1,))

        async def execute(_request, _stage):
            try:
                reached["running"].set()
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                reached["limit reached"].set()
                until_ = asyncio.get_running_loop().time() + 0.5
                while (left := until_ - asyncio.get_running_loop().time()) > 0:
                    try:
                        await asyncio.sleep(left)
                    except asyncio.CancelledError:
                        pass
                raise
        manager.workers[1].handler.execute = execute
        await manager.start()
        try:
            token = manager.resource_reservation(
                "acquire", owner_id="batch-1", expected=expected)["token"]
            job = replace(_m3_job(identity, 1, token=token), timeout_s=0.2)
            waiting = manager.enqueue(job)
            if cancel_when is not None:
                await asyncio.wait_for(reached[cancel_when].wait(), 10)
                assert manager.cancel(job.job_id)["accepted"] is True
            result = await asyncio.wait_for(waiting, 10)
            assert result.state.value == want
            assert result.error.error_code == {"timeout": ErrorCode.OPERATION_TIMEOUT.value,
                                               "cancelled": ErrorCode.OPERATION_CANCELLED.value}[want]
            assert manager.output.terminal_receipt(job.job_id)["state"] == want
        finally:
            await manager.shutdown()

    asyncio.run(scenario())


# --- B: the Site Worker gives an expired, unused Session back ------------------------

def test_lost_answer_gives_the_site_back_only_after_the_session_limit(bench):
    async def scenario():
        bench.hold.clear()
        await bench.job(lambda: bench.open(timeout_s=0.1))

    with pytest.raises(PlasmaError, match="SITE_WORKER_UNREACHABLE"):
        asyncio.run(scenario())
    bench.hold.set()
    (orphan,) = bench.core._sessions
    bench.now = 9.99
    assert bench.next_job() == "SITE_BUSY"
    bench.now = 10.0
    opened = bench.next_job()
    assert list(bench.core._sessions) == [opened["session_id"]]
    assert bench.core._site_owners == {1: opened["session_id"]}
    # A late close of the lost Session cannot end the new owner.
    assert bench.direct("close_session", session_id=orphan) == "SESSION_UNKNOWN"
    assert bench.core._site_owners == {1: opened["session_id"]}


def test_expired_session_that_ran_keeps_its_site_until_its_close(bench):
    session = bench.next_job("job-a")["session_id"]
    bench.adapter.finish.clear()
    out = []
    thread = threading.Thread(target=lambda: out.append(
        bench.direct("run", session_id=session, site=1, operation="erase")))
    thread.start()
    assert bench.adapter.running.wait(5)
    bench.now = 99.0
    assert bench.next_job() == "SITE_BUSY"
    bench.adapter.finish.set()
    thread.join(5)
    assert out[0]["result"] == "PASS"
    assert bench.next_job() == "SITE_BUSY"
    assert bench.direct("close_session", session_id=session)["closed"] is True
    assert isinstance(bench.next_job(), dict)


def test_expired_session_is_not_given_back_while_its_site_is_in_use(bench):
    bench.next_job("job-a")
    bench.now = 99.0
    with bench.core._site_locks[1]:
        assert bench.next_job() == "SITE_BUSY"
    assert isinstance(bench.next_job(), dict)


def test_sealed_site_and_other_sites_stay_as_they_are(bench):
    bench.next_job("job-a")
    other = bench.direct("open_job_session", job_id="job-c", sites=[2], max_runtime_s=10)
    bench.now = 99.0
    assert isinstance(bench.next_job(), dict)
    assert other["session_id"] in bench.core._sessions  # only the requested Site
    bench.now = 200.0
    bench.core._sealed.add(1)
    assert bench.next_job() == "SITE_SEALED"


def test_expired_package_session_is_left_to_its_launcher(bench):
    package = bench.direct("open_session", job_id="job-p", sites=[1], max_runtime_s=10,
                           pgid=4242, uid=1000)
    bench.now = 99.0
    assert bench.next_job() == "SITE_BUSY"
    assert bench.direct("close_session", session_id=package["session_id"])["closed"] is True
