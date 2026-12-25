"""ISO-01 P1: a Batch reports its Job outcome and its resource closure apart.

A release the PPU did not confirm never changes a Job result, is never resent
and is never hidden behind an all-PASS Batch. Host-only fakes; no device.
"""
from __future__ import annotations

import json

import pytest

from plasma_manager.client import PPUTransportError
from plasma_manager.programming_batch import (RELEASE_NOT_CONFIRMED,
                                              ProgrammingBatchCoordinator)

from .event_log_fixture import lines, stored_journal
from .test_programming_batch_lanes import Harness
from .test_programming_batch_targets import one

RECOVERY = "SAFE_OFF not proven; recovery required"


def on_release(h, alias, answer):
    """Answer this PPU's release requests with ``answer``; returns the count."""
    client = h.workflow.gateway_client_factory(
        h.workflow.registry.record_by_alias(alias).endpoint, 1)
    real, sent = client.relay, []

    def relay(method, path, **kwargs):
        if path == "/api/resource-reservations" and json.loads(kwargs["body"])["action"] == "release":
            sent.append(path)
            return answer()
        return real(method, path, **kwargs)

    client.relay = relay
    return sent


def refused():
    return 409, {}, json.dumps({"ok": False, "error": {
        "error_code": "E4001", "error_type": "PPU_BUSY", "message": RECOVERY,
        "context": {"resource_reservation": {"state": "RECOVERY_REQUIRED"}}}}).encode()


def lost():
    raise PPUTransportError("timed out")


def answered(value):
    return lambda: (200, {}, json.dumps(value).encode())


@pytest.mark.parametrize("answer, reason, detail", [
    (refused, "RESOURCE_RESERVATION_REFUSED", RECOVERY),
    (lost, "PPUTransportError", "timed out"),
    (answered({"reservation": {"state": "ACTIVE"}}), "RESOURCE_RESERVATION_UNTRUSTED", "confirm"),
    (answered([]), "RESOURCE_RESERVATION_REFUSED", "refused"),
    (answered({"ok": False, "error": 5}), "RESOURCE_RESERVATION_REFUSED", "refused"),
], ids=["recovery_required", "answer_lost", "not_released", "malformed", "malformed_error"])
def test_all_pass_batch_names_the_ppu_that_did_not_close(tmp_path, answer, reason, detail):
    h = Harness(tmp_path, (1, 2), aliases=("open", "closed"))
    sent = on_release(h, "open", answer)
    h.start([one("open", 1, 2), one("closed", 1, 2)])
    batch = h.finish()
    # Job truth is untouched ...
    assert batch["outcome"] == "PASS" and batch["counts"]["pass"] == 4
    assert {unit["reason"] for unit in batch["units"]} == {None}
    # ... and the closure is stated apart, for the PPU that owns it.
    assert batch["reason"] == RELEASE_NOT_CONFIRMED
    failed = batch["resource_release"]["open"]
    assert failed["result"] == "NOT_CONFIRMED" and failed["reason"] == reason
    assert detail in failed["detail"]
    assert batch["resource_release"]["closed"] == {
        "result": "RELEASED", "reason": None, "detail": None}
    assert sent == ["/api/resource-reservations"]  # one request, never resent
    assert h.workflow._control_failure is None  # one PPU's fault, not shared
    # Durable, and visible in the Batch end line.
    stored = stored_journal(tmp_path / "batches.json")["batches"][0]
    assert stored["resource_release"] == batch["resource_release"]
    end = next(r for r in lines(tmp_path / "batches.json") if r["event"] == "BATCH.FINISHED")
    assert "PPU open NOT RELEASED" in json.dumps(end) and "PPU closed" not in json.dumps(end)
    assert "WARN" in json.dumps(end)


@pytest.mark.parametrize("state", ["ACQUIRING", "RELEASING", "EXPIRED"])
def test_a_passing_refusal_blocks_one_ppu_of_one_batch(tmp_path, state):
    """#1902: the PPU answers at once while its Reservation changes hands."""
    h = Harness(tmp_path, (1, 2), aliases=("busy", "free"))
    refusals = [json.dumps({"ok": False, "error": {
        "error_code": "E4001", "error_type": "PPU_BUSY", "recoverable": True,
        "message": f"PPU Resource Reservation is {state}"}}).encode()]
    client = h.workflow.gateway_client_factory(h.workflow.registry.record_by_alias("busy").endpoint, 1)
    real = client.relay

    def relay(method, path, **kwargs):
        if path == "/api/resource-reservations" and refusals:
            return 409, {}, refusals.pop()
        return real(method, path, **kwargs)
    client.relay = relay
    h.start([one("busy", 1, 2), one("free", 1, 2)])
    batch = h.finish()
    by_ppu = {alias: [u for u in batch["units"] if u["ppu_alias"] == alias] for alias in ("busy", "free")}
    assert {u["outcome"] for u in by_ppu["free"]} == {"PASS"}
    # Not started, and said so: no Job, no FAIL, no UNKNOWN, no recovery.
    assert {(u["outcome"], u["reason"]) for u in by_ppu["busy"]} == {
        ("BLOCKED", "ADMISSION_RESOURCE_RESERVATION_REFUSED")}
    assert not h.gateways["busy"].posts and not any(u.get("attempts") for u in by_ppu["busy"])
    assert h.workflow._unknown_latched("busy") is None and h.workflow._control_failure is None
    assert "busy" not in batch.get("resource_release", {})  # nothing was held
    h.start([one("busy", 1, 2)])  # the next Batch simply runs
    assert h.finish()["outcome"] == "PASS"


def test_confirmed_release_reads_as_before(tmp_path):
    h = Harness(tmp_path, (1,))
    h.start([one("z2", 1)])
    batch = h.finish()
    assert (batch["outcome"], batch["reason"]) == ("PASS", None)
    assert batch["resource_release"]["z2"]["result"] == "RELEASED"


def test_unknown_job_outcome_keeps_priority_over_the_release(tmp_path):
    h = Harness(tmp_path, (1,))
    on_release(h, "z2", refused)
    h.gateways["z2"].unknown.add(1)
    h.start([one("z2", 1)])
    batch = h.finish()
    assert batch["outcome"] == "OUTCOME_UNKNOWN" and batch["reason"] != RELEASE_NOT_CONFIRMED
    assert batch["resource_release"]["z2"]["result"] == "NOT_CONFIRMED"


def test_lost_reservation_is_not_reported_as_released(tmp_path):
    """The renewal found another identity and dropped the session."""
    h = Harness(tmp_path, (1,))
    h.start([one("z2", 1)])
    assert h.gateways["z2"].submitted[1].wait(10)
    h.workflow._batch_resources.clear()
    batch = h.finish()
    assert batch["resource_release"]["z2"]["reason"] == "RESOURCE_RESERVATION_MISSING"


def test_shared_failure_while_reserving_records_the_earlier_ppu(tmp_path):
    h = Harness(tmp_path, (1,), aliases=("first", "second"))
    on_release(h, "first", refused)
    begin = h.workflow.begin_batch_resource

    def broken(alias, *args, **kwargs):
        if alias == "second":
            raise RuntimeError("unjudgeable")
        return begin(alias, *args, **kwargs)

    h.workflow.begin_batch_resource = broken
    h.start([one("first", 1), one("second", 1)])
    batch = h.finish()
    assert batch["reason"].startswith("SHARED_CONTROL_FAILURE")
    assert batch["resource_release"]["first"]["detail"].endswith(RECOVERY)


def test_manager_restart_never_claims_a_release(tmp_path):
    """The process ended after the last Job and before the release answer."""
    h = Harness(tmp_path, (1,))

    def crash(*_args):
        raise SystemExit

    h.batches._release_resource = crash
    h.start([one("z2", 1)])
    for event in h.gateways["z2"].release.values():
        event.set()
    assert h.done.wait(10)
    h.errors.clear()
    restarted = ProgrammingBatchCoordinator(h.workflow, journal_path=tmp_path / "batches.json")
    batch = restarted.status_batch(h.started["batch"]["batch_id"])["batch"]
    assert batch["state"] == "finished" and batch["outcome"] == "PASS"
    assert batch["resource_release"] == {"z2": {
        "result": "NOT_CONFIRMED", "reason": "MANAGER_RESTARTED", "detail": None}}
