"""POLL-01: the Manager observes a PPU through ``/api/node`` without hashing Bundles.

Real Runtime, Gateway, Active Set resolver, ``FleetAggregator`` and Job lane.
Host-only: fake OpenOCD process edges, no PPU, FPGA or DUT.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace

import pytest

from plasma_core.job_logging import OutputManager
from plasma_manager.client import PPUTransportError
from plasma_manager.config import ManagerConfig, PPURegistryEntry
from plasma_manager.fleet import FleetAggregator
from plasma_manager.observation import FleetObservationStore
from plasma_manager.programming import BundleProgrammingWorkflow, _OutcomeUnknown, _Run
from plasma_opf import bundle_v3

from .test_c3_rest_flash_cycle import run, short_tmp
from .test_ofe1b_resource_reuse_job_image import FW_A, FW_B, c3_route, job_body, route_stack, submit
from .test_pal01_p1_p2a import _count_verifications, _writable

ENDPOINT = "http://ppu"


class Client:
    """Manager HTTP surface over the in-process Gateway, for worker threads."""

    def __init__(self, stack, *, old_ppu=False):
        self.endpoint, self.stack, self.old_ppu = ENDPOINT, stack, old_ppu
        self.loop, self.paths = asyncio.get_running_loop(), []

    def get(self, path):
        self.paths.append(path)
        status, body = asyncio.run_coroutine_threadsafe(
            self.stack.api("GET", path), self.loop).result(20)
        if path == "/api/node" and self.old_ppu:
            body.pop("sites", None)
        return status, body

    def liveness(self):
        return self.get("/api/health/live")

    def readiness(self):
        return self.get("/api/health/ready")

    def node(self):
        return self.get("/api/node")

    def status(self):
        return self.get("/api/status")

    def relay(self, _method, path, **_kw):
        status, body = self.get(path)
        return status, {}, json.dumps(body).encode()


def fleet_for(client, **config):
    return FleetAggregator(
        ManagerConfig(ppus=(PPURegistryEntry(endpoint=ENDPOINT),), **config), lambda *_a: client)


def lane(fleet, *, deadline=20.0):
    workflow = object.__new__(BundleProgrammingWorkflow)
    workflow.status_observer, workflow._lock, workflow._runs = fleet, threading.RLock(), {}
    workflow.monotonic, workflow.job_deadline_s = time.monotonic, deadline
    workflow.job_poll_interval_s, workflow.request_timeout_s = 0.02, 5.0
    return workflow


async def poll_round(fleet):
    [item] = (await asyncio.to_thread(fleet.fleet_snapshot))["ppus"]
    assert item["errors"] == []
    return item


async def post(stack, firmware):
    body = await stack.reserved(job_body(bundle_v3.resource_set_descriptor(c3_route()), firmware))
    status, received = await stack.api("POST", "/api/jobs", body)
    assert status == 202, received
    return received["job"]["job_id"]


async def finish(stack, job_id):
    for _ in range(500):
        if stack.manager.registry.get(job_id).state.terminal:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("Job not terminal")


@pytest.mark.parametrize("old_ppu", [False, True])
def test_a_round_reads_the_same_sites_and_only_an_old_ppu_is_hashed(monkeypatch, old_ppu):
    async def scenario():
        with short_tmp() as folder:
            stack, _built = route_stack(folder)
            async with stack:
                _, full = await stack.api("GET", "/api/status")
                calls = _count_verifications(stack, monkeypatch)
                client = Client(stack, old_ppu=old_ppu)
                fleet = fleet_for(client)
                for _ in range(3):  # the first round included
                    item = await poll_round(fleet)
                assert (len(calls) > 0) is old_ppu
                assert ("/api/status" in client.paths) is old_ppu
                assert item["ppu"]["active_resources"] == {"state": "NOT_OBSERVED"}
                proven = [row.pop("execution_capabilities") for row in item["sites"]]
                assert old_ppu or proven == [None] * len(proven)
                for row in full["sites"]:
                    row.pop("execution_capabilities")
                assert item["sites"] == full["sites"]
    run(scenario())


def test_a_short_job_of_another_client_between_two_rounds_is_shown():
    async def scenario():
        with short_tmp() as folder:
            stack, _built = route_stack(folder)
            async with stack:
                fleet = fleet_for(Client(stack))
                before = await poll_round(fleet)
                for firmware in (FW_A, FW_B):
                    status, job = await submit(stack, job_body(
                        bundle_v3.resource_set_descriptor(c3_route()), firmware))
                    assert status == 202 and job["state"] == "success"
                    after = await poll_round(fleet)
                    # Ownership looks as it did before: only the row tells.
                    assert after["ppu"]["execution"] == before["ppu"]["execution"]
                    [row] = [row for row in after["sites"] if row["site_id"] == 2]
                    assert row["latest_job"]["job_id"] == job["job_id"]
                    assert row["latest_job"]["state"] == "success" and row["state"] == "idle"
    run(scenario())


@pytest.mark.parametrize("receipt", ["durable", "late", "missing", "state_only", "corrupt"])
def test_a_finished_job_keeps_its_verdict_whatever_its_receipt_is(monkeypatch, receipt):
    async def scenario():
        with short_tmp() as folder:
            stack, _built = route_stack(folder)
            async with stack:
                loop, write = asyncio.get_running_loop(), OutputManager.write_terminal

                def faulty(output, state, result):
                    if receipt == "late":
                        loop.call_later(1.0, write, output, state, result)
                    elif receipt == "state_only":
                        output.write_state(result.job_id, state)
                    elif receipt != "missing":
                        write(output, state, result)
                    if receipt == "corrupt":
                        _writable(output.job_directory(result.job_id) / "result.json"
                                  ).write_bytes(b"\xff\x00\xfe")

                monkeypatch.setattr(OutputManager, "write_terminal", faulty)
                client = Client(stack)
                fleet = fleet_for(client)
                await poll_round(fleet)
                workflow = lane(fleet)
                job_id = await post(stack, FW_A)
                await finish(stack, job_id)
                calls = _count_verifications(stack, monkeypatch)
                polling = asyncio.create_task(asyncio.to_thread(
                    workflow._poll_job, SimpleNamespace(site=2), client, job_id))
                await asyncio.sleep(0.05)  # admission precedes the observation
                await poll_round(fleet)
                job = await polling
                assert job["job_id"] == job_id and job["state"] == "success"
                memory = stack.manager.registry.get(job_id).verification_snapshot()
                assert job["result"] == memory["result"]
                # Only an unreadable Receipt costs one full Status.
                assert ("/api/status" in client.paths) is (receipt != "durable")
                assert (len(calls) > 0) is (receipt != "durable")
                if receipt == "late":
                    await asyncio.sleep(1.1)
    run(scenario())


def test_without_receipt_and_without_memory_the_job_is_unknown_never_pass(monkeypatch):
    async def scenario():
        with short_tmp() as folder:
            stack, _built = route_stack(folder)
            async with stack:
                monkeypatch.setattr(OutputManager, "write_terminal", lambda *_a: None)
                client = Client(stack)
                fleet = fleet_for(client)
                await poll_round(fleet)
                job_id = await post(stack, FW_A)
                await finish(stack, job_id)
                stack.manager.registry.discard(job_id)
                polling = asyncio.create_task(asyncio.to_thread(
                    lane(fleet)._poll_job, SimpleNamespace(site=2), client, job_id))
                await asyncio.sleep(0.05)
                await poll_round(fleet)
                with pytest.raises(_OutcomeUnknown, match="JOB_STATUS_UNKNOWN_DO_NOT_RESUBMIT"):
                    await polling
                assert "/api/status" in client.paths  # both sources were really asked
    run(scenario())


# ------------------------------------------------ transport faults, no Runtime
JOB = "accepted-job"


def node(state):
    return {"ok": True, "node_role": "ppu", "ppu": {},
            "sites": [{"site_id": 2, "latest_job": {"job_id": JOB, "state": state}}]}


@pytest.mark.parametrize("failures", [1, None])
def test_a_lost_terminal_read_is_retried_and_only_a_lasting_loss_is_unknown(failures):
    fleet = FleetAggregator(ManagerConfig(poll_interval_s=0.2, request_timeout_s=0.2))
    full = {"terminal_evidence": [{"job_id": JOB, "state": "success"}], "sites": []}
    reads, stop = [], threading.Event()

    def relay(_method, path, **_kw):
        if path == "/api/status":
            reads.append(1)
            if failures is not None and len(reads) > failures:
                return 200, {}, json.dumps(full).encode()
        raise PPUTransportError("lost")

    def rounds():
        while not stop.wait(0.05):
            fleet._publish_node(ENDPOINT, node("success"), time.monotonic())

    fleet._publish_node(ENDPOINT, node("running"), time.monotonic())
    thread = threading.Thread(target=rounds)
    thread.start()
    started = time.monotonic()
    try:
        poll = lambda: lane(fleet, deadline=1.0)._poll_job(  # noqa: E731
            SimpleNamespace(site=2), SimpleNamespace(endpoint=ENDPOINT, relay=relay), JOB)
        if failures is None:
            with pytest.raises(_OutcomeUnknown, match="DO_NOT_RESUBMIT"):
                poll()
            assert 1.0 <= time.monotonic() - started < 5.0
        else:
            assert poll()["state"] == "success" and len(reads) == 2
    finally:
        stop.set()
        thread.join()


def test_a_node_read_is_never_returned_as_a_full_status():
    """A Start gate waiting for a verified Status must not get NOT_OBSERVED."""
    fleet = FleetAggregator(ManagerConfig())
    entered, release, result = threading.Event(), threading.Event(), []

    def failing():
        entered.set()
        release.wait(5)
        raise PPUTransportError("lost")

    def first():
        with pytest.raises(PPUTransportError):
            fleet.observe_status(ENDPOINT, failing)
        fleet._publish_node(ENDPOINT, node("running"), time.monotonic())

    holder = threading.Thread(target=first)
    holder.start()
    assert entered.wait(5)
    waiter = threading.Thread(target=lambda: result.append(
        fleet.observe_status(ENDPOINT, lambda: {"full": True})))
    waiter.start()
    release.set()
    holder.join(5)
    waiter.join(5)
    assert result == [{"full": True}]
    # Deterministic half: a node published while the caller already waits.
    lock, version = fleet._status_lock(ENDPOINT), fleet._status_versions[ENDPOINT]
    with lock:
        waiter = threading.Thread(target=lambda: result.append(
            fleet.observe_status(ENDPOINT, lambda: {"full": 2})))
        waiter.start()
        time.sleep(0.1)
        fleet._status_recent[ENDPOINT] = node("running")
        fleet._status_versions[ENDPOINT] = version + 1
    waiter.join(5)
    assert result[-1] == {"full": 2}


def test_an_older_node_read_never_replaces_a_newer_status():
    fleet = FleetAggregator(ManagerConfig())
    before = time.monotonic()
    fleet.observe_status(ENDPOINT, lambda: {"full": True})
    fleet._publish_node(ENDPOINT, node("running"), before)
    assert fleet.latest_status(ENDPOINT) == (1, {"full": True})


@pytest.mark.parametrize("read", ["complete", "incomplete", "other_job"])
def test_one_receipt_read_ends_the_job_and_is_its_evidence(tmp_path, read):
    """D2: the exact Receipt is read once; what does not match is read again."""
    async def scenario():
        with short_tmp() as folder:
            stack, _built = route_stack(folder)
            async with stack:
                client = Client(stack)
                fleet = fleet_for(client)
                await poll_round(fleet)
                workflow = lane(fleet)
                workflow.journal_path = workflow.production_log = tmp_path  # durable storage
                run_ = _Run("run-1", "ppu", 2, {})
                job_id = await post(stack, FW_A)
                await finish(stack, job_id)
                polling = asyncio.create_task(asyncio.to_thread(
                    workflow._poll_job, run_, client, job_id))
                await asyncio.sleep(0.05)
                await poll_round(fleet)
                job = await polling
                receipt = {"job_id": job_id, "job_state": job["state"], "ppu_id": "p",
                           "observed_job_binding_sha256": job["job_binding"]["job_binding_sha256"]}
                if read == "incomplete":
                    run_.exact_receipt = {k: v for k, v in job.items() if k != "stage_events"}
                elif read == "other_job":
                    run_.exact_receipt = {**job, "job_id": "another"}
                line = await asyncio.to_thread(
                    workflow._evidence_event, run_, client, receipt, "PASS")
                gets = [path for path in client.paths if path.endswith("/receipt")]
                assert len(gets) == 1
                if read != "complete":  # never evidence, so never an ACK
                    assert line is None
                    run_.exact_receipt = None  # as _verify leaves it for the ACK path
                    line = await asyncio.to_thread(
                        workflow._evidence_event, run_, client, receipt, "PASS")
                _, stored = await stack.api("GET", f"/api/jobs/{job_id}/receipt")
                assert line["data"]["evidence"]["job"] == stored["job"]
    run(scenario())


def test_rounds_of_a_held_ppu_write_the_observation_once(monkeypatch):
    """O1 on the real payload: a running Reservation TTL is not new content."""
    async def scenario():
        with short_tmp() as folder:
            stack, _built = route_stack(folder)
            async with stack:
                writes = []
                memory = SimpleNamespace(mode="sqlite", load=dict, replace=writes.append)
                store = FleetObservationStore(fleet_for(Client(stack)), memory)
                await stack.reserved(job_body(bundle_v3.resource_set_descriptor(c3_route()), FW_A))
                ttl = []
                for _ in range(3):
                    [item] = (await asyncio.to_thread(store.fleet_snapshot))["ppus"]
                    ttl.append(item["ppu"]["resource_reservation"]["ttl_remaining_s"])
                    await asyncio.sleep(0.02)
                assert ttl[0] > ttl[1] > ttl[2]  # shown live
                assert len(writes) == 1
                job_id = await post(stack, FW_A)  # new content is still written
                await finish(stack, job_id)
                await asyncio.to_thread(store.fleet_snapshot)
                assert len(writes) == 2
    run(scenario())
