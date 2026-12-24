"""ISO-01 P3 (F3): one PPU's timed-out ACK replay and the other PPUs' evidence.

Real FleetPoller, FleetAggregator, Batch and Job observation; the PPUs are
in-process fakes and an ACK timeout is a sleep of ``request_timeout_s``. Times
are the product defaults (2 s / 2 s) scaled down. Host-only; no device.
"""
from __future__ import annotations

import json
import threading
import time

import pytest

from plasma_manager.client import PPUTransportError
from plasma_manager.config import ManagerConfig, PPURegistryEntry
from plasma_manager.fleet import PPU_FLEET_CONTRACT_VERSION, FleetAggregator
from plasma_manager.poller import FleetPoller

from .test_programming_batch_lanes import Harness, WAIT
from .test_programming_batch_targets import one, with_start

SCALE = 8
TIMEOUT = 2.0 / SCALE


class Bench:
    """Manager with one PPU whose evidence ACKs time out, and healthy peers."""

    def __init__(self, tmp_path, *, sites=8, aliases=("slow", "good")):
        self.h = h = Harness(tmp_path, range(1, sites + 1), aliases=aliases)
        self.workflow, self.faulty, self.acks = h.workflow, threading.Event(), []
        self.faulty.set()
        self.workflow.request_timeout_s = TIMEOUT
        self.endpoints = {a: self.workflow.registry.record_by_alias(a).endpoint for a in aliases}
        client = self.workflow.gateway_client_factory(self.endpoints["slow"], 1)
        real = client.relay

        def relay(method, path, **kwargs):
            if path.endswith("/evidence-ack"):
                self.acks.append(path.split("/")[3])
                if self.faulty.is_set():
                    time.sleep(TIMEOUT)
                    raise PPUTransportError("timed out")
            return real(method, path, **kwargs)

        client.relay = relay
        for endpoint in self.endpoints.values():
            # As the real client: Job lanes then consume the shared observation.
            self.workflow.gateway_client_factory(endpoint, 1).endpoint = endpoint
        bench = self

        class Client:
            def __init__(self, endpoint, timeout):
                self.alias = next(a for a, e in bench.endpoints.items() if e == endpoint)
                self.ppu = {"ppu_id": self.alias, "facility_id": "f", "model": "m",
                            "site_count": sites, "enabled_site_count": sites}

            def liveness(self):
                return 200, {"ok": True, "gateway": "alive"}

            def readiness(self):
                return 200, {"ok": True, "execution": "ready", "ppu_id": self.alias}

            def node(self):
                return 200, {"ok": True, "contract_version": PPU_FLEET_CONTRACT_VERSION,
                             "node_role": "ppu", "manager_required": False, "ppu": self.ppu}

            def status(self):
                _, _, body = bench.workflow.gateway_client_factory(
                    bench.endpoints[self.alias], 1).relay(
                        "GET", "/api/status", headers={}, body=None, timeout_s=TIMEOUT,
                        max_response_bytes=1 << 20)
                payload = json.loads(body)
                return 200, {**payload, "ok": True, "ppu": {**payload.get("ppu", {}), **self.ppu}}

        self.fleet = FleetAggregator(ManagerConfig(
            request_timeout_s=TIMEOUT, poll_interval_s=TIMEOUT,
            ppus=tuple(PPURegistryEntry(endpoint=e, alias=a) for a, e in self.endpoints.items())), Client)
        self.fleet.on_status_observed = self.workflow.retry_terminal_evidence_acks
        self.poller = FleetPoller(self.fleet, TIMEOUT)

    def pending(self):
        return [r for r in self.workflow._runs.values()
                if r.alias == "slow" and r.receipt and r.receipt["evidence_ack_pending"]]

    def observe(self, alias, seconds):
        """Largest gap between two successful observations, and stale samples."""
        endpoint = self.endpoints[alias]
        end, last, seen, gap, stale = time.monotonic() + seconds, time.monotonic(), None, 0.0, 0
        while time.monotonic() < end:
            try:
                version, _ = self.fleet.latest_status(endpoint)
            except PPUTransportError:
                stale += 1
                version = seen
            if version != seen:
                gap, last, seen = max(gap, time.monotonic() - last), time.monotonic(), version
            time.sleep(0.005)
        return max(gap, time.monotonic() - last) / TIMEOUT, stale


def lost_acks(bench):
    """Eight durable PASS results whose first ACK attempt was lost."""
    bench.h.start([one("slow", *range(1, 9))])
    assert bench.h.finish()["outcome"] == "PASS"
    deadline = time.monotonic() + WAIT
    while bench.workflow._ack_inflight:
        assert time.monotonic() < deadline
        time.sleep(0.005)
    assert len(bench.pending()) == 8
    return bench


@pytest.fixture
def bench(tmp_path):
    bench = lost_acks(Bench(tmp_path))
    bench.poller.start(prime_cache=True)
    yield bench
    bench.faulty.clear()
    bench.poller._stop_event.set()


def test_healthy_ppu_stays_observed_and_its_jobs_finish(bench):
    gap, stale = bench.observe("good", 4.0)
    assert stale == 0 and gap < 5  # evidence expires at 5 (interval + 4 timeouts)
    # A Job of the healthy PPU, observed through the shared poller only.
    h = bench.h
    h.workflow.status_observer = bench.fleet
    shared, latest = [], bench.fleet.latest_status
    bench.fleet.latest_status = lambda endpoint, **kw: shared.append(endpoint) or latest(endpoint, **kw)
    good = h.gateways["good"]
    for event in good.release.values():
        event.clear()
    h.done.clear()
    h.started = h.batches.start_batch(with_start(h.workflow, [one("good", 1, 2)]))
    assert all(good.submitted[site].wait(WAIT) for site in (1, 2))
    time.sleep(12 * TIMEOUT)  # running across several rounds of ACK timeouts
    batch = h.finish()
    assert batch["outcome"] == "PASS" and batch["counts"]["unknown"] == 0
    assert bench.endpoints["good"] in shared  # observed by the poller, not directly
    assert all(unit["attempts"][-1]["safe_off"] is True for unit in batch["units"])


def test_no_ack_is_lost_or_starved_and_no_job_is_resent(bench):
    posts = len(bench.h.gateways["slow"].posts)
    jobs = {run.receipt["job_id"] for run in bench.pending()}
    tried = len(bench.acks)
    deadline = time.monotonic() + 60 * TIMEOUT
    while set(bench.acks[tried:]) != jobs:
        assert time.monotonic() < deadline, "a Receipt was never retried"
        time.sleep(0.01)
    attempts = [bench.acks[tried:].count(job) for job in jobs]
    assert max(attempts) - min(attempts) <= 1  # fair, not head-of-line
    assert {run.receipt["job_id"] for run in bench.pending()} == jobs  # nothing dropped
    bench.faulty.clear()
    while bench.pending():
        assert time.monotonic() < deadline, "pending ACKs were not delivered"
        time.sleep(0.01)
    assert len(bench.h.gateways["slow"].posts) == posts == 8  # never a second Job


def test_healthy_backlog_is_replayed_in_one_round_in_order(tmp_path):
    bench = lost_acks(Bench(tmp_path))
    bench.faulty.clear()
    expected = [run.receipt["job_id"] for run in bench.pending()]
    before = len(bench.acks)
    bench.workflow.retry_terminal_evidence_acks(bench.endpoints["slow"])
    assert bench.acks[before:] == expected and not bench.pending()


def test_a_status_read_never_waits_for_an_ack_and_the_poller_still_delivers_it(tmp_path):
    """POLL-01 D5: the periodic observer is the only one that replays ACKs."""
    bench = lost_acks(Bench(tmp_path))
    client = bench.workflow.gateway_client_factory(bench.endpoints["slow"], 1)
    before, pending = len(bench.acks), {r.receipt["job_id"] for r in bench.pending()}
    assert bench.workflow._gateway_get(client, "/api/status")["ppu"]
    assert bench.workflow.target_block("slow", 1) is None  # nor does an admission
    assert len(bench.acks) == before and len(bench.pending()) == 8
    bench.faulty.clear()
    bench.fleet.fleet_snapshot()
    assert not bench.pending() and set(bench.acks[before:]) == pending
    assert len(bench.acks[before:]) == 8 == len(bench.h.gateways["slow"].posts)
