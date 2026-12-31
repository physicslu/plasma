"""#1774: the PPUs of one Batch make their Resources Active side by side.

Order is controlled with events and barriers; no test measures time.
"""
from __future__ import annotations

import json
import shutil
import threading

import pytest

from plasma_manager.programming_batch import MAX_PREPARING_PPUS, ProgrammingBatchCoordinator

from .test_programming_batch_targets import (
    Coordinators, fpga_switch, one, rig, units_of, with_start)

WAIT_S = 20


def names(count):
    return tuple(f"ppu{index:02d}" for index in range(count))


class OwnUploads(Coordinators):
    """Each PPU gets its own upload; the parent gives every one to the first PPU."""

    def create_upload(self, alias, body):
        return self.per_alias[alias].create_upload(alias, body)

    def append_chunk(self, alias, upload_id, body):
        return self.per_alias[alias].append_chunk(alias, upload_id, body)

    def commit_upload(self, alias, upload_id):
        return self.per_alias[alias].commit_upload(alias, upload_id)


def cold(tmp_path, count, **kw):
    aliases = names(count)
    batches, workflow, gateways, coordinators = rig(tmp_path, aliases=aliases, **kw)
    workflow.coordinator = OwnUploads(coordinators)
    for coord in coordinators.values():
        coord.active_sha = None
    return aliases, batches, workflow, gateways, coordinators


def at_b3(coord, action):
    """Run ``action`` when this PPU gets its B3, before the PPU answers."""
    submit = coord.start_deployment

    def start_deployment(alias, body):
        if "admission_transaction_id" in body:
            action(alias)
        return submit(alias, body)
    coord.start_deployment = start_deployment


def in_thread(threads):
    def spawn(target):
        threads.append(threading.Thread(target=target, daemon=True))
        threads[-1].start()
    return spawn


def watch_reservations(gateways, on_acquire):
    for alias, gateway in gateways.items():
        def relay(method, path, _relay=gateway.relay, _alias=alias, **kwargs):
            if (method == "POST" and path == "/api/resource-reservations"
                    and json.loads(kwargs["body"])["action"] == "acquire"):
                on_acquire(_alias)
            return _relay(method, path, **kwargs)
        gateway.relay = relay


def run(batches, workflow, targets, **extra):
    started = batches.start_batch(with_start(workflow, targets, **extra))
    return batches.status_batch(started["batch"]["batch_id"])["batch"]


@pytest.mark.parametrize("count", [1, 2, 4, 8])
def test_cold_ppus_activate_together_and_every_one_ends_before_a_reservation(tmp_path, count):
    aliases, batches, workflow, gateways, coordinators = cold(tmp_path, count)
    together = threading.Barrier(count)
    active_at_acquire, order = [], []
    for coord in coordinators.values():
        # Passes only when all PPUs are inside their B3 at the same time.
        at_b3(coord, lambda _alias: together.wait(WAIT_S))

    def acquired(alias):
        order.append(alias)
        active_at_acquire.append(all(c.active_sha for c in coordinators.values()))
    watch_reservations(gateways, acquired)
    batch = run(batches, workflow, [one(alias, 2, 3) for alias in aliases])
    assert batch["outcome"] == "PASS", batch
    assert order == list(aliases)                  # Reservations keep the target order
    assert active_at_acquire == [True] * count     # U1: no Reservation before the last B3
    assert set(batch["resource_activation"]) == set(aliases)
    for alias in aliases:
        assert coordinators[alias].calls.count("B3") == 1
        assert sorted(post["site_id"] for post in gateways[alias].posts) == [2, 3]


def test_never_more_than_the_limit_at_the_same_time(tmp_path):
    count = MAX_PREPARING_PPUS + 3
    aliases, batches, workflow, gateways, coordinators = cold(tmp_path, count)
    lock, full = threading.Lock(), threading.Event()
    inside, most = set(), []

    def enter(alias):
        with lock:
            inside.add(alias)
            most.append(len(inside))
            if len(inside) == MAX_PREPARING_PPUS:
                full.set()
        assert full.wait(WAIT_S)
    for alias, coord in coordinators.items():
        at_b3(coord, enter)
        status = coord.status

        def left(name, _status=status):
            with lock:
                inside.discard(name)
            return _status(name)
        coord.status = left
    batch = run(batches, workflow, [one(alias, 2) for alias in aliases])
    assert batch["outcome"] == "PASS", batch
    assert max(most) == MAX_PREPARING_PPUS
    assert all(coordinators[alias].calls.count("B3") == 1 for alias in aliases)
    assert all(len(gateways[alias].posts) == 1 for alias in aliases)


def test_warm_ppus_send_no_activation(tmp_path):
    aliases = names(8)
    batches, workflow, gateways, coordinators = rig(tmp_path, aliases=aliases)
    batch = run(batches, workflow, [one(alias, 2) for alias in aliases])
    assert batch["outcome"] == "PASS" and "resource_activation" not in batch
    for alias in aliases:
        assert not {"B1_create", "B2", "B3"} & set(coordinators[alias].calls)
        assert len(gateways[alias].posts) == 1


def test_each_ppu_keeps_its_own_result(tmp_path):
    """Refused, UNKNOWN, RECOVERY, silent and healthy PPUs, all in work at once."""
    aliases, batches, workflow, gateways, coordinators = cold(tmp_path, 6)
    failed, lost, unread, recovery, silent, healthy = aliases
    coordinators[failed].b3_final = "failed"
    coordinators[lost].b3_raises = True
    coordinators[unread].status_raises_after_b3 = True
    together = threading.Barrier(6)

    def met(alias, answer):
        def assets(name):
            together.wait(WAIT_S)
            return answer(name)
        return assets

    def no_answer(_name):
        raise TimeoutError("no answer")
    for alias, coord in coordinators.items():
        answer = coord.assets
        if alias == recovery:
            answer = lambda _name: {"state": "RECOVERY_REQUIRED"}
        elif alias == silent:
            answer = no_answer
        first = met(alias, answer)

        def assets(name, _coord=coord, _first=first, _next=answer):
            _coord.assets = _next
            return _first(name)
        coord.assets = assets
    batch = run(batches, workflow, [one(alias, 2) for alias in aliases])
    found = {u["ppu_alias"]: (u["outcome"], u["reason"], u["failure_domain"])
             for u in batch["units"]}
    assert found[failed] == ("BLOCKED", "ADMISSION_B3_FAILED", "TARGET_NOT_READY")
    assert found[lost] == ("BLOCKED", "ADMISSION_B3_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT",
                           "TARGET_TRANSACTION_UNKNOWN")
    assert found[unread] == ("BLOCKED", "ADMISSION_B3_STATE_UNKNOWN_DO_NOT_RESUBMIT",
                             "TARGET_TRANSACTION_UNKNOWN")
    assert found[recovery][:2] == ("BLOCKED", "ADMISSION_PPU_RECOVERY_REQUIRED")
    assert found[silent] == ("BLOCKED", "ADMISSION_PPU_STATE_UNREADABLE_TimeoutError",
                             "TARGET_STATE_UNAVAILABLE")
    assert found[healthy][0] == "PASS"
    for alias in aliases:
        assert coordinators[alias].calls.count("B3") == (alias not in (recovery, silent))
        assert len(gateways[alias].posts) == (alias == healthy)
        assert bool(gateways[alias].reservation_calls) == (alias == healthy)


def test_a_shared_failure_starts_no_further_ppu_and_settles_those_in_work(tmp_path):
    count = MAX_PREPARING_PPUS + 2
    aliases, batches, workflow, gateways, coordinators = cold(tmp_path, count)
    broken, others = aliases[0], aliases[1:MAX_PREPARING_PPUS]
    in_work = threading.Barrier(MAX_PREPARING_PPUS)
    raised = threading.Event()

    def unexpected(_alias):
        in_work.wait(WAIT_S)
        raised.set()
        raise RuntimeError("not a PPU answer")
    coordinators[broken].assets = unexpected

    def hold(_alias):
        in_work.wait(WAIT_S)
        assert raised.wait(WAIT_S)
    for alias in others:
        at_b3(coordinators[alias], hold)
    batch = run(batches, workflow, [one(alias, 2) for alias in aliases])
    assert batch["outcome"] != "PASS"
    assert not any(gateway.posts or gateway.reservation_calls for gateway in gateways.values())
    for alias in others:
        assert coordinators[alias].calls.count("B3") == 1
        assert batch["resource_activation"][alias]["result"] == "PASS"
    for alias in aliases[MAX_PREPARING_PPUS:]:
        assert coordinators[alias].calls == []
    assert batches._control_failure == "SITE_AUTHORITY_UNJUDGEABLE_RuntimeError"


def test_stop_starts_no_further_ppu_and_submits_no_job(tmp_path):
    count, threads = MAX_PREPARING_PPUS + 2, []
    aliases, batches, workflow, gateways, coordinators = cold(
        tmp_path, count, spawn_batch=in_thread(threads))
    in_work, go_on = threading.Barrier(MAX_PREPARING_PPUS + 1), threading.Event()

    def hold(_alias):
        in_work.wait(WAIT_S)
        assert go_on.wait(WAIT_S)
    for coord in coordinators.values():
        at_b3(coord, hold)
    batch_id = batches.start_batch(with_start(
        workflow, [one(alias, 2) for alias in aliases]))["batch"]["batch_id"]
    in_work.wait(WAIT_S)
    batches.request_stop_batch(batch_id, {"stop": "STOP_QUEUING"})
    go_on.set()
    threads[0].join(WAIT_S)
    batch = batches.status_batch(batch_id)["batch"]
    assert not threads[0].is_alive() and batch["finished_at"]
    for alias in aliases[:MAX_PREPARING_PPUS]:
        assert coordinators[alias].calls.count("B3") == 1
        assert batch["resource_activation"][alias]["result"] == "PASS"
    for alias in aliases[MAX_PREPARING_PPUS:]:
        assert not {"B1_create", "B2", "B3"} & set(coordinators[alias].calls)
    assert not any(gateway.posts for gateway in gateways.values())
    for gateway in gateways.values():   # nothing stays reserved
        assert gateway.reservation_calls.count("acquire") == gateway.reservation_calls.count("release")


def test_a_restart_while_ppus_activate_repeats_nothing(tmp_path):
    threads = []
    aliases, batches, workflow, gateways, coordinators = cold(
        tmp_path, 2, spawn_batch=in_thread(threads))
    in_work, go_on = threading.Barrier(3), threading.Event()

    def hold(_alias):
        in_work.wait(WAIT_S)
        assert go_on.wait(WAIT_S)
    for coord in coordinators.values():
        at_b3(coord, hold)
    batch_id = batches.start_batch(with_start(
        workflow, [one(alias, 2) for alias in aliases]))["batch"]["batch_id"]
    in_work.wait(WAIT_S)
    try:
        shutil.copytree(tmp_path, tmp_path.parent / f"{tmp_path.name}-restart")
        before = {alias: list(coordinators[alias].calls) for alias in aliases}
        restored = ProgrammingBatchCoordinator(
            workflow, journal_path=tmp_path.parent / f"{tmp_path.name}-restart" / "batches.json")
        batch = restored.status_batch(batch_id)["batch"]
        assert batch["finished_at"] and batch["outcome"] != "PASS"
        assert {alias: coordinators[alias].calls for alias in aliases} == before
        assert not any(gateway.posts for gateway in gateways.values())
    finally:
        go_on.set()
        threads[0].join(WAIT_S)
    assert not threads[0].is_alive()


def test_two_batches_activate_their_own_ppus_at_once(tmp_path):
    threads = []
    aliases, batches, workflow, gateways, coordinators = cold(
        tmp_path, 4, spawn_batch=in_thread(threads))
    together = threading.Barrier(4)
    for coord in coordinators.values():
        at_b3(coord, lambda _alias: together.wait(WAIT_S))
    ids = [batches.start_batch(with_start(
        workflow, [one(alias, 2) for alias in part]))["batch"]["batch_id"]
        for part in (aliases[:2], aliases[2:])]
    for thread in threads:
        thread.join(WAIT_S)
        assert not thread.is_alive()
    for batch_id, part in zip(ids, (aliases[:2], aliases[2:])):
        batch = batches.status_batch(batch_id)["batch"]
        assert batch["outcome"] == "PASS", batch
        assert set(batch["resource_activation"]) == set(part)
    for alias in aliases:
        assert coordinators[alias].calls.count("B3") == 1 and len(gateways[alias].posts) == 1


def test_fpga_switches_run_together_once_each_before_any_reservation(tmp_path):
    aliases = names(4)
    batches, workflow, gateways, coordinators = rig(tmp_path, aliases=aliases)
    together, switched, seen = threading.Barrier(4), [], []
    for coord in coordinators.values():
        fpga_switch(coord)
        submit = coord.start_deployment

        def start(alias, body, _submit=submit):
            if "plan_transaction_id" in body:
                together.wait(WAIT_S)
                switched.append(alias)
            return _submit(alias, body)
        coord.start_deployment = start
    watch_reservations(gateways, lambda _alias: seen.append(len(switched)))
    batch = run(batches, workflow, [one(alias, 2) for alias in aliases])
    assert units_of(batch) == [(alias, 2, "PASS", "FINISHED") for alias in aliases]
    assert sorted(switched) == list(aliases) and seen == [4] * 4
    assert all(batch["resource_activation"][alias]["fpga_load"] is True for alias in aliases)
