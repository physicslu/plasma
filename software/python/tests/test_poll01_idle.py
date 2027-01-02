"""POLL-01 Phase 1: one small request per round for an IDLE PPU.

Real Runtime, Gateway, Active Set resolver, ``FleetAggregator`` and Job lane.
Host-only: fake OpenOCD process edges, no PPU, FPGA or DUT.
"""
from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
import time
import random
from types import SimpleNamespace
from urllib.error import URLError

import pytest

from plasma_core import job_logging
from plasma_core.enums import SiteState
from plasma_core.job_logging import OutputManager
from plasma_manager.client import PPUTransportError
from plasma_manager.config import ManagerConfig, PPURegistryEntry
from plasma_manager.fleet import FleetAggregator
from plasma_manager.programming import BundleProgrammingWorkflow, _OutcomeUnknown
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

    down = None
    alter = None   # rewrites one readiness answer
    alter_node = None

    def get(self, path):
        self.paths.append(path)
        status, body = asyncio.run_coroutine_threadsafe(
            self.stack.api("GET", path), self.loop).result(20)
        if self.down is not None:
            raise PPUTransportError("down") from self.down
        if path == "/api/health/ready" and self.alter is not None:
            status, body = self.alter(status, body)
        if path == "/api/node" and self.alter_node is not None:
            status, body = self.alter_node(status, body)
        if path in ("/api/health/ready", "/api/node") and self.old_ppu:
            row = body.get("ppu", body)
            row.pop("operation_state", None), row.pop("revision", None)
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



READY, FULL = ["/api/health/ready"], ["/api/node"]
#: The readiness answer that ended the IDLE rounds, then the node round.
CHANGED = READY + FULL


def release(stack):
    held = stack.manager._reservation
    stack.manager.resource_reservation("release", owner_id=held["owner_id"], token=held["token"])
    stack._reservation = None


def scenario(body, **client_options):
    async def main():
        with short_tmp() as folder:
            stack, _built = route_stack(folder)
            async with stack:
                state = Path(folder) / "operation-state.json"
                state.write_text('{"operation_state": "IDLE"}')
                stack.manager.operation_state_path = state
                client = Client(stack, **client_options)
                fleet = fleet_for(client)
                fleet.open_work = lambda _endpoint: False

                async def paths():
                    client.paths.clear()
                    [item] = (await asyncio.to_thread(fleet.fleet_snapshot))["ppus"]
                    return item, list(client.paths)
                await body(SimpleNamespace(stack=stack, state=state, client=client, fleet=fleet, round=paths))
    run(main())


def test_idle_is_one_request_without_hash_or_file_scan(monkeypatch):
    async def body(s):
        first, seen = await s.round()
        assert seen == FULL and first["operation_state"] == "IDLE"
        calls = _count_verifications(s.stack, monkeypatch)
        scans = []
        real = OutputManager.pending_evidence_ids
        monkeypatch.setattr(OutputManager, "pending_evidence_ids", lambda self: scans.append(1) or real(self))
        for _ in range(3):
            item, seen = await s.round()
            assert seen == READY and item["errors"] == [] and item["execution_ready"] is True
            assert all(site["execution_capabilities"] is None for site in item["sites"])
            assert "VERIFIED" not in json.dumps(item)
        assert calls == [] and scans == []
    scenario(body)


def test_job_start_and_end_and_a_short_job_of_another_client_are_seen():
    async def body(s):
        await s.round(); await s.round()
        job = await post(s.stack, FW_A)          # Reservation + Job
        item, seen = await s.round()
        assert seen == CHANGED and item["operation_state"] == "BUSY"
        await finish(s.stack, job)
        item, seen = await s.round()              # Reservation still held
        assert seen == FULL and item["operation_state"] == "BUSY"
        release(s.stack)       # released
        item, seen = await s.round()
        assert seen == FULL and item["operation_state"] == "IDLE"
        assert (await s.round())[1] == READY
        job = await post(s.stack, FW_B); await finish(s.stack, job)
        release(s.stack)       # began and ended between two rounds
        item, seen = await s.round()
        assert seen == CHANGED and item["operation_state"] == "IDLE"
        assert item["sites"][0]["latest_job"]["job_id"] == job
    scenario(body)


def test_a_changed_storage_state_of_an_idle_ppu_is_seen_in_the_next_round(monkeypatch):
    async def body(s):
        manager = s.stack.manager
        amounts = {"OK": 10, "LOW": 4, "FULL": 0}

        def look(state):
            def usage(_path):
                if state == "UNKNOWN":
                    raise OSError(5, "Input/output error")
                return SimpleNamespace(free=amounts[state] * 1024 ** 3)
            with monkeypatch.context() as patch:
                patch.setattr(job_logging.shutil, "disk_usage", usage)
                manager._watch_storage()

        item, _seen = await s.round()                     # like an older PPU: no field
        assert "storage_state" not in item["ppu"] and (await s.round())[1] == READY
        monkeypatch.setattr(manager.output, "evidence_acks", Path(manager.output.root) / "acks")
        for state in ("OK", "LOW", "FULL", "UNKNOWN", "OK"):
            look(state)
            item, seen = await s.round()
            assert seen == CHANGED and item["ppu"]["storage_state"] == state
            assert item["operation_state"] == "IDLE" and item["execution_ready"] and item["errors"] == []
            look(state)
            item, seen = await s.round()                  # the same state: one small request
            assert seen == READY and item["ppu"]["storage_state"] == state
    scenario(body)


@pytest.mark.parametrize("text,expected", [
    ('{"operation_state": "DEPLOYMENT"}', "DEPLOYMENT"), ('{"operation_state": "RECOVERY"}', "RECOVERY"),
    ('{"operation_state": "BOOTING"}', "BOOTING"), ("torn", "BOOTING"), (None, "BOOTING")])
def test_every_other_operation_state_is_seen_in_the_next_round(text, expected):
    async def body(s):
        await s.round(); assert (await s.round())[1] == READY
        s.state.unlink() if text is None else s.state.write_text(text)
        item, seen = await s.round()
        assert item["operation_state"] == expected and seen == CHANGED
        assert (await s.round())[1] == FULL       # never treated as IDLE
        s.state.write_text('{"operation_state": "IDLE"}')
        await s.round(); assert (await s.round())[1] == READY
    scenario(body)


def test_disconnect_reconnect_runtime_restart_and_another_device():
    async def body(s):
        await s.round(); await s.round()
        s.client.down = URLError("refused")
        item, seen = await s.round()
        assert seen == READY                      # one wait, not two
        assert item["transport_state"] == "unreachable" and item["execution_ready"] is False
        s.client.down = TimeoutError()
        assert (await s.round())[0]["execution_ready"] is False
        s.client.down = None
        assert (await s.round())[1] == FULL
        assert (await s.round())[1] == READY
        s.stack.manager._runtime_epoch = "f" * 32
        assert (await s.round())[1] == CHANGED
        assert (await s.round())[1] == READY
        s.client.down = TimeoutError()            # connected, but no answer
        item, seen = await s.round()
        assert seen == READY and item["transport_state"] == "unknown" and item["gateway_live"] is False
        s.client.down = None
        assert (await s.round())[1] == FULL
        assert (await s.round())[1] == READY
        s.stack.manager.config.ppu.id = "another-ppu"
        item, seen = await s.round()
        assert seen == CHANGED and item["ppu"]["ppu_id"] == "another-ppu"
    scenario(body)


@pytest.mark.parametrize("open_work", [None, lambda _e: True])
def test_open_or_unknown_work_is_never_idle(open_work):
    async def body(s):
        s.fleet.open_work = open_work
        for _ in range(3):
            assert (await s.round())[1] == FULL
    scenario(body)


def test_an_old_ppu_is_read_as_before():
    async def body(s):
        for _ in range(3):
            assert (await s.round())[1] == FULL
    scenario(body, old_ppu=True)


def test_a_finished_job_is_not_idle_before_its_site_is():
    async def body(s):
        site, worker = next(iter(s.stack.manager.workers.items()))
        state = lambda item: next(r["state"] for r in item["sites"] if r["site_id"] == site)  # noqa: E731
        await s.round()
        assert (await s.round())[1] == READY
        worker.state = SiteState.RUNNING   # lease already released
        item, seen = await s.round()
        assert seen == CHANGED and item["operation_state"] == "BUSY"
        assert state(item) == "running"
        worker.state = SiteState.IDLE
        item, _ = await s.round()
        assert state(item) == "idle"
        assert (await s.round())[1] == READY
    scenario(body)


def test_reused_rows_equal_a_fresh_status_through_a_random_history():
    """Every IDLE round reports exactly what a fresh full Status would report."""
    async def body(s):
        rng, reused = random.Random(20261224), 0
        for step in range(24):
            action = rng.choice(["idle", "idle", "job", "deploy", "restart", "down"])
            if action == "job":
                await finish(s.stack, await post(s.stack, rng.choice([FW_A, FW_B])))
                if rng.random() < 0.5:
                    await s.round()
                release(s.stack)
            elif action == "deploy":
                s.state.write_text('{"operation_state": "DEPLOYMENT"}')
                assert (await s.round())[0]["operation_state"] == "DEPLOYMENT"
                s.state.write_text('{"operation_state": "IDLE"}')
            elif action == "restart":
                s.stack.manager._runtime_epoch = f"{step:032x}"
            elif action == "down":
                s.client.down = URLError("refused")
                assert (await s.round())[0]["execution_ready"] is False
                s.client.down = None
            item, seen = await s.round()
            _, fresh = await s.stack.api("GET", "/api/status")
            strip = lambda rows: [{**row, "execution_capabilities": None} for row in rows]  # noqa: E731
            assert strip(item["sites"]) == strip(fresh["sites"]), (step, action)
            same = {k: v for k, v in fresh["ppu"].items() if k not in {"active_resources", "resource_reservation"}}
            assert {k: item["ppu"][k] for k in same} == same, (step, action)
            assert item["ppu"]["resource_reservation"]["state"] == fresh["ppu"]["resource_reservation"]["state"]
            reused += seen == READY
        assert reused >= 5
    scenario(body)


def test_an_unreadable_receipt_store_is_recovery_and_is_read_in_full():
    """ISO-01 R2 keeps its verdict: the PPU is isolated, never IDLE."""
    async def body(s):
        await s.round()
        assert (await s.round())[1] == READY
        s.stack.manager.output.unreadable.add("job-20261224-000000-aaaaaaaa")
        item, seen = await s.round()
        assert seen == CHANGED and item["operation_state"] == "RECOVERY"
        reservation = item["ppu"]["resource_reservation"]
        assert reservation["reason"] == "RECEIPT_STORAGE_UNREADABLE"
        assert reservation["unreadable_receipt_count"] == 1
        assert (await s.round())[1] == FULL
    scenario(body)


def workflow_with(*runs):
    workflow = object.__new__(BundleProgrammingWorkflow)
    workflow._lock, workflow._runs = threading.RLock(), {str(i): r for i, r in enumerate(runs)}
    workflow.registry = SimpleNamespace(record_by_alias=lambda alias: (
        SimpleNamespace(endpoint=ENDPOINT if alias == "a" else "http://other") if alias != "gone" else None))
    return workflow


@pytest.mark.parametrize("fields,open_", [
    ({"outcome": None}, True), ({"outcome": "PASS"}, False), ({"outcome": "FAIL"}, False),
    ({"outcome": "OUTCOME_UNKNOWN"}, True), ({"outcome": "OUTCOME_UNKNOWN", "acknowledged": True}, False),
    ({"outcome": "PASS", "receipt": {"evidence_ack_pending": True}}, True),
    ({"outcome": "PASS", "receipt": {"evidence_ack_pending": False}}, False),
    ({"outcome": None, "alias": "b"}, False), ({"outcome": None, "alias": "gone"}, False)])
def test_open_work_is_judged_per_ppu(fields, open_):
    run_ = SimpleNamespace(**{"alias": "a", "acknowledged": False, "receipt": None, **fields})
    assert workflow_with(run_).has_open_work(ENDPOINT) is open_


def test_an_orphan_receipt_stays_unacknowledged_and_does_not_block_idle():
    async def body(s):
        s.fleet.open_work = workflow_with().has_open_work     # this Manager has no such Run
        job = await post(s.stack, FW_A)
        await finish(s.stack, job)
        release(s.stack)
        folder = s.stack.manager.output.root / job
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        await s.round()
        for _ in range(3):
            assert (await s.round())[1] == READY
        assert s.stack.manager.output.pending_evidence_ids() == [job]
        assert {p.name: p.read_bytes() for p in folder.iterdir()} == before
        assert not any("evidence-ack" in path for path in s.client.paths)
    scenario(body)


def test_one_failed_ppu_changes_nothing_for_an_idle_peer():
    async def body(s):
        other = Client(s.stack)
        fleet = FleetAggregator(ManagerConfig(ppus=(
            PPURegistryEntry(endpoint=ENDPOINT), PPURegistryEntry(endpoint="http://bad"))),
            lambda endpoint, _t: other if endpoint == "http://bad" else s.client)
        fleet.open_work = lambda _e: False
        # Both answer as one device here; only the poll paths matter.
        await asyncio.to_thread(fleet.fleet_snapshot)
        for failure in (URLError("refused"), TimeoutError()):
            other.down = failure
            s.client.paths.clear()
            for _ in range(2):
                good, bad = (await asyncio.to_thread(fleet.fleet_snapshot))["ppus"]
                assert good["execution_ready"] is True and bad["execution_ready"] is False
            assert s.client.paths == READY * 2
    scenario(body)


@pytest.mark.parametrize("name,alter", [
    ("not ok", lambda c, b: (c, {**b, "ok": False})),
    ("ok is not a boolean", lambda c, b: (c, {**b, "ok": 1})),
    ("ok missing", lambda c, b: (c, {k: v for k, v in b.items() if k != "ok"})),
    ("execution unavailable", lambda c, b: (c, {**b, "execution": "unavailable"})),
    ("execution missing", lambda c, b: (c, {k: v for k, v in b.items() if k != "execution"})),
    ("503", lambda c, b: (503, b)),
    ("ppu_id missing", lambda c, b: (c, {k: v for k, v in b.items() if k != "ppu_id"})),
    ("ppu_id empty", lambda c, b: (c, {**b, "ppu_id": ""})),
    ("another ppu_id", lambda c, b: (c, {**b, "ppu_id": "another"}))])
def test_an_odd_idle_answer_is_never_reused_and_the_node_decides(name, alter):
    """IDLE, revision and all other fields stay valid; only one check fails."""
    async def body(s):
        await s.round()
        assert (await s.round())[1] == READY
        s.client.alter = alter
        item, seen = await s.round()
        assert seen == CHANGED                    # not served from the known round
        _, fresh = await s.stack.api("GET", "/api/node")
        assert item["errors"] == [] and item["ppu"] == fresh["ppu"] and item["sites"] == fresh["sites"]
        s.client.alter = None
        assert (await s.round())[1] == READY
    scenario(body)


@pytest.mark.parametrize("name,alter,live", [
    ("not ok", lambda c, b: (c, {**b, "ok": False}), True),
    ("ok is not a boolean", lambda c, b: (c, {**b, "ok": 1}), True),
    ("ok missing", lambda c, b: (c, {k: v for k, v in b.items() if k != "ok"}), True),
    ("503", lambda c, b: (503, {"ok": False, "error": {"message": "down"}}), False),
    ("ppu missing", lambda c, b: (c, {k: v for k, v in b.items() if k != "ppu"}), True),
    ("ppu_id empty", lambda c, b: (c, {**b, "ppu": {**b["ppu"], "ppu_id": ""}}), True),
    ("contract version", lambda c, b: (c, {**b, "contract_version": "2"}), True),
    ("not a PPU", lambda c, b: (c, {**b, "node_role": "manager"}), True)])
def test_a_bad_node_answer_is_refused_and_leaves_no_idle_round(name, alter, live):
    async def body(s):
        s.client.alter_node = alter
        for _ in range(2):
            item, seen = await s.round()
            # 503 names the Runtime by itself; anything else is diagnosed.
            assert seen == (FULL + ["/api/health/live", "/api/health/ready"] if live else FULL)
            assert item["errors"] and item["sites"] == [] and item["ppu"] is None
            assert item["contract_compatible"] is False and item["gateway_live"] is True
            assert item["execution_ready"] is live
        s.client.alter_node = None
        assert (await s.round())[1] == FULL
        assert (await s.round())[1] == READY
    scenario(body)


def test_an_idle_round_needs_an_alive_gateway():
    """Any other Gateway answer is judged by the node round."""
    async def body(s):
        await s.round()
        assert (await s.round())[1] == READY
        for gateway in ("stopping", None):
            s.client.alter = lambda c, b, g=gateway: (c, {**b, "gateway": g})
            assert (await s.round())[1] == CHANGED
    scenario(body)


def rows(sites):
    return [{**row, "execution_capabilities": None} for row in sites]


async def between_rounds(s, change):
    """``change`` begins and ends between two rounds; IDLE before and after."""
    before, _ = await s.round()
    assert (await s.round())[1] == READY
    await change()
    item, seen = await s.round()
    _, fresh = await s.stack.api("GET", "/api/status")
    assert item["operation_state"] == "IDLE"
    assert rows(item["sites"]) == rows(fresh["sites"])
    for key in ("execution", "resource_reservation", "runtime_activation"):
        assert item["ppu"][key] == fresh["ppu"][key], key
    return before, item, seen


def test_a_cancel_of_a_finished_job_between_rounds_is_seen():
    async def body(s):
        job = await post(s.stack, FW_A)
        await finish(s.stack, job)
        release(s.stack)

        async def change():
            s.stack.manager.registry.get(job).updated_at = "2026-01-01T00:00:00+00:00"
            assert s.stack.manager.cancel(job)
        before, item, seen = await between_rounds(s, change)
        assert seen == CHANGED and rows(before["sites"]) != rows(item["sites"])
    scenario(body)


def test_a_refused_job_that_evicted_an_old_one_between_rounds_is_seen(monkeypatch):
    """The refused Job leaves the registry; the row it evicted does not return."""
    async def body(s):
        registry = s.stack.manager.registry
        job = await post(s.stack, FW_A)
        await finish(s.stack, job)
        release(s.stack)
        old = registry.get(job)
        for number in range(128):                 # newer Jobs of another Site
            registry._jobs[f"filler-{number}"] = SimpleNamespace(
                state=old.state, result=None, request=SimpleNamespace(job_id=f"filler-{number}", site_id=99))

        async def change():
            refused = SimpleNamespace(job_id="refused", site_id=99)
            registry.create(refused)
            registry.discard("refused")
        before, item, seen = await between_rounds(s, change)
        assert seen == CHANGED
        assert before["sites"][0]["latest_job"]["job_id"] == job and item["sites"][0]["latest_job"] is None
    scenario(body)


def test_states_that_begin_and_end_between_rounds_leave_nothing_stale():
    """Reservation, deployment and Runtime quiesce without a Job: the PPU is
    IDLE again and every reused field equals a fresh Status."""
    async def body(s):
        async def reservation():
            body = await s.stack.reserved(job_body(bundle_v3.resource_set_descriptor(c3_route()), FW_A))
            assert body and s.stack.manager.resource_reservation_snapshot()["state"] == "ACTIVE"
            release(s.stack)

        async def deployment():
            s.state.write_text('{"operation_state": "DEPLOYMENT"}')
            assert s.stack.manager.ppu_snapshot()["operation_state"] == "DEPLOYMENT"
            s.state.write_text('{"operation_state": "IDLE"}')

        async def quiesce():
            lease = s.stack.manager.acquire_runtime_quiesce(60)
            assert s.stack.manager.ppu_snapshot()["operation_state"] == "BUSY"
            s.stack.manager.release_runtime_quiesce(lease["token"])

        async def restart():
            s.stack.manager._runtime_epoch = "f" * 32
        for change, expected in ((reservation, READY), (deployment, READY), (quiesce, READY),
                                 (restart, CHANGED)):
            assert (await between_rounds(s, change))[2] == expected
    scenario(body)


def test_the_revision_never_returns_to_an_earlier_value():
    async def body(s):
        manager, seen = s.stack.manager, []
        revision = lambda: seen.append(manager.ppu_snapshot()["revision"])  # noqa: E731
        revision()
        for firmware in (FW_A, FW_B):
            job = await post(s.stack, firmware)
            revision()
            await finish(s.stack, job)
            release(s.stack)
            manager.cancel(job)
            revision()
        manager.registry.create(SimpleNamespace(job_id="refused", site_id=1))
        manager.registry.discard("refused")
        revision()
        assert len(set(seen)) == len(seen) == 6
    scenario(body)
