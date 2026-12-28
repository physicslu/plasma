"""Host-only: the Controller is the time base of the pre-start time sync (#1904).

No test touches the real clock: the PPU's clock is an offset the fakes keep.
How often a PPU is synced is counted at the fake PPU, never in the Manager.
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from plasma_client.client import PlasmaClient
from plasma_core.errors import PlasmaError
from plasma_manager.client import PPUTransportError
from plasma_manager.programming import BundleProgrammingWorkflow
from plasma_server.server import PlasmaServer
from plasma_server.site_manager import SiteManager
from plasma_server.time_sync import SystemClock
from plasma_web import gateway

from . import test_handler_handshake as handshake
from . import test_lom_p2a2_gateway_g13 as g13
from . import test_work_orders as orders
from .test_programming_batch_repeat import Session as RepeatSession
from .test_programming_batch_targets import one, rig, with_start
from .test_runtime_activation import config

lab = g13.lab  # the real Bootstrap, its nonces and the Gateway's write admission
YEAR_MS = 365 * 86_400_000
WORKER = {"epoch": "e1", "supported_sites": [1, 2], "sessions": [], "sealed_sites": [],
          "admission_record_sites": [], "not_ready": None}


class Clock:
    """A PPU clock ``offset`` ms away from the Controller."""

    def __init__(self, offset=0, delay=0.0, fault=None, utc_ms=lambda: time.time() * 1000):
        self.offset, self.delay, self.fault, self.utc_ms = offset, delay, fault, utc_ms
        self.asked, self.moved = [], []
        self.system = SystemClock(step=self.step, read=self.read)

    def read(self):
        return int((self.utc_ms() + self.offset) * 1_000_000)

    def step(self, difference_ns):
        if self.fault is not None:
            raise self.fault
        self.moved.append(difference_ns // 1_000_000)
        self.offset += difference_ns / 1_000_000

    def relay(self, _method, path, *, body, **_kwargs):
        assert path == "/api/pre-start-time-sync"
        self.asked.append(json.loads(body))
        time.sleep(self.delay)
        return self.reply({"ppu_id": "z2", **self.system.execute(adjust_ms=self.asked[-1]["adjust_ms"])})

    def reply(self, answer):
        time.sleep(self.delay)
        return 200, {}, json.dumps({"ok": True, "time_sync": answer}).encode()


def sync(client, utc_ms=lambda: time.time() * 1000, coordinator=None):
    manager = SimpleNamespace(
        monotonic=time.monotonic, utc_ms=utc_ms, request_timeout_s=5.0, coordinator=coordinator,
        _batch_session=lambda *_a: {"reservation": {"token": "t"}},
        _record=lambda _alias: SimpleNamespace(endpoint="http://ppu"),
        gateway_client_factory=lambda *_a: client)
    return BundleProgrammingWorkflow.pre_start_time_sync(manager, "z2", "batch-1", "z2")


# ------------------------------------------------------------- the comparison

@pytest.mark.parametrize("offset", [0, 60, -60])
def test_a_ppu_within_the_threshold_is_asked_once_and_left_alone(offset):
    clock = Clock(offset)
    seen = sync(clock)
    assert (seen["status"], seen["adjustment_performed"], seen["warning_code"]) == ("SYNCED", False, None)
    assert abs(seen["before_offset_ms"] - offset) <= seen["uncertainty_ms"] + 2
    assert seen["after_offset_ms"] == seen["before_offset_ms"]
    assert [a["adjust_ms"] for a in clock.asked] == [0] and clock.moved == []


@pytest.mark.parametrize("offset", [5_000, -3_144_700, -56 * YEAR_MS, 40 * YEAR_MS])
def test_a_wrong_clock_is_moved_by_the_difference_and_proved(offset):
    clock = Clock(offset)
    seen = sync(clock)
    assert (seen["status"], seen["adjustment_performed"], seen["source"]) == ("CORRECTED", True, "controller")
    assert abs(seen["before_offset_ms"] - offset) < 50
    assert abs(seen["after_offset_ms"]) < 50 and abs(clock.offset) < 50
    assert len(clock.asked) == 2 and len(clock.moved) == 1


def test_a_slow_network_is_not_a_wrong_clock():
    """The real call takes 131 ms (median) and up to 590 ms: a written
    Controller time would move a correct clock back at every Batch."""
    clock = Clock(0, delay=.15)
    seen = sync(clock)
    assert seen["status"] == "SYNCED" and clock.moved == []
    assert seen["uncertainty_ms"] >= 150 and abs(seen["before_offset_ms"]) < 50


@pytest.mark.parametrize("fault, status, warning", [
    (PermissionError(), "FAILED", "CLOCK_PERMISSION_DENIED"),
    (OSError(22, "invalid"), "FAILED", "CLOCK_OSERROR"),
    (OverflowError(), "FAILED", "CLOCK_OVERFLOWERROR"),
    (AttributeError(), "UNSUPPORTED", "CLOCK_SETTIME_UNSUPPORTED"),
])
def test_a_clock_that_cannot_be_set_is_a_warning(fault, status, warning):
    seen = sync(Clock(9_000, fault=fault))
    assert (seen["status"], seen["warning_code"], seen["adjustment_performed"]) == (status, warning, False)
    assert seen["before_offset_ms"] > 8_000 and seen["after_offset_ms"] is None


def test_a_clock_that_did_not_follow_is_no_success():
    clock = Clock(9_000)
    clock.system.step = lambda _ns: None
    seen = sync(clock)
    assert (seen["status"], seen["warning_code"]) == ("FAILED", "OFFSET_REMAINS_HIGH")


@pytest.mark.parametrize("lost", [1, 2])
def test_a_lost_answer_is_never_repeated(lost):
    clock = Clock(9_000)
    real = clock.relay

    def relay(*args, **kwargs):
        answer = real(*args, **kwargs)
        if len(clock.asked) == lost:
            raise PPUTransportError("lost") from TimeoutError()
        return answer
    seen = sync(SimpleNamespace(relay=relay))
    assert seen["status"] == "TIMEOUT" and len(clock.asked) == lost
    assert seen["warning_code"] == ("PPU_TIME_SYNC_TIMEOUT" if lost == 1 else "ADJUSTMENT_UNCONFIRMED")


@pytest.mark.parametrize("answer", [
    {"ppu_id": "other", "status": "OBSERVED", "adjustment_performed": False, "ppu_utc_ms": 1},
    {"ppu_id": "z2", "status": "SYNCED", "adjustment_performed": False, "ppu_utc_ms": 1},
    {"ppu_id": "z2", "status": "ADJUSTED", "adjustment_performed": True, "ppu_utc_ms": 1},
    {"ppu_id": "z2", "status": "OBSERVED", "adjustment_performed": True, "ppu_utc_ms": 1},
    {"ppu_id": "z2", "status": "OBSERVED", "adjustment_performed": False, "ppu_utc_ms": "1"},
])
def test_an_answer_that_proves_nothing_moves_nothing(answer):
    clock = Clock(9_000)
    clock.system.execute = lambda **_kwargs: answer
    clock.reply = lambda _a: (200, {}, json.dumps({"time_sync": answer}).encode())
    seen = sync(clock)
    assert seen["status"] == "UNAVAILABLE" and len(clock.asked) == 1


@pytest.mark.parametrize("status", [400, 404, 409])
def test_a_ppu_of_another_version_is_a_warning(status):
    seen = sync(SimpleNamespace(relay=lambda *_a, **_k: (status, {}, b'{"ok": false}')))
    assert seen["status"] == "UNAVAILABLE" and seen["warning_code"]


# --------------------------------------------------- the PPU decides what it may do

def ppu(tmp_path, worker=WORKER):
    manager, clock = SiteManager(config(tmp_path)), Clock()
    manager._time_sync = clock.system
    manager._site_worker_status_reader = None if worker is None else lambda _timeout_s: worker
    return manager, clock


def ask(manager, adjust_ms, budget_ms=1000):
    return manager.pre_start_time_sync(owner_id="run-1", token=None, threshold_ms=100,
                                       budget_ms=budget_ms, adjust_ms=adjust_ms)


def test_the_ppu_reads_or_moves_its_clock(tmp_path):
    manager, clock = ppu(tmp_path)
    assert ask(manager, 0)["status"] == "OBSERVED" and clock.moved == []
    assert ask(manager, -5_000)["status"] == "ADJUSTED" and clock.moved == [-5_000]
    assert manager.runtime_quiesce_snapshot()["active"] is False


@pytest.mark.parametrize("adjust_ms", [1, -100, True, 5000.0, "5000", None])
def test_a_difference_inside_the_threshold_or_of_no_integer_is_refused(tmp_path, adjust_ms):
    manager, clock = ppu(tmp_path)
    with pytest.raises(PlasmaError):
        ask(manager, adjust_ms)
    assert clock.moved == []


def test_a_busy_ppu_keeps_its_clock(tmp_path):
    manager, clock = ppu(tmp_path, {**WORKER, "sessions": [{"job_id": "running"}]})
    assert ask(manager, 9_000)["status"] == "SKIPPED_BUSY" and clock.moved == []


def test_a_mock_ppu_never_sets_the_clock_of_its_host(tmp_path):
    manager, clock = ppu(tmp_path, None)
    assert ask(manager, 0)["status"] == "OBSERVED"
    assert ask(manager, 9_000)["warning_code"] == "MOCK_PPU_KEEPS_HOST_CLOCK" and clock.moved == []


def test_the_request_reaches_the_ppu_through_the_gateway(tmp_path):
    """The real route, client call and Programming Server; fields are exact."""
    manager, clock = ppu(tmp_path)
    server, seen = PlasmaServer(manager.config, manager), []

    class Client(PlasmaClient):
        async def send(self, frame):
            return (await server._dispatch(frame, None)).metadata

    def post(body):
        handler = object.__new__(gateway.PlasmaWebHandler)
        handler.path = "/api/pre-start-time-sync"
        handler.client_factory = Client
        handler._body = lambda: body
        handler._json = lambda status, answer: seen.append((int(status), answer))
        handler._error = lambda exc: seen.append((400, str(exc)))
        handler.do_POST()
        return seen[-1]
    body = {"owner_id": "run-1", "token": None, "threshold_ms": 100, "budget_ms": 1000}
    status, answer = post({**body, "adjust_ms": 7_000})
    assert status == 200 and answer["time_sync"]["status"] == "ADJUSTED" and clock.moved == [7_000]
    for wrong in (body, {**body, "adjust_ms": 7_000, "timestamp": "2026-01-01T00:00:00Z"},
                  {**body, "adjust_ms": 7_000, "command": "date -s now"}):
        assert post(wrong)[0] == 400
    assert clock.moved == [7_000]


def test_a_request_past_its_budget_keeps_the_clock(tmp_path):
    manager, clock = ppu(tmp_path)

    def slow(_timeout_s):
        time.sleep(.12)
        return WORKER
    manager._site_worker_status_reader = slow
    assert ask(manager, 9_000, budget_ms=100)["status"] == "TIMEOUT" and clock.moved == []


# ------------------------------------ authentication while the PPU's clock is wrong

@pytest.mark.parametrize("ppu_epoch_s", [0.0, 946_684_800.0, 4_070_908_800.0])  # 1970, 2000, 2099
def test_a_ppu_with_a_very_wrong_clock_still_authenticates_and_is_corrected(
        lab, monkeypatch, ppu_epoch_s):
    server, gateway, _paths, tmp_path = lab
    _store, coordinator = g13._manager(tmp_path, server, gateway, "cs-a")
    result = coordinator.enrollment("z2", {"entry": "ticket", "ticket": g13._ticket(server), "label": "cs-a"})
    real = time.time
    controller = lambda: real() * 1000  # noqa: E731
    clock = Clock(ppu_epoch_s * 1000 - controller(), utc_ms=controller)

    def serve(self):
        asked = json.loads(self._raw_body())
        clock.asked.append(asked)
        self._json(200, {"ok": True, "time_sync": {
            "ppu_id": "z2", **clock.system.execute(adjust_ms=asked["adjust_ms"])}})
    monkeypatch.setattr(g13._Routes, "do_POST", serve)
    # Everything but the Controller's own reading sees the PPU's wrong time.
    monkeypatch.setattr(time, "time", lambda: (controller() + clock.offset) / 1000)
    client = g13._gateway_client(coordinator, gateway)
    seen = sync(client, controller, coordinator)
    assert (seen["status"], seen["warning_code"]) == ("CORRECTED", None), seen
    assert abs(time.time() - real()) < 1 and len(clock.asked) == 2
    # The admission is not weaker for it: an unsigned request still moves nothing.
    status, _body = g13._raw(gateway, "POST", "/api/pre-start-time-sync",
                             json.dumps({"adjust_ms": 9_000}).encode(),
                             {"Content-Type": "application/json"})
    assert status == 401 and len(clock.asked) == 2


# ------------------------------------------------------------- how often (D4)

def count(gateway):
    return len([a for a in gateway.time_sync_calls if a["adjust_ms"] == 0])


def test_continue_does_not_sync_again(tmp_path):
    session = RepeatSession(tmp_path, repeat=4, sites=(2, 3))
    for cycle in (1, 2, 3):
        for site in (2, 3):
            session.awaiting(site, seq=cycle)
            session.cont(site)
    assert session.done()["outcome"] == "PASS"
    assert len(session.gateway.posts) == 8 and count(session.gateway) == 1


def test_a_ppu_that_restarts_during_a_batch_syncs_at_the_next_one(tmp_path):
    session = RepeatSession(tmp_path, repeat=3)
    session.awaiting(seq=1)
    session.gateway.resource_reservation = None      # its Runtime started again
    session.cont()
    unit = session.awaiting(seq=2)
    assert unit["cycle"]["wait_reason"].startswith("NEXT_CYCLE_")
    assert len(session.gateway.posts) == 1 and count(session.gateway) == 1
    session.batches.request_stop_batch(session.batch_id, orders.STOP)
    session.done()
    pending = []
    session.batches.spawn = pending.append
    session.batches.start_batch(with_start(session.workflow, [one("z2", 1)]))
    pending.pop()()
    assert len(session.gateway.posts) == 2 and count(session.gateway) == 2


def test_batches_without_an_order_sync_once_each(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, aliases=("a", "b"))
    for number in (1, 2, 3):
        batches.start_batch(with_start(workflow, [one("a", 2, 3), one("b", 2, 3)]))
        assert [count(g) for g in gateways.values()] == [number, number]


def test_the_loads_of_one_work_order_share_one_sync_per_ppu(tmp_path):
    shop = orders.Shop(tmp_path, aliases=("a", "b"), sites=(1, 2))
    shop.gateways["b"].clock_offset_ms = -3_144_700
    shop.order(40)
    batches = [shop.run() for _ in range(10)]
    assert [b["outcome"] for b in batches] == ["PASS"] * 10
    assert [count(g) for g in shop.gateways.values()] == [1, 1]
    first, later = batches[0]["time_sync"]["b"], batches[-1]["time_sync"]["b"]
    assert first["status"] == "CORRECTED" and "reused" not in first
    assert later == {**first, "reused": True}


def test_a_restarted_ppu_a_failed_sync_and_a_new_manager_sync_again(tmp_path, monkeypatch):
    shop = orders.Shop(tmp_path, sites=(1,))
    gateway = shop.gateways["z2"]
    shop.order(40)
    relay = gateway.relay

    def dark(method, path, **kwargs):
        if path == "/api/pre-start-time-sync":
            gateway.time_sync_calls.append({"adjust_ms": 0})
            raise PPUTransportError("no answer")
        return relay(method, path, **kwargs)
    endpoint = shop.workflow.registry.record_by_alias("z2").endpoint
    client = shop.workflow.gateway_client_factory(endpoint, 1)
    normal = client.relay
    client.relay = dark
    assert shop.run()["time_sync"]["z2"]["status"] == "UNAVAILABLE"
    assert shop.run()["outcome"] == "PASS" and count(gateway) == 2      # failed: asked again
    client.relay = normal
    shop.run(), shop.run()
    assert count(gateway) == 3                                          # good: kept

    def restarted(method, path, **kwargs):
        status, headers, raw = normal(method, path, **kwargs)
        return status, headers, raw.replace(b"test-epoch", b"next-epoch")
    client.relay = restarted
    shop.run(), shop.run()
    assert count(gateway) == 4                                          # a new Runtime epoch
    shop.restart()
    shop.run(), shop.run()
    assert count(gateway) == 5                                          # a new Manager


def test_an_ended_order_leaves_nothing_behind(tmp_path):
    shop = orders.Shop(tmp_path, sites=(1,))
    for number in range(3):
        order_id = f"WO-{number}"
        shop.order(1, order_id=order_id)
        shop.run(order_id=order_id)
        shop.batches.close_work_order(order_id, orders.CLOSE)
    assert count(shop.gateways["z2"]) == 3 and len(shop.batches._order_syncs) <= 1


def test_a_handler_session_syncs_once_for_all_its_loads(tmp_path):
    shop = handshake.Shop(tmp_path / "s", sites=(1, 2))
    line = handshake.Line(shop)
    shop.order(12)
    shop.session()
    assert len(line.bins) >= 12 and count(shop.gateways["z2"]) == 1
