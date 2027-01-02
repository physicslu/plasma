"""#2096 P2: a working PPU is read more often with fewer requests, and judged as before.

Real FleetAggregator and FleetPoller; the PPUs are fakes in this process.
"""
from __future__ import annotations

import threading
import time
from urllib.error import URLError

import pytest

from plasma_manager.client import PPUHTTPError, PPUTransportError
from plasma_manager.config import ManagerConfig, PPURegistryEntry
from plasma_manager.fleet import OPEN_WORK_INTERVAL_S, PPU_FLEET_CONTRACT_VERSION, FleetAggregator
from plasma_manager.observation import FleetObservationStore
from plasma_manager.poller import FleetPoller
from plasma_manager.server import ManagerRequest, configure_manager_request

FULL = ["live", "ready", "node"]


class PPUs:
    def __init__(self, count=1, *, interval=2.0, timeout=10.0, working=(0,)):
        self.paths = [[] for _ in range(count)]
        self.working, self.fail, self.ppu_id, self.sites = set(working), {}, "p", 1
        self.says, self.rows, self.delay = {}, None, lambda path: None
        outer = self

        class Client:
            def __init__(self, endpoint, _timeout):
                self.n = int(endpoint.rsplit("-", 1)[1])

            def ask(self, path, answer):
                outer.paths[self.n].append(path)
                outer.delay(path)
                failure = outer.fail.get((self.n, path), outer.fail.get(self.n))
                if isinstance(failure, Exception):
                    raise failure
                return failure or (200, answer)

            def liveness(self):
                return self.ask("live", {"ok": True, "gateway": "alive"})

            def readiness(self):
                return self.ask("ready", {"ok": True, "gateway": "alive", "execution": "ready",
                                          "ppu_id": f"{outer.ppu_id}{self.n}", "operation_state": "IDLE",
                                          "revision": "r"})

            def node(self):
                return self.ask("node", {
                    "ok": True, "contract_version": PPU_FLEET_CONTRACT_VERSION, "node_role": "ppu",
                    "manager_required": False,
                    "ppu": {"ppu_id": f"{outer.ppu_id}{self.n}", "facility_id": "f", "model": "m",
                            "site_count": outer.sites, "enabled_site_count": 1,
                            "operation_state": "IDLE", "revision": "r", **outer.says},
                    "sites": outer.rows or [{"site_id": 1, "enabled": True, "state": "idle"}]})

        self.source = FleetAggregator(ManagerConfig(
            poll_interval_s=interval, request_timeout_s=timeout,
            ppus=tuple(PPURegistryEntry(endpoint=f"http://ppu-{n}") for n in range(count))), Client)
        self.source.open_work = lambda endpoint: int(endpoint.rsplit("-", 1)[1]) in self.working

    def round(self):
        for paths in self.paths:
            paths.clear()
        items = self.source.fleet_snapshot()["ppus"]
        return items, [list(paths) for paths in self.paths]


def test_a_working_ppu_costs_one_request_and_shows_the_same_row():
    ppus = PPUs()
    full, seen = ppus.round()
    assert seen == [FULL] and full[0]["errors"] == []
    for _ in range(3):
        assert ppus.round() == (full, [["node"]])
    version, status = ppus.source.latest_status("http://ppu-0")
    assert version == 4 and status["sites"][0]["state"] == "idle"     # every read reaches the Job lane


@pytest.mark.parametrize("failure, transport", [
    (PPUTransportError("timed out"), "unreachable"), (URLError("refused"), "unreachable")])
def test_no_answer_is_judged_after_one_request_as_before(failure, transport):
    """The 12 s limit: one request timeout, never a second one in the same round."""
    ppus = PPUs()
    ppus.round()
    if isinstance(failure, URLError):
        cause, failure = failure, PPUTransportError("refused")
        failure.__cause__ = cause
    ppus.fail[0] = failure
    [item], seen = ppus.round()
    assert seen == [["node"]]
    assert item["transport_state"] == transport and item["errors"] and item["gateway_live"] is False
    before = PPUs()
    before.fail[0] = failure                     # the full round of today, same failure
    assert before.round()[0] == [item]
    assert ppus.round() == ([item], [["live"]])  # then the full round again, until it is good
    ppus.fail.clear()
    assert ppus.round()[1] == [FULL]
    assert ppus.round()[1] == [["node"]]


@pytest.mark.parametrize("answer", [
    PPUHTTPError("/api/node returned HTTP 503"), (200, {"ok": False}), (200, {"ok": True})])
def test_a_bad_node_answer_runs_the_full_round_at_once(answer):
    ppus = PPUs()
    ppus.round()
    ppus.fail[0, "node"] = answer
    [item], seen = ppus.round()
    assert seen == [["node", *FULL]]
    fresh = PPUs()
    fresh.fail[0, "node"] = answer
    assert fresh.round()[0] == [item] and item["errors"]


def test_another_ppu_or_topology_behind_the_endpoint_is_never_taken_from_one_request():
    ppus = PPUs()
    ppus.round()
    ppus.ppu_id = "other"
    [item], seen = ppus.round()
    assert seen == [["node", *FULL]] and item["ppu"]["ppu_id"] == "other0"
    ppus.sites = 2
    [item], seen = ppus.round()
    assert seen == [["node", *FULL]] and "Site count disagrees" in item["errors"][0]


def site(n, enabled=True):
    return {"site_id": n, "enabled": enabled, "state": "idle"}


@pytest.mark.parametrize("says, rows", [
    ({"site_count": 2}, [site(1), site(2)]),
    ({"site_count": 2, "enabled_site_count": 2}, [site(1), site(2)]),
    ({"model": "other"}, None),
    ({"facility_id": "other"}, None),
    ({"enabled_site_count": 0}, [site(1, False)]),
    ({}, [site(2)]),
])
def test_a_consistent_change_of_the_same_ppu_is_read_in_full(says, rows):
    """Every answer is valid in itself and keeps the PPU ID; only the topology is another."""
    ppus = PPUs()
    ppus.round()
    assert ppus.round()[1] == [["node"]]
    ppus.says, ppus.rows = says, rows
    [item], seen = ppus.round()
    assert seen == [["node", *FULL]] and item["errors"] == []
    assert item["sites"] == (rows or [site(1)]) and says.items() <= item["ppu"].items()
    assert ppus.round() == ([item], [["node"]])  # the new topology is the known one now


def test_a_moving_state_is_not_another_topology():
    ppus = PPUs()
    ppus.round()
    ppus.says = {"operation_state": "PROGRAMMING", "revision": "s"}
    ppus.rows = [{**site(1), "state": "program", "latest_job": {"job_id": "j"}}]
    [item], seen = ppus.round()
    assert seen == [["node"]] and item["operation_state"] == "PROGRAMMING"


@pytest.mark.parametrize("bad", [PPUHTTPError("HTTP 503"), (200, {"ok": False}), "topology"])
@pytest.mark.parametrize("took, seen, ends", [
    (0.9, ["node", "live"], 10.9),               # quick: the full round, here without an answer
    (1.1, ["node"], 1.1),                        # slow: judged by this answer, as a bad node is today
    (9.9, ["node"], 9.9)])
def test_a_slow_bad_answer_before_silence_keeps_the_12_s(monkeypatch, bad, took, seen, ends):
    """Last good read, 1 s pause, this round: never later than 2 s + one timeout of 10 s."""
    ppus, clock = PPUs(), [100.0]
    monkeypatch.setattr("plasma_manager.fleet.monotonic", lambda: clock[0])
    ppus.round()
    pause = ppus.source.next_round_s()
    if bad == "topology":
        ppus.says = {"model": "other"}
    else:
        ppus.fail[0, "node"] = bad
    ppus.fail[0, "live"] = PPUTransportError("timed out")
    ppus.delay = lambda path: clock.__setitem__(0, clock[0] + {"node": took, "live": 10.0}[path])
    start = clock[0]
    [item], paths = ppus.round()
    assert paths == [seen] and item["errors"] and item["contract_compatible"] is False
    assert clock[0] - start == pytest.approx(ends) and pause + clock[0] - start <= 12.0
    assert ppus.source.next_round_s() == 2.0     # no early round and no single request after it
    ppus.delay = lambda path: None
    assert ppus.round()[1] == [["live"]]


def test_the_full_round_keeps_its_own_limits(monkeypatch):
    """Not changed: a full round judges each request alone, so slow answers add up as before."""
    ppus, clock = PPUs(working=()), [100.0]
    monkeypatch.setattr("plasma_manager.fleet.monotonic", lambda: clock[0])
    ppus.fail[0, "node"] = PPUTransportError("timed out")
    ppus.delay = lambda path: clock.__setitem__(0, clock[0] + {"live": 9.0, "ready": 9.0, "node": 10.0}[path])
    [item], seen = ppus.round()
    assert seen == [FULL] and item["errors"] and clock[0] == pytest.approx(128.0)


def test_only_working_ppus_are_read_earlier_and_the_others_keep_their_pace():
    ppus = PPUs(4, working=(1, 2))
    ppus.fail[2] = PPUTransportError("down")     # working, but its reads fail
    assert ppus.source.next_round_s() == 2.0     # nothing is known to be good yet
    first, _seen = ppus.round()
    assert ppus.source.next_round_s() == OPEN_WORK_INTERVAL_S == 1.0
    early, seen = ppus.round()
    assert seen == [[], ["node"], [], []]
    assert [item.pop("not_read", False) for item in early] == [True, False, True, True] and early == first
    now = time.monotonic() - 1.6
    ppus.source._rows = {key: (now, row) for key, (_at, row) in ppus.source._rows.items()}
    ppus.source.next_round_s()
    _items, seen = ppus.round()                  # the second early round: everybody is due
    assert seen == [["ready"], ["node"], ["live"], ["ready"]]
    ppus.working.clear()
    assert ppus.source.next_round_s() == 2.0
    assert ppus.round()[1][1] == FULL            # the work ended: full, then IDLE rounds
    assert ppus.round()[1][1] == ["ready"]


def test_the_manager_as_it_is_wired_reads_sooner(tmp_path):
    """The poller of the product asks the observation store, not the aggregator."""
    request = type("Request", (ManagerRequest,), {})
    poller = configure_manager_request(ManagerConfig(
        poll_interval_s=2.0, registry_state_path=tmp_path / "registry.json",
        ppus=(PPURegistryEntry(endpoint="http://ppu-0"),)), request)
    assert poller._pause_s() == 2.0
    request.aggregator.open_work = lambda _endpoint: True
    request.aggregator._good_rounds["http://ppu-0"] = ("p0",)
    assert poller._pause_s() == OPEN_WORK_INTERVAL_S


def test_a_row_that_was_not_read_keeps_the_time_of_its_read():
    ppus = PPUs(2, working=(0,))
    store = FleetObservationStore(ppus.source)
    def seen():
        items = store.fleet_snapshot()["ppus"]
        assert all("not_read" not in item and item["observation"]["state"] == "current" for item in items)
        return [item["observation"]["last_success_at"] for item in items]
    first = seen()
    assert store.next_round_s() == OPEN_WORK_INTERVAL_S
    early = seen()
    assert early[0] > first[0] and early[1] == first[1]
    later = seen()                               # a normal round reads everybody
    assert later[1] > early[1]


def test_a_configured_interval_below_the_work_interval_stays():
    ppus = PPUs(interval=0.2)
    ppus.round()
    assert ppus.source.next_round_s() == 0.2


def test_the_ack_retry_hook_keeps_its_pace(monkeypatch):
    ppus, calls, clock = PPUs(), [], [100.0]
    monkeypatch.setattr("plasma_manager.fleet.monotonic", lambda: clock[0])
    ppus.source.on_status_observed = calls.append
    for _ in range(10):
        ppus.round()
        clock[0] += 1.0
    assert len(calls) == 5


def test_the_poller_reads_sooner_with_open_work_and_sends_fewer_requests():
    def requests(working, seconds=1.3):
        ppus = PPUs(3, interval=0.2, working=working)
        ppus.source._work_interval_s = lambda: 0.1
        poller = FleetPoller(ppus.source, 0.2)
        poller.start()
        time.sleep(seconds)
        poller.stop(5)
        return [len(paths) for paths in ppus.paths], ppus
    counts, ppus = requests((0,))
    rounds = ppus.paths[0].count("node")
    assert rounds >= 9 and ppus.paths[0].count("live") == 1     # before: 3 requests in each of ~6 rounds
    assert all(count <= 9 for count in counts[1:])              # IDLE PPUs: no more than without the work
    assert not any(thread.name.startswith("plasma-manager-fleet") for thread in threading.enumerate())
