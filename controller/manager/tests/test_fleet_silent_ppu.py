"""A PPU that accepts the connection but does not answer delays only itself (F7, #2024).

Real FleetAggregator and FleetPoller; the PPUs are fakes in this process.
"""
from __future__ import annotations

import threading
import time

import pytest

from plasma_manager.client import PPUTransportError
from plasma_manager.config import ManagerConfig, PPURegistryEntry
from plasma_manager.fleet import PPU_FLEET_CONTRACT_VERSION, FleetAggregator
from plasma_manager.poller import FleetPoller

INTERVAL, TIMEOUT = 0.1, 1.0


class Fleet:
    """PPUs by number. A silent one holds each request until its timeout."""

    def __init__(self, count, *, working=(0,), interval=INTERVAL):
        self.silent, self.working = set(), set(working)
        self.refusing, self.slow = set(), {}    # fails at once; answers after so many seconds
        self.release, self.guard = threading.Event(), threading.Lock()
        self.busy = [0] * count                 # reads of this PPU at this moment
        self.most = [0] * count
        self.asked = [0] * count
        self.reads = [[] for _ in range(count)]  # (start, end) of each good read
        self.mark = 0
        fleet = self

        class Client:
            def __init__(self, endpoint, timeout):
                self.n, self.timeout = int(endpoint.rsplit("-", 1)[1]), timeout

            started = None

            def liveness(self):
                self.begin()
                return 200, {"ok": True, "gateway": "alive"}

            def begin(self):    # the first request of a read, whichever it is
                with fleet.guard:
                    fleet.busy[self.n] += 1
                    fleet.most[self.n] = max(fleet.most[self.n], fleet.busy[self.n])
                    fleet.asked[self.n] += 1
                self.started = time.monotonic()
                if self.n in fleet.refusing:
                    self.end()
                    raise PPUTransportError("refused")
                time.sleep(fleet.slow.get(self.n, 0))
                if self.n in fleet.silent:
                    fleet.release.wait(self.timeout)
                    self.end()
                    raise PPUTransportError("timed out")

            def end(self):
                with fleet.guard:
                    fleet.busy[self.n] -= 1

            def readiness(self):
                return 200, {"ok": True, "execution": "ready", "ppu_id": f"p{self.n}"}

            def node(self):
                if self.started is None:
                    self.begin()
                fleet.reads[self.n].append((self.started, time.monotonic()))
                self.end()
                return 200, {
                    "ok": True, "contract_version": PPU_FLEET_CONTRACT_VERSION, "node_role": "ppu",
                    "manager_required": False,
                    "ppu": {"ppu_id": f"p{self.n}", "facility_id": "f", "model": "m", "site_count": 1,
                            "enabled_site_count": 1, "operation_state": "RUNNING"},
                    "sites": [{"site_id": 1, "enabled": True, "state": "running", "mark": fleet.mark}]}

        self.source = FleetAggregator(ManagerConfig(
            poll_interval_s=interval, request_timeout_s=TIMEOUT,
            ppus=tuple(PPURegistryEntry(endpoint=self.name(n)) for n in range(count))), Client)
        self.source.open_work = lambda endpoint: int(endpoint.rsplit("-", 1)[1]) in self.working

    @staticmethod
    def name(n):
        return f"http://ppu-{n}"

    def seen_after(self, n=0):
        """Seconds until a Job lane sees what is new at this PPU."""
        self.mark += 1
        start = time.monotonic()
        while time.monotonic() - start < 10:
            version, status = self.source.latest_status(self.name(n), after=start)
            if status is not None and status["sites"][0]["mark"] == self.mark:
                return time.monotonic() - start
            self.source.wait_status(self.name(n), version, 0.05)
        pytest.fail("never seen")


@pytest.fixture
def run():
    pollers = []

    def start(count, silent, **more):
        fleet = Fleet(count, **more)
        fleet.source.fleet_snapshot()           # all of them were healthy once
        # That round is not the poller's: on a slow host it reads a PPU twice,
        # and the first round of the poller follows it at once.
        fleet.reads = [[] for _ in range(count)]
        fleet.silent = set(silent)
        poller = FleetPoller(fleet.source, INTERVAL)
        poller.start(prime_cache=False)
        pollers.append((fleet, poller))
        return fleet, poller

    yield start
    for fleet, poller in pollers:
        fleet.release.set()
        poller.stop(10)


@pytest.mark.parametrize("count, silent", [
    (8, []), (8, [7]), (8, [6, 7]), (12, []), (12, [11]), (12, [10, 11]), (16, [1, 2, 3, 4, 5, 6, 7])])
def test_silent_ppus_do_not_delay_a_job_result_elsewhere(run, count, silent):
    fleet, _poller = run(count, silent)
    time.sleep(2 * INTERVAL)
    waits = [fleet.seen_after() for _ in range(12)]     # longer than one round with a silent PPU
    assert max(waits) < TIMEOUT / 2, waits
    assert max(fleet.most) == 1                 # never two reads of one PPU at once
    starts = fleet.reads[0]
    gaps = [after[0] - before[1] for before, after in zip(starts, starts[1:])]
    assert min(gaps) >= INTERVAL * 0.99, gaps   # and never sooner than in a normal round


def test_a_full_pool_still_delays_everybody(run):
    """The limit that stays: eight silent PPUs hold all eight workers of the round."""
    fleet, _poller = run(16, range(8), working=(15,))
    time.sleep(2 * INTERVAL)
    waits = [fleet.seen_after(15) for _ in range(3)]
    assert max(waits) > TIMEOUT / 2 and max(fleet.most) == 1, waits


def test_only_a_healthy_ppu_with_open_work_is_read_again():
    fleet = Fleet(5, working=(0, 2, 4))
    fleet.silent, fleet.refusing = {2, 3}, {4}
    snapshot = fleet.source.fleet_snapshot()
    assert fleet.asked[0] > 3 and fleet.asked[1:] == [1, 1, 1, 1]
    assert [item["execution_ready"] for item in snapshot["ppus"]] == [True, True, False, False, False]
    assert snapshot["summary"]["reachable_ppus"] == 2


def test_a_ppu_that_answers_slower_than_the_interval_is_read_once_at_a_time():
    fleet = Fleet(2)
    fleet.silent, fleet.slow = {1}, {0: 2.5 * INTERVAL}
    fleet.source.fleet_snapshot()
    assert 2 <= fleet.asked[0] <= 4 and fleet.most == [1, 1]


def test_a_ppu_that_turns_silent_during_a_round_is_not_read_again():
    fleet = Fleet(3, working=(0, 1))
    fleet.silent = {2}
    threading.Timer(3 * INTERVAL, fleet.silent.add, [1]).start()
    started = time.monotonic()
    snapshot = fleet.source.fleet_snapshot()
    assert time.monotonic() - started < 2 * TIMEOUT + 3 * INTERVAL
    assert [item["execution_ready"] for item in snapshot["ppus"]] == [True, False, False]
    assert max(fleet.most) == 1
    with pytest.raises(PPUTransportError):
        # No old answer hides the loss: its Job lane sees nothing newer.
        fleet.source.config = ManagerConfig(poll_interval_s=0.01, request_timeout_s=0.01)
        fleet.source.latest_status(fleet.name(1))


def test_a_ppu_that_answers_again_is_seen_in_the_next_round(run):
    fleet, _poller = run(8, [7], working=(0, 7))
    time.sleep(2 * INTERVAL)
    fleet.silent.clear()
    fleet.release.set()
    assert fleet.seen_after(7) < TIMEOUT


def test_a_stopped_poller_starts_no_more_reads():
    fleet = Fleet(8)
    fleet.source.fleet_snapshot()
    fleet.silent = {7}
    poller = FleetPoller(fleet.source, INTERVAL)
    poller.start(prime_cache=False)
    time.sleep(3 * INTERVAL)
    started = time.monotonic()
    poller.stop(TIMEOUT + 1)
    assert time.monotonic() - started < TIMEOUT
    assert fleet.reads[0][-1][0] <= started + 0.05
