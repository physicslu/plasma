"""#2107: the PPU tells the Manager what it proved about a Job it refused itself.

Real SiteManager, SiteWorker, Site Worker core and Manager judgment; OpenOCD is
simulated. A Job that ended before the Runtime asked for a Session is BLOCKED
with its real reason. Every other end keeps SAFE_OFF_NOT_VERIFIED.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from plasma_core.errors import ErrorCode, PlasmaError
from plasma_interfaces.site_worker_c3 import SiteWorkerRefused
from plasma_manager.programming_batch import terminal_evidence

from . import test_c3_rest_flash_cycle as c3
from .test_bundle_programming_workflow import (
    ALIAS, CONFIRM_TOKEN, FakeGateway, ops_body, ops_workflow,
)

pytestmark = c3.pytestmark


def _journal(stack, **change):
    path = stack.adapter.journal
    path.write_text(json.dumps({**json.loads(path.read_text()), **change}))


def _worker(stack, op, *, after=None):
    """The Worker does not answer ``op``, or ``after`` runs behind its answer."""
    client = stack.manager.interfaces[2]._site_worker
    call, wait = client.call, client.wait

    def lost():
        client.session_requested = client.session_requested or op != "status"
        raise SiteWorkerRefused("SITE_WORKER_UNREACHABLE:TimeoutError")

    def called(name, **fields):
        if name == op and after is None:
            lost()
        answer = call(name, **fields)
        if name == op:
            after()
        return answer

    async def waited(name, **fields):
        return lost() if name == op and after is None else await wait(name, **fields)
    client.call, client.wait = called, waited


def _executor(stack, change):
    interface = stack.manager.interfaces[2]
    real = interface.opf_flash_executor

    async def execute(*args, **kwargs):
        return await change(real, *args, **kwargs)
    interface.opf_flash_executor = execute


def _guard(stack):
    def refuse(*_args):
        raise RuntimeError("changed")
    stack.manager._guard_reserved_fpga_identity = refuse


def _late(stack):
    async def late(real, *args, **kwargs):
        return await real(*args, **{**kwargs, "job_deadline_monotonic": 1.0})
    _executor(stack, late)


def _shutdown_fails(stack):
    _journal(stack, status="UNKNOWN")

    async def fail():
        raise PlasmaError(ErrorCode.INTERFACE_FAILURE, "interface safe shutdown failed")
    stack.manager.interfaces[2].safe_shutdown = fail


def _binary(stack):
    (Path(stack.opf["engine_data"]["openocd_root"]) / "bin/openocd").write_bytes(b"tampered")


BEFORE_SESSION = {
    "FPGA identity": (lambda s: _journal(s, status="UNKNOWN"), "OPF_FPGA_IDENTITY_UNVERIFIED"),
    "Engine file": (_binary, "OPENOCD_SHA256_MISMATCH"),
    "not wired": (lambda s: setattr(s.manager.interfaces[2], "opf_flash_executor", None),
                  "OPF_RUNTIME_NOT_WIRED"),
    "Worker status": (lambda s: _worker(s, "status"), "SITE_WORKER_UNREACHABLE"),
    "FPGA guard": (_guard, "RESERVED_FPGA_IDENTITY_REFUSED"),
    "deadline": (_late, "JOB_DEADLINE_EXPIRED"),
}
UNPROVEN = {
    "sealed": lambda s: s.core._sealed.add(2),
    "other owner": lambda s: s.adapter._record(2).touch(),
    "no lease": lambda s: setattr(s.core, "lease_verifier", lambda *_: False),
    "FPGA changed after the status": lambda s: _worker(
        s, "status", after=lambda: _journal(s, session_id="changed")),
    "open unanswered": lambda s: _worker(s, "open_job_session"),
    "close unanswered": lambda s: _worker(s, "close_session"),
    "safe shutdown failed": _shutdown_fails,
}


def _ppu(inject, **options):
    """(Job of the PPU, its own release proof) for a Job that ``inject`` spoils."""
    seen = {}

    async def scenario():
        with c3.short_tmp() as directory:
            async with c3.Stack(Path(directory), **options) as stack:
                inject(stack)
                job_id, job = await stack.flash(b"REFUSED")
                seen.update(job=job, touched=bool(stack.sim.argvs),
                            proven=stack.manager._job_safe_off_proven(job_id))
    c3.run(scenario())
    return seen


def _manager(tmp_path, monkeypatch, job):
    """The Manager's Run for exactly that PPU error; only the Job ID is the fake PPU's."""
    def error(self, post, kind, binding):
        mine = json.loads(json.dumps(job["result"]["error"]).replace(job["job_id"], self._job_id()))
        return {**mine, "site_id": post.get("site_id", 2)}
    monkeypatch.setattr(FakeGateway, "_refusal_error", error)
    workflow, _c, gateway = ops_workflow(tmp_path, job_final=job["state"], worker_refusal="denied")
    plan = workflow.plan(ALIAS, ops_body(["erase", "program", "verify"]))["plan"]
    run = workflow.start(ALIAS, {"plan_id": plan["plan_id"], "confirm": CONFIRM_TOKEN})["run"]
    run = workflow.run_status(ALIAS, run["run_id"])["run"]
    assert len(gateway.posts) == 1  # never sent again
    return run


@pytest.mark.parametrize("case", BEFORE_SESSION)
def test_a_refusal_before_the_session_shows_its_reason(tmp_path, monkeypatch, case):
    inject, code = BEFORE_SESSION[case]
    seen = _ppu(inject)
    assert seen["proven"] and not seen["touched"]
    run = _manager(tmp_path, monkeypatch, seen["job"])
    assert (run["outcome"], run["reason"]) == ("BLOCKED", "SITE_DENIED_BEFORE_HARDWARE")
    receipt = run["receipt"]
    assert (receipt["safe_off"], receipt["safe_off_state"]) == (None, "NOT_TOUCHED")
    assert code in receipt["site_safety"]["code"]
    assert terminal_evidence(run) == (True, "TERMINAL_HARDWARE_NOT_TOUCHED")


@pytest.mark.parametrize("case", UNPROVEN)
def test_every_other_end_stays_unverified(tmp_path, monkeypatch, case):
    seen = _ppu(UNPROVEN[case])
    assert seen["job"]["result"]["error"]["context"].get("site_worker_stage") != "before_session"
    run = _manager(tmp_path, monkeypatch, seen["job"])
    assert (run["outcome"], run["reason"]) == ("FAIL", "SAFE_OFF_NOT_VERIFIED")
    assert terminal_evidence(run) == (False, "SAFE_OFF_NOT_VERIFIED")


@pytest.mark.parametrize("how", ["cancel", "timeout"])
def test_a_cancel_or_time_limit_before_the_session_gives_no_statement(how):
    """Something of the attempt may still run, so the Runtime proves nothing."""
    async def scenario():
        with c3.short_tmp() as directory:
            async with c3.Stack(Path(directory)) as stack:
                started = asyncio.Event()

                async def stuck(_real, *_args, **_kwargs):
                    started.set()
                    await asyncio.sleep(60)
                _executor(stack, stuck)
                task = asyncio.create_task(
                    stack.flash(b"STUCK", **({"timeout_s": 0.3} if how == "timeout" else {})))
                await asyncio.wait_for(started.wait(), 10)
                if how == "cancel":
                    job_id, = stack.manager.execution_lease_snapshot()["job_ids"]
                    stack.manager.cancel(job_id)
                job_id, job = await task
                assert job["state"] == ("cancelled" if how == "cancel" else "timeout")
                assert "site_worker_safety" not in job["result"]["error"]["context"]
                assert not stack.manager._job_safe_off_proven(job_id)
    c3.run(scenario())


def test_a_second_attempt_gives_no_statement():
    """Controller Jobs have one attempt; the Runtime itself can do more."""
    async def scenario():
        with c3.short_tmp() as directory:
            async with c3.Stack(Path(directory)) as stack:
                async def refuse(_real, *_args, **_kwargs):
                    job_id, = stack.manager.execution_lease_snapshot()["job_ids"]
                    stack.manager.registry.get(job_id).request.max_retries = 1
                    raise PlasmaError(ErrorCode.INTERFACE_FAILURE, "BUSY", recoverable=True)
                _executor(stack, refuse)
                _job_id, job = await stack.flash(b"TWICE")
                assert job["result"]["attempts"] == 2
                assert "site_worker_safety" not in job["result"]["error"]["context"]
    c3.run(scenario())
