"""POLL-01 D1: a Gateway that accepts but never answers costs two timeouts, never a second Job.

Real FleetAggregator, FleetPoller, HTTP client and Batch coordinator. Host-only.
"""
from __future__ import annotations

import json
import socket
import threading
import time

import pytest

from plasma_manager.client import PPUHttpClient, PPUTransportError
from plasma_manager.config import ManagerConfig, PPURegistryEntry
from plasma_manager.fleet import PPU_FLEET_CONTRACT_VERSION, FleetAggregator
from plasma_manager.poller import FleetPoller

from .test_programming_batch_lanes import WAIT, Harness
from .test_programming_batch_targets import one, with_start

TIMEOUT = 0.15


def test_a_hung_gateway_is_named_after_two_timeouts_and_reads_only():
    timeout, lines, peers = 0.4, [], []
    listener = socket.create_server(("127.0.0.1", 0))

    def serve():
        while True:
            try:
                peer, _ = listener.accept()
            except OSError:
                return
            peers.append(peer)                     # kept open, never answered
            lines.append(peer.recv(65536).split(b"\r\n")[0].decode())

    threading.Thread(target=serve, daemon=True).start()
    fleet = FleetAggregator(ManagerConfig(request_timeout_s=timeout, ppus=(
        PPURegistryEntry(endpoint=f"http://127.0.0.1:{listener.getsockname()[1]}"),)), PPUHttpClient)
    started = time.monotonic()
    [item] = fleet.fleet_snapshot()["ppus"]
    elapsed = time.monotonic() - started
    listener.close()
    assert item["transport_state"] == "unreachable" and item["gateway_live"] is False
    assert item["execution_ready"] is False and item["errors"]
    assert lines == ["GET /api/node HTTP/1.1", "GET /api/health/live HTTP/1.1"]
    assert 2 * timeout <= elapsed < 3 * timeout


class Bench:
    """One PPU whose Gateway can hang for the Fleet and the Batch alike."""

    def __init__(self, tmp_path):
        bench = self
        self.h, self.hung, self.reads = Harness(tmp_path, (1, 2)), threading.Event(), []
        self.endpoint = self.h.workflow.registry.record_by_alias("z2").endpoint
        self.gateway = self.h.gateways["z2"]
        relay = self.gateway.relay

        def through(method, path, **kwargs):
            if bench.hung.is_set():
                time.sleep(TIMEOUT)
                raise PPUTransportError(f"{path} request failed: timed out") from TimeoutError()
            return relay(method, path, **kwargs)

        self.h.workflow.gateway_client_factory(self.endpoint, 1).relay = through

        class Client:
            def __init__(self, _endpoint, _timeout):
                pass

            def _get(self, path):
                bench.reads.append(path)
                _, _, body = through("GET", "/api/status", headers={}, body=None,
                                     timeout_s=TIMEOUT, max_response_bytes=1 << 20)
                return json.loads(body)

            def liveness(self):
                return self._get("/api/health/live") and (200, {"ok": True, "gateway": "alive"})

            def readiness(self):
                return self._get("/api/health/ready") and (
                    200, {"ok": True, "execution": "ready", "ppu_id": "ppu-1"})

            def node(self):
                status = self._get("/api/node")
                return 200, {
                    "ok": True, "contract_version": PPU_FLEET_CONTRACT_VERSION, "node_role": "ppu",
                    "manager_required": False, "sites": status["sites"],
                    "ppu": {**status["ppu"], "ppu_id": "ppu-1", "facility_id": "f", "model": "m",
                            "site_count": len(status["sites"]),
                            "enabled_site_count": len(status["sites"])}}

        self.fleet = FleetAggregator(ManagerConfig(
            request_timeout_s=TIMEOUT, poll_interval_s=TIMEOUT,
            ppus=(PPURegistryEntry(endpoint=self.endpoint, alias="z2"),)), Client)
        self.h.workflow.status_observer = self.fleet
        self.poller = FleetPoller(self.fleet, TIMEOUT)

    def submitted(self):
        assert all(self.gateway.submitted[site].wait(WAIT) for site in (1, 2))

    def seen_running(self):
        """The Fleet has observed the submitted Jobs, as it does within one interval."""
        version, _ = self.fleet.latest_status(self.endpoint)
        for _ in range(2):                         # the second read began after submission
            self.fleet.wait_status(self.endpoint, version, WAIT)
            version, status = self.fleet.latest_status(self.endpoint)
        assert all(row["latest_job"]["state"] in ("queued", "running")
                   for row in status["sites"] if row["site_id"] in (1, 2))

    def job_ids(self):
        return [job["job_id"] for command in self.gateway.commands for job in command["jobs"]]

    def hang_rounds(self, count):
        """Hang until ``count`` whole two-timeout rounds have been judged."""
        assert self.fleet.latest_status(self.endpoint)     # observed well until now
        self.reads.clear()
        self.hung.set()
        deadline = time.monotonic() + WAIT
        while self.reads.count("/api/health/live") < count:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        time.sleep(TIMEOUT)                        # that round's second timeout


@pytest.fixture
def bench(tmp_path):
    bench = Bench(tmp_path)
    bench.poller.start(prime_cache=True)
    assert bench.poller.snapshot()["ppus"][0]["errors"] == []
    yield bench
    bench.hung.clear()
    for event in bench.gateway.release.values():
        event.set()
    bench.poller._stop_event.set()


def test_a_running_job_survives_one_hung_round_and_is_sent_once(bench):
    bench.h.start([one("z2", 1, 2)], retry_limit=3)
    bench.submitted()
    bench.seen_running()
    sent = bench.job_ids()
    bench.hang_rounds(1)
    assert bench.fleet.latest_status(bench.endpoint)       # one such round is within the age limit
    bench.hung.clear()
    batch = bench.h.finish()
    assert batch["outcome"] == "PASS" and batch["counts"]["unknown"] == 0
    assert bench.job_ids() == sent and len(set(sent)) == 2
    assert all(len(unit["attempts"]) == 1 for unit in batch["units"])


def test_a_gateway_that_stays_hung_ends_unknown_and_is_never_resent(bench):
    bench.h.start([one("z2", 1, 2)], retry_limit=3)
    bench.submitted()
    bench.seen_running()
    sent = bench.job_ids()
    bench.hang_rounds(4)                                   # beyond interval + 4 timeouts
    assert bench.h.done.wait(WAIT)
    batch = bench.h.finish()
    assert [unit["outcome"] for unit in batch["units"]] == ["OUTCOME_UNKNOWN"] * 2
    assert bench.h.workflow._unknown_latched("z2") is not None
    bench.hung.clear()
    time.sleep(6 * TIMEOUT)                                # the Gateway answers again
    assert bench.job_ids() == sent and len(set(sent)) == 2


def test_a_hang_before_the_first_observation_of_a_job_never_sends_it_again(bench):
    """The lane then reads the Receipt itself; without an answer the Job is UNKNOWN."""
    bench.h.start([one("z2", 1, 2)], retry_limit=3)
    bench.submitted()
    sent = bench.job_ids()
    bench.hang_rounds(1)
    bench.hung.clear()
    batch = bench.h.finish()
    assert {unit["outcome"] for unit in batch["units"]} <= {"PASS", "OUTCOME_UNKNOWN"}
    assert bench.job_ids() == sent and len(set(sent)) == 2


def test_nothing_is_sent_while_the_gateway_hangs_before_dispatch(bench):
    bench.hang_rounds(1)
    bench.h.start([one("z2", 1, 2)], retry_limit=3)
    assert bench.h.done.wait(WAIT)
    assert {unit["outcome"] for unit in bench.h.finish()["units"]} == {"BLOCKED"}
    assert bench.gateway.commands == []
    bench.hung.clear()
    for event in bench.gateway.release.values():
        event.clear()
    bench.h.done.clear()
    bench.h.started = bench.h.batches.start_batch(with_start(bench.h.workflow, [one("z2", 1, 2)]))
    bench.submitted()
    assert bench.h.finish()["outcome"] == "PASS" and len(bench.job_ids()) == 2


def test_a_submission_lost_in_the_hang_is_unknown_and_sent_once(bench):
    bench.gateway.unknown = {1, 2}                         # the PPU took it; the answer never came
    bench.gateway.before_post = lambda _post: bench.hung.set()
    bench.h.start([one("z2", 1, 2)], retry_limit=3)
    bench.submitted()
    sent = bench.job_ids()
    assert bench.h.done.wait(WAIT)
    batch = bench.h.finish()
    assert [unit["outcome"] for unit in batch["units"]] == ["OUTCOME_UNKNOWN"] * 2
    bench.hung.clear()
    time.sleep(6 * TIMEOUT)
    assert bench.job_ids() == sent and len(set(sent)) == 2
