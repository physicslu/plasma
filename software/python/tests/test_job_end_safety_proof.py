"""#1956 PR B: what the Site Worker proved reaches the Job result and the next Batch.

* A cancelled or timed-out Job carries the Worker's statement about its own
  Session; the Job stays cancelled / timeout, its Run stays FAIL, never retried.
* An unacknowledged OUTCOME_UNKNOWN blocks its own Site, not the whole PPU,
  once the PPU granted another Batch a new Reservation.

Simulated OpenOCD and fake PPUs only; never touches Z2, FPGA or a DUT.
"""
from __future__ import annotations

import asyncio
import copy
import threading
import time

import pytest

from plasma_interfaces.openocd import OpenOCDInterface
from plasma_manager import programming
from plasma_manager.programming_batch import retry_eligibility, terminal_evidence
from plasma_opf.site_safety import closed_session_context, site_safety_class

from . import test_c3_rest_flash_cycle as c3
from .test_acknowledged_unknown_batches import ACK, UNRESOLVED, unknown
from .test_bundle_programming_workflow import ALIAS, CONFIRM_TOKEN, ops_body, ops_workflow
from .test_c3_programming_operations import FW_A, PROFILE, ops_body as c3_body, ops_stack, route_wire
from .test_mock_fleet_lifecycle import OWN, Fixture
from .test_programming_batch_lanes import one
from .test_programming_batch_targets import fpga_switch, rig, with_start
from .test_runtime_job_context import context as runtime_context
from .test_site_safety_evidence import JOB, _context

worker = c3.worker
WHO = dict(job_id=JOB, site_id=2, operation="programming")
SAFE, UNTOUCHED = "FAILED_SAFE_OFF_VERIFIED", "PRE_HARDWARE_DENIED"


# ------------------------------------------------- the close reply

@pytest.mark.parametrize("kind", [SAFE, UNTOUCHED])
def test_the_close_reply_is_judged_by_the_shared_judgment(kind):
    statement = _context(kind)["site_worker_safety"]
    context = closed_session_context({"closed": True, "safety": [statement]}, **WHO)
    assert site_safety_class(context, **WHO) == kind
    for change in ({"job_id": "job-other"}, {"site": 1}, {"operation": "read"}, {"stage": "open"},
                   {"schema": "v0"}, {"class": "SAFE"}, {"class": ["x"]}, {"safe_off": 1}, {"code": ""},
                   {"hardware_touched": None}):
        assert closed_session_context({"safety": [{**statement, **change}]}, **WHO) == {}, change


@pytest.mark.parametrize("closed", [
    None, {}, {"closed": True, "sealed_sites": []},  # an older Worker
    {"safety": None}, {"safety": {}}, {"safety": "safe"}, {"safety": [None, "x", 1, {}]}])
def test_a_close_reply_without_a_statement_proves_nothing(closed):
    assert closed_session_context(closed, **WHO) == {}


class Adapter:
    """Ends when the Session is closed, as the ABI-5 adapter after a cancel."""
    name, supported_sites, operations = "mock-swd", frozenset({1, 2}), frozenset({"programming"})

    def __init__(self, end):
        self.end, self.started = end, threading.Event()

    def identity(self):
        return {"image": "a"}

    def startup_sealed_sites(self):
        return set()

    def run(self, site, operation, *, cancel, **_kwargs):
        self.started.set()
        assert cancel.wait(10)
        if isinstance(self.end, Exception):
            raise self.end
        return self.end


@pytest.mark.parametrize("end, expected", [
    (worker.TransportFailed("CANCELLED"), (SAFE, "CANCELLED")),
    (worker.TransportDenied("CANCELLED"), (UNTOUCHED, "CANCELLED")),
    ({"result": "FAIL", "safe_off": True}, (SAFE, "SESSION_CLOSED")),
    ({"result": "FAIL", "safe_off": False}, None),
    (worker.TransportUnknown("SAFE_OFF_NOT_VERIFIED"), None),
    (RuntimeError("x"), None),
    ("not started", (UNTOUCHED, "SESSION_CLOSED")),
    ("marker not cleared", None),
    ("marker not written", None),
], ids=lambda value: None)
def test_the_worker_states_at_the_close_only_what_it_proved(tmp_path, monkeypatch, end, expected):
    started = end != "not started"
    if end == "marker not cleared":
        end = worker.TransportFailed("CANCELLED")
        monkeypatch.setattr(worker.SiteWorkerCore, "_clear_operation_guard",
                            lambda self, site, session: self._seal(site, "X", session))
    if end == "marker not written":
        def not_durable(self, site, _session):
            adapter.started.set()
            self._seal(site, "OPERATION_GUARD_NOT_DURABLE")
            raise worker.SiteWorkerDenied("OPERATION_GUARD_NOT_DURABLE")
        monkeypatch.setattr(worker.SiteWorkerCore, "_begin_operation_guard", not_durable)
    adapter = Adapter(end)
    (tmp_path / "seals").mkdir()
    route = route_wire(["erase"])
    core = worker.SiteWorkerCore(
        adapter, runtime_pid=lambda: 77, lease_verifier=lambda *_: True,
        seal_dir=tmp_path / "seals", image_root=tmp_path)

    def ask(op, **fields):
        return core.handle({"protocol": worker.PROTOCOL, "op": op, **fields}, (77, 0, 0), "control")
    opened = ask("open_job_session", job_id=JOB, sites=[2], max_runtime_s=30, profile=PROFILE,
                 provider_route=route, deadline_monotonic=time.monotonic() + 20)
    session = opened["result"]["session_id"]
    assert ask("bind_range", session_id=session, address=0x08000000, length=1024)["ok"]
    if started:
        run = threading.Thread(target=ask, args=("run",), kwargs=dict(
            session_id=session, site=2, operation="programming"))
        run.start()
        assert adapter.started.wait(10)
    closed = ask("close_session", session_id=session)["result"]
    if started:
        run.join(10)
    assert [(s["class"], s["code"]) for s in closed["safety"]] == ([expected] if expected else [])
    context = closed_session_context(closed, **WHO)
    assert site_safety_class(context, **WHO) == (expected[0] if expected else None)


# ------------------------------------------------- the Job result

@pytest.mark.parametrize("how, state", [("cancel", "cancelled"), ("limit", "timeout")])
@pytest.mark.parametrize("old_worker", [False, True])
def test_a_job_that_ended_early_carries_its_safety_proof(how, state, old_worker):
    async def scenario():
        with c3.short_tmp() as folder:
            stack, resource = ops_stack(folder)
            async with stack:
                adapter = stack.core.adapter
                started = threading.Event()

                def run_until_closed(*_args, cancel, **_kwargs):
                    started.set()
                    assert cancel.wait(10)
                    raise worker.TransportFailed("CANCELLED")
                adapter.run = run_until_closed
                if old_worker:
                    real = stack.core.handle

                    def without_statement(request, *args, **kwargs):
                        reply = real(request, *args, **kwargs)
                        if request.get("op") == "close_session" and reply["ok"]:
                            del reply["result"]["safety"]
                        return reply
                    stack.core.handle = without_statement
                body = c3_body(resource, ["erase", "program", "verify"], FW_A)
                body["timeout_s"] = 1.0 if how == "limit" else 20.0
                status, answer = await stack.api("POST", "/api/jobs", body)
                assert status == 202, answer
                job_id = answer["job"]["job_id"]
                while not started.is_set():
                    await asyncio.sleep(0.01)
                if how == "cancel":
                    await stack.api("POST", f"/api/jobs/{job_id}/cancel", {})
                runtime = stack.manager.registry.get(job_id)
                while not runtime.state.terminal:
                    await asyncio.sleep(0.01)
                result = runtime.result
                assert result.state.value == state
                assert stack.manager._job_safe_off_proven(job_id) is not old_worker
                proof = site_safety_class(result.error.context, job_id=job_id, site_id=result.site_id,
                                          operation="programming")
                assert proof == (None if old_worker else SAFE)
    c3.run(scenario())


def test_a_retry_never_inherits_the_proof_of_the_attempt_before(tmp_path):
    # Same Job ID, Site and operation: only the new attempt's own close may prove it.
    interface = OpenOCDInterface({"site_worker_socket": str(tmp_path / "c3.sock")})
    interface.bind_runtime_job(runtime_context(attempt=1))
    interface._site_worker.closed_context = _context(SAFE)
    assert interface.closed_context
    interface.bind_runtime_job(runtime_context(attempt=2))
    assert interface.closed_context == {}


# ------------------------------------------------- the Run

def ended(tmp_path, state, mode, **change):
    workflow, _c, gateway = ops_workflow(tmp_path, job_final=state,
                                         worker_refusal={"mode": mode, **change})
    planned = workflow.plan(ALIAS, ops_body(["erase", "program", "verify"]))["plan"]
    started = workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    assert len(gateway.posts) == 1
    return workflow.run_status(ALIAS, started["run"]["run_id"])["run"]


@pytest.mark.parametrize("state", ["cancelled", "timeout"])
@pytest.mark.parametrize("mode, shown, why", [
    ("failed_safe", "VERIFIED", "TERMINAL_SAFE_OFF_VERIFIED"),
    ("denied", "NOT_TOUCHED", "TERMINAL_HARDWARE_NOT_TOUCHED")])
def test_an_ended_job_is_a_fail_with_its_proof_and_never_a_retry(tmp_path, state, mode, shown, why):
    run = ended(tmp_path, state, mode)
    assert (run["outcome"], run["reason"]) == ("FAIL", "JOB_NOT_SUCCESS")
    assert (run["receipt"]["job_state"], run["receipt"]["safe_off_state"]) == (state, shown)
    assert terminal_evidence(run) == (True, why)
    assert retry_eligibility(run) == (False, f"JOB_{state.upper()}_NOT_RETRYABLE")


@pytest.mark.parametrize("change", [
    {"safety": None}, {"safety": {"job_id": "job-other"}}, {"safety": {"safe_off": None}},
    {"context": {"outcome_unknown": True}}])
def test_an_ended_job_without_a_valid_proof_stays_unverified(tmp_path, change):
    run = ended(tmp_path, "cancelled", "failed_safe", **change)
    assert (run["outcome"], run["reason"]) == ("FAIL", "SAFE_OFF_NOT_VERIFIED")
    assert run["receipt"]["safe_off_state"] == "NOT_VERIFIED"
    assert terminal_evidence(run) == (False, "SAFE_OFF_NOT_VERIFIED")


# ------------------------------------------------- the next Batch (D2)

@pytest.mark.parametrize("site, owner, unknown_owner, blocked", [
    (2, "new", "old", False),
    (1, "new", "old", True),     # its own Site: the DUT is not dealt with
    (2, "old", "old", True),     # same Batch: the PPU proved nothing yet
    (2, None, "old", True),      # work without a Reservation
    (2, "new", None, True),      # the unknown Job had no Reservation
    (None, "new", "old", True),  # the whole PPU
])
def test_what_an_unknown_blocks(site, owner, unknown_owner, blocked):
    assert programming.unknown_blocks(1, unknown_owner, site, owner) is blocked


def units(batch):
    return {u["site_id"]: (u["outcome"], u["reason"]) for u in batch["units"]}


def test_a_new_batch_runs_on_the_other_sites_and_the_unknown_stays(tmp_path):
    h, batch, runs = unknown(tmp_path, sites=(1, 2, 3), unknown_sites=(1,))
    before = copy.deepcopy(units(batch))
    gateway = h.gateways["z2"]
    gateway.unknown.clear()
    sent = [post["site_id"] for post in gateway.posts]
    h.done.clear()
    h.start([one("z2", 1, 2, 3)])
    again = h.finish()
    assert units(again)[1] == ("BLOCKED", "ADMISSION_OUTCOME_UNKNOWN_UNRESOLVED")
    assert units(again)[2][0] == units(again)[3][0] == "PASS"
    assert [post["site_id"] for post in gateway.posts][len(sent):].count(1) == 0  # never resent
    old = h.batches.status_batch(batch["batch_id"])["batch"]
    assert units(old) == before and old["outcome"] == "OUTCOME_UNKNOWN"
    # The operator dealt with the DUT: the Site is free again.
    h.batches.acknowledge("z2", runs["z2", 1], ACK)
    h.done.clear()
    h.start([one("z2", 1)])
    assert units(h.finish())[1][0] == "PASS"


def test_a_batch_only_on_unknown_sites_touches_nothing(tmp_path):
    h, _batch, _runs = unknown(tmp_path, sites=(1, 2), unknown_sites=(1, 2))
    gateway = h.gateways["z2"]
    gateway.unknown.clear()
    sent = len(gateway.posts)
    h.done.clear()
    h.start([one("z2", 1, 2)])
    again = h.finish()
    assert set(units(again).values()) == {("BLOCKED", "ADMISSION_OUTCOME_UNKNOWN_UNRESOLVED")}
    assert len(gateway.posts) == sent


def test_an_unknown_that_only_the_batch_journal_knows_blocks_the_same(tmp_path):
    h, batch, runs = unknown(tmp_path, sites=(1, 2), unknown_sites=(1,))
    with h.workflow._lock:
        del h.workflow._runs[runs["z2", 1]]
    assert h.batches._site_block("z2", 1) == h.batches._site_block("z2", 2) == UNRESOLVED
    # Another Batch is active: only the Site of the unknown is held.
    with h.batches._lock:
        h.batches._batches["new"] = {"batch_id": "new", "outcome": None, "units": [],
                                     "targets": [{"ppu_alias": "z2", "site_ids": [1, 2]}]}
    seen = []
    h.workflow.target_block = lambda alias, site, **kw: seen.append((site, kw["execution_owner_id"]))
    assert h.batches._site_block("z2", 1) == UNRESOLVED and seen == []
    assert h.batches._site_block("z2", 2) is None and seen == [(2, "new")]


def test_an_fpga_switch_still_waits_for_the_operator(tmp_path):
    # A load reaches the pins of every Site, also of the one with the unknown DUT.
    batches, workflow, gateways, coordinators = rig(tmp_path)
    gateway, coordinator = gateways["z2"], coordinators["z2"]
    relay = gateway.relay
    gateway.reject_sites.add(3)

    def lost(method, path, **kwargs):
        answer = relay(method, path, **kwargs)
        if (method, path) == ("POST", "/api/jobs"):
            raise ConnectionError("no answer")
        return answer
    gateway.relay = lost
    batch = batches.start_batch(with_start(workflow, [one("z2", 2, 3)]))["batch"]
    batch = batches.status_batch(batch["batch_id"])["batch"]
    assert [u["outcome"] for u in batch["units"]] == ["PASS", "OUTCOME_UNKNOWN"]
    gateway.relay = relay
    fpga_switch(coordinator)
    asked = len(coordinator.fpga_calls)
    again = batches.start_batch(with_start(workflow, [one("z2", 2)]))["batch"]
    again = batches.status_batch(again["batch_id"])["batch"]
    assert units(again)[2] == ("BLOCKED", "ADMISSION_OUTCOME_UNKNOWN_UNRESOLVED")
    assert len(coordinator.fpga_calls) == asked + 1  # planned, never switched


# ------------------------------------------------- the operator

def test_a_locked_mock_names_the_ppu_and_the_reason(tmp_path):
    f = Fixture(tmp_path)
    alias = next(iter(OWN))
    row = {"observation": {"state": "current"}, "gateway_live": True}
    locked = {**row, "errors": ["x"], "ppu": {
        "operation_state": "RECOVERY", "resource_reservation": {"reason": "SAFE_OFF_NOT_PROVEN"}}}
    f.fleet._fleet_item = lambda name: locked if name == alias else row
    f.process.size = lambda: len(OWN)
    status = f.fleet.status()
    assert status["state"] == "starting" and status["ready_ppus"] == len(OWN) - 1
    assert status["error"] == f"not ready, in recovery: {alias}: SAFE_OFF_NOT_PROVEN"
    f.fleet._fleet_item = lambda name: {**row, "errors": ["x"]} if name == alias else row
    assert f.fleet.status()["error"] is None  # still starting, nothing to report
