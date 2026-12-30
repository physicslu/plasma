"""#1871: the evidence ACK backlog of one PPU never stops another PPU.

Real Batch coordinator, workflow and production log; the PPUs are in-process
fakes and a lost ACK is a transport timeout. Host-only; no device.
"""
from __future__ import annotations

import pytest

from plasma_manager import production_log, programming
from plasma_manager.programming import BundleProgrammingWorkflow
from plasma_manager.programming_batch import ProgrammingBatchCoordinator

from .test_programming_batch_targets import one, rig, with_start

BACKLOG = "terminal_evidence_ack_backlog"
LIMIT = 2


class Bench:
    """``bad`` loses every evidence ACK while ``lost`` is set; ``good`` is healthy."""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.batches, self.workflow, self.gateways, _ = rig(
            tmp_path, aliases=("bad", "good"),
            per_alias={a: {"ppu_id": f"ppu-{a}"} for a in ("bad", "good")})
        self.registry = self.workflow.registry.aliases
        self.endpoints = dict(self.registry)
        self.lost, self.acks = True, []
        gateway = self.gateways["bad"]
        real = gateway.relay

        def relay(method, path, **kwargs):
            if path.endswith("/evidence-ack"):
                self.acks.append(path.split("/")[3])
                if self.lost:
                    raise TimeoutError("ACK lost")
            return real(method, path, **kwargs)
        gateway.relay = relay

    def run(self, alias, *sites):
        started = self.batches.start_batch(with_start(self.workflow, [one(alias, *(sites or (2,)))]))
        return self.batches.status_batch(started["batch"]["batch_id"])["batch"]

    def passes(self, alias):
        before = len(self.gateways["good"].posts) + len(self.gateways["bad"].posts)
        batch = self.run(alias)
        assert batch["outcome"] == "PASS", batch["units"]
        assert len(self.gateways["good"].posts) + len(self.gateways["bad"].posts) == before + 1

    def refused(self, alias):
        before = len(self.gateways["good"].posts) + len(self.gateways["bad"].posts)
        batch = self.run(alias)
        assert [(u["outcome"], u["reason"]) for u in batch["units"]] == [("BLOCKED", BACKLOG)]
        assert len(self.gateways["good"].posts) + len(self.gateways["bad"].posts) == before

    def pending(self):
        return {r.receipt["job_id"] for r in self.workflow._runs.values()
                if r.receipt and r.receipt.get("evidence_ack_pending")}

    def fill(self, count=LIMIT):
        for _ in range(count):
            self.passes("bad")
        pending = self.pending()
        assert len(pending) == count
        return pending

    def restart(self):
        w = self.workflow
        self.workflow = BundleProgrammingWorkflow(
            coordinator=w.coordinator, registry=w.registry,
            gateway_client_factory=w.gateway_client_factory, gate=w.gate,
            request_timeout_s=w.request_timeout_s, routes_root=w.routes_root,
            journal_path=w.journal_path, sleep=w.sleep, spawn=w.spawn,
            poll_interval_s=0.0, monotonic=w.monotonic)
        self.batches = ProgrammingBatchCoordinator(
            self.workflow, journal_path=self.tmp_path / "batches.json",
            sleep=lambda _s: None, spawn=lambda target: target(), poll_interval_s=0.0)


@pytest.fixture
def bench(tmp_path, monkeypatch):
    monkeypatch.setattr(programming, "MAX_RUNS_RETAINED", LIMIT)
    return Bench(tmp_path)


def test_a_ppu_at_its_limit_is_refused_and_the_healthy_one_works(bench):
    pending = bench.fill()
    bench.refused("bad")
    for _ in range(LIMIT + 1):
        bench.passes("good")
    assert bench.pending() == pending  # nothing dropped or marked as confirmed
    bench.refused("bad")


def test_the_real_limit_of_64_stops_only_the_failed_ppu(tmp_path):
    bench = Bench(tmp_path)
    assert programming.MAX_RUNS_RETAINED == 64
    pending = bench.fill(64)
    bench.refused("bad")
    bench.passes("good")
    assert bench.pending() == pending


def test_a_removed_ppu_blocks_nobody_and_keeps_its_limit_when_it_returns(bench):
    pending = bench.fill()
    del bench.registry["bad"]
    bench.passes("good")
    bench.workflow.retry_terminal_evidence_acks(bench.endpoints["good"])
    assert bench.pending() == pending  # never sent to another PPU

    bench.registry["bad"] = bench.endpoints["bad"]
    bench.refused("bad")
    bench.passes("good")
    bench.lost = False
    bench.workflow.retry_terminal_evidence_acks(bench.endpoints["bad"])
    assert not bench.pending() and pending <= set(bench.acks)
    bench.passes("bad")


def test_another_ppu_under_the_old_alias_does_not_inherit_the_backlog(bench):
    pending = bench.fill()
    bench.gateways["bad"].ppu_id = "ppu-replacement"
    bench.passes("bad")
    assert pending < bench.pending()


def test_a_new_alias_does_not_reset_the_limit_of_the_same_ppu(bench):
    bench.fill()
    bench.gateways["good"].ppu_id = "ppu-bad"
    bench.refused("good")


@pytest.mark.parametrize("removed", [False, True])
def test_a_manager_restart_keeps_the_backlog_and_its_isolation(bench, removed):
    pending = bench.fill()
    if removed:
        del bench.registry["bad"]
    bench.restart()
    assert bench.pending() == pending
    bench.passes("good")
    bench.registry["bad"] = bench.endpoints["bad"]
    bench.refused("bad")
    bench.lost = False
    bench.workflow.retry_terminal_evidence_acks(bench.endpoints["bad"])
    assert not bench.pending()
    bench.passes("bad")


def test_a_real_shortage_of_disk_space_still_stops_every_ppu(bench):
    pending = bench.fill()
    log = bench.workflow.production_log
    real, log._free_bytes = log._free_bytes, lambda _p: production_log.DEFAULT_MIN_FREE_BYTES - 1
    posts = [len(g.posts) for g in bench.gateways.values()]
    for alias in ("good", "bad"):
        with pytest.raises(programming.ProgrammingError) as caught:
            bench.run(alias)
        assert caught.value.status == 507
    assert [len(g.posts) for g in bench.gateways.values()] == posts
    assert bench.pending() == pending
    log._free_bytes = real
    bench.passes("good")
