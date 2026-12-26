"""#1930: a running Job waits for the Site Worker on the event loop, so it holds no thread
of the shared pool that a cancel, STATUS or a Reservation renewal needs."""
import asyncio
import gc
import json
import os
import socket
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from plasma_core.errors import ErrorCode, PlasmaError
from plasma_interfaces.site_worker_c3 import (
    PROTOCOL, SiteWorkerControlClient, SiteWorkerRefused, run_job_operations)

from .test_c3_rest_flash_cycle import short_tmp

A, L = 0x08000000, 1024
PASS = {"result": "PASS", "safe_off": True, "operations": ["erase"],
        "finalization": {"requested": "NO_RESET", "execution": "NOT_REQUESTED"},
        "steps": {"erase": {"erase_address": A, "erase_length": L,
                            "blank_verified": True, "bytes_verified": L}}}


class Worker:
    """A Site Worker stand-in on a real Unix socket, one thread per connection as the real one.
    ``run`` answers when its Job may end or its Session is closed."""

    def __init__(self, folder):
        self.path = os.path.join(folder, "w.sock")
        self.ops, self.events, self.finish = [], [], threading.Event()
        self.closed, self.hold_close, self.raw = {}, threading.Event(), {}
        self.hold_close.set()
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.bind(self.path)
        self.sock.listen(16)
        self.threads = [threading.Thread(target=self._accept)]
        self.threads[0].start()

    def _accept(self):
        while True:
            conn, _ = self.sock.accept()
            data = conn.makefile("rb").readline()
            if data == b"stop\n":
                return conn.close()
            self.threads.append(threading.Thread(target=self._one, args=(conn, json.loads(data))))
            self.threads[-1].start()

    def _one(self, conn, request):
        op, session = request["op"], request.get("session_id")
        assert request["protocol"] == PROTOCOL
        self.ops.append((op, session))
        with conn:
            try:
                if op in self.raw:
                    reply = self.raw[op]
                    if reply is None:  # never answers
                        self.finish.wait(10)
                        return
                    return conn.sendall(reply)
                reply = {"ok": True, "result": {"address": A, "length": L, "operation": "erase"}}
                if op == "run":
                    for event in self.events:
                        conn.sendall((json.dumps({"stage_event": event}) + "\n").encode())
                    while not self.finish.is_set() and not self._closed(session).wait(0.005):
                        pass
                    reply = ({"ok": False, "error": "SESSION_CLOSED"}
                             if self._closed(session).is_set() else {"ok": True, "result": PASS})
                elif op == "close_session":
                    self._closed(session).set()
                    self.hold_close.wait(10)
                    reply = {"ok": True, "result": {"closed": True, "sealed_sites": []}}
                conn.sendall((json.dumps(reply) + "\n").encode())
            except OSError:
                pass  # the client went away, as in ppu_site_worker

    def _closed(self, session):
        return self.closed.setdefault(session, threading.Event())

    def stop(self):
        self.finish.set()
        self.hold_close.set()
        with socket.socket(socket.AF_UNIX) as sock:
            sock.connect(self.path)
            sock.sendall(b"stop\n")
            self.threads[0].join(10)
        for thread in self.threads:
            thread.join(10)
            assert not thread.is_alive()
        self.sock.close()


@pytest.fixture
def worker():
    with short_tmp() as folder:
        item = Worker(folder)
        try:
            yield item
        finally:
            item.stop()


def job(worker, name="job-1", **fields):
    return run_job_operations(
        SiteWorkerControlClient(worker.path, timeout_s=5), operation="programming",
        operations=("erase",), job_id=name, site_id=1, icpn="part", image=None,
        image_root=os.path.dirname(worker.path), max_runtime_s=30,
        session_factory=lambda: {"session_id": name, "stage_events": True},
        address=A, length=L, **fields)


def drive(worker, scenario):
    """Run it; if it fails, let the stand-in answer so that no thread is waited for."""
    async def guarded():
        try:
            return await scenario()
        finally:
            worker.finish.set()
            worker.hold_close.set()

    return asyncio.run(guarded())


async def seen(worker, op, count=1):
    async with asyncio.timeout(5):
        while sum(name == op for name, _ in worker.ops) < count:
            await asyncio.sleep(0.002)


@pytest.mark.parametrize("sites", [1, 2, 4, 6, 8])
def test_running_jobs_hold_no_pool_thread_and_a_cancel_needs_none(worker, sites):
    async def scenario():
        pool = ThreadPoolExecutor(2)
        asyncio.get_running_loop().set_default_executor(pool)
        jobs = [asyncio.create_task(job(worker, f"job-{n}")) for n in range(sites)]
        await seen(worker, "run", sites)
        # What STATUS and a renewal do while all these Jobs run.
        await asyncio.wait_for(asyncio.to_thread(lambda: None), 2)
        # Storage now stalls in every thread; a cancel is still sent and confirmed.
        stalled = threading.Event()
        blocked = [asyncio.create_task(asyncio.to_thread(stalled.wait, 10)) for _ in range(2)]
        try:
            await asyncio.sleep(0)
            jobs[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(jobs[0], 2)
            assert ("close_session", "job-0") in worker.ops
            assert not any(item.done() for item in jobs[1:])
            worker.finish.set()  # the other Jobs end and close without a thread too
            results = await asyncio.wait_for(asyncio.gather(*jobs[1:]), 2)
        finally:
            stalled.set()
        assert all(result["result"] == "PASS" for result in results)
        await asyncio.gather(*blocked)
        assert asyncio.all_tasks() == {asyncio.current_task()}
        return sorted(session for op, session in worker.ops if op == "close_session")

    before = len(os.listdir("/proc/self/fd"))
    assert drive(worker, scenario) == [f"job-{n}" for n in range(sites)]
    for thread in worker.threads[1:]:
        thread.join(5)
    gc.collect()
    assert len(os.listdir("/proc/self/fd")) <= before


def test_a_cancelled_job_ends_only_after_the_confirmed_close(worker):
    async def scenario():
        worker.hold_close.clear()
        task = asyncio.create_task(job(worker))
        await seen(worker, "run")
        task.cancel()
        await seen(worker, "close_session")
        await asyncio.sleep(0.05)
        assert not task.done()
        worker.hold_close.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    drive(worker, scenario)


def test_an_unconfirmed_close_after_a_cancel_is_an_unknown_outcome(worker):
    worker.raw["close_session"] = b'{"ok": true, "result": {"closed": true, "sealed_sites": [1]}}\n'

    async def scenario():
        task = asyncio.create_task(job(worker))
        await seen(worker, "run")
        task.cancel()
        with pytest.raises(PlasmaError) as caught:
            await task
        return caught.value

    error = drive(worker, scenario)
    assert error.context["outcome_unknown"] is True and error.context["site_worker_stage"] == "close"


def test_a_second_cancel_does_not_stop_the_close(worker):
    async def scenario():
        worker.hold_close.clear()
        task = asyncio.create_task(job(worker))
        await seen(worker, "run")
        task.cancel()
        await seen(worker, "close_session")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        del task
        gc.collect()
        closing = asyncio.all_tasks() - {asyncio.current_task()}
        assert len(closing) == 1  # still waits for the confirmation
        worker.hold_close.set()
        assert (await closing.pop())["closed"] is True

    drive(worker, scenario)


def test_a_job_that_ended_before_the_cancel_keeps_its_pass(worker):
    async def scenario():
        worker.finish.set()
        task = asyncio.create_task(job(worker))
        result = await task
        assert task.cancel() is False
        return result

    assert drive(worker, scenario)["result"] == "PASS"


@pytest.mark.parametrize("reply", [
    b"", b'{"ok": true, "result": {', b"not json\n", b"\xff\n", b"[]\n", b"null\n", b"{}\n",
    b'{"ok": true}\n', b'{"ok": true, "result": []}\n',
    b'{"ok": false, "error": "OPERATION_FAILED_SAFE:X", "safety": {"safe_off": true}}\n',
    b'{"ok": true, "result": {"a": 1}}\n', None, "unreachable"])
def test_every_reply_means_the_same_as_in_the_blocking_call(worker, reply):
    if reply != "unreachable":
        worker.raw["run"] = reply
    path = worker.path + ("x" if reply == "unreachable" else "")

    def outcome(ask):
        client = SiteWorkerControlClient(path, timeout_s=0.3)
        try:
            return ask(client), client.session_requested
        except SiteWorkerRefused as exc:
            return exc.code, exc.safety, client.session_requested

    blocking = outcome(lambda client: client.call("run", session_id="s"))
    assert outcome(lambda client: asyncio.run(client.wait("run", session_id="s"))) == blocking
    assert blocking[-1] is True


@pytest.mark.parametrize("op", ["run", "close_session"])
@pytest.mark.parametrize("reply", [b"", b"not json\n", b'{"ok": false, "error": "X"}\n'])
def test_a_broken_answer_never_passes(worker, op, reply):
    worker.raw[op] = reply
    worker.finish.set()
    with pytest.raises(PlasmaError) as caught:
        asyncio.run(job(worker))
    assert caught.value.code in (ErrorCode.INTERFACE_FAILURE, ErrorCode.INTERFACE_NOT_CONFIGURED)
    assert ("close_session", "job-1") in worker.ops
    if op == "close_session":
        assert caught.value.context["outcome_unknown"] is True


def test_stage_events_keep_order_and_identity_and_never_change_the_result(worker):
    def event(sequence, state, **changed):
        return {"job_id": "job-1", "site_id": 1, "session_id": "job-1", "sequence": sequence,
                "stage": "erase", "state": state, **changed}

    worker.events = [event(1, "started", session_id="other"), event(2, "started"),
                     event(1, "started"), event(1, "started"), "text", event(2, "completed")]
    worker.finish.set()
    got = []

    async def observe(stage, state, fields):
        await asyncio.sleep(0.01)
        got.append((stage, state, fields["sequence"]))
        raise RuntimeError("an observer that fails")

    assert asyncio.run(job(worker, stage_event=observe))["result"] == "PASS"
    assert got == [("erase", "started", 1), ("erase", "completed", 2)]


def test_a_large_read_arrives_in_one_line(worker):
    worker.raw["run"] = json.dumps(
        {"ok": True, "result": {"data_base64": "A" * (6 << 20)}}).encode() + b"\n"
    result = asyncio.run(SiteWorkerControlClient(worker.path, timeout_s=5).wait("run"))
    assert len(result["data_base64"]) == 6 << 20
