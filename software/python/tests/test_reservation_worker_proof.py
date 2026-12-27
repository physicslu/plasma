"""#1956 PR A: the Site Worker's live proof ends an isolation, nobody else's guess does."""
import asyncio
import threading
import time

import pytest

from plasma_core.enums import JobState
from plasma_core.errors import PlasmaError
from plasma_core.models import new_job_id

from . import test_ppu_stage_c3_site_worker as c3
from .test_receipt_unreadable import receipt, unreadable
from .test_runtime_activation import _m3_b3_refused, _m3_job, _m3_manager, _m3_outcome

CLEAN = {"epoch": "e" * 32, "supported_sites": [1, 2], "sessions": [], "sealed_sites": [],
         "admission_record_sites": [], "not_ready": None}
UNSAFE = {
    "session": {"sessions": [{"job_id": "job-old", "sites": [1], "owner_kind": "job"}]},
    "session-of-a-sealed-site": {"sealed_sites": [2], "sessions": [{"job_id": "j", "sites": [2]}]},
    "root-admission": {"admission_record_sites": [1]},
    "root-admission-beside-a-seal": {"sealed_sites": [2], "admission_record_sites": [1, 2]},
    "seal-of-an-unknown-site": {"sealed_sites": [9]},
    "not-ready": {"not_ready": "MISSING"},
    "sealed-and-not-ready": {"sealed_sites": [2], "not_ready": "MISSING"},
    "no-epoch": {"epoch": None},
    "empty-epoch": {"epoch": ""},
    "site-not-served": {"supported_sites": [1]},
    "malformed": {"sealed_sites": None},
}


def state(manager):
    return manager.resource_reservation_snapshot()["state"]


def physical(manager, answer):
    """Real Sites as the Site Worker sees them; ``answer`` is its status or an error."""
    for site in manager._site_configs.values():
        site.interface = "openocd"

    def read(_timeout_s):
        if isinstance(answer, BaseException):
            raise answer
        return answer
    manager._site_worker_status_reader = read


def acquire(manager, expected, owner="batch-1"):
    return manager.resource_reservation("acquire", owner_id=owner, expected=expected)["token"]


def isolate(tmp_path, kind="outcome_unknown"):
    manager, identity, expected = _m3_manager(tmp_path)
    token = acquire(manager, expected)
    _m3_outcome(manager, "job-bad", kind)
    with pytest.raises(PlasmaError, match="recovery required"):
        manager.resource_reservation("release", owner_id="batch-1", token=token)
    return manager, identity, expected


def log(manager):
    manager.server_log.flush()
    return manager.server_log.path.read_text()


def test_release_succeeds_on_the_workers_proof_and_keeps_the_job_result(tmp_path) -> None:
    manager, _identity, expected = _m3_manager(tmp_path)
    physical(manager, CLEAN)
    token = acquire(manager, expected)
    _m3_outcome(manager, "job-bad", "outcome_unknown")
    before = manager.registry._jobs["job-bad"].result
    assert manager.resource_reservation("release", owner_id="batch-1", token=token)["state"] == "RELEASED"
    assert state(manager) == "NONE" and not manager.reservation_path.exists()
    assert not _m3_b3_refused(manager)
    assert manager.registry._jobs["job-bad"].result is before and before.state is JobState.FAILED
    text = log(manager)
    assert "SITE_WORKER:" + CLEAN["epoch"] in text and "job-bad" in text
    assert acquire(manager, expected, "batch-2")


@pytest.mark.parametrize("answer", [
    *(pytest.param({**CLEAN, **change}, id=name) for name, change in UNSAFE.items()),
    *(pytest.param({k: v for k, v in CLEAN.items() if k != key}, id="without-" + key) for key in CLEAN),
    pytest.param(None, id="nothing"), pytest.param(TimeoutError("late"), id="late"),
    pytest.param(ConnectionRefusedError(), id="down")])
def test_anything_less_than_a_full_proof_stays_isolated(tmp_path, answer) -> None:
    manager, _identity, expected = isolate(tmp_path)
    physical(manager, answer)
    for _ in range(2):
        manager.settle_expired_reservation()
        assert state(manager) == "RECOVERY_REQUIRED" and _m3_b3_refused(manager)
    with pytest.raises(PlasmaError, match="RECOVERY_REQUIRED"):
        acquire(manager, expected, "batch-2")
    assert not manager.reservation_path.exists()  # the isolation is in memory
    physical(manager, CLEAN)  # the cause has ended
    assert acquire(manager, expected, "batch-2")


BAD_SITE_IDS = [True, False, 2.0, 1.5, "2", "", 0, -1, None, [2], {"site": 2}]
PLACES = {  # everything else in each answer is a full proof
    "sealed": lambda bad: {"sealed_sites": [bad]},
    "sealed-beside-a-good-one": lambda bad: {"sealed_sites": [2, bad]},
    "root-record": lambda bad: {"sealed_sites": [1, 2], "admission_record_sites": [bad]},
    "served": lambda bad: {"supported_sites": [1, 2, bad]},
    "served-instead": lambda bad: {"supported_sites": [bad, 1 if bad in (2.0, "2") else 2]},
    "provider": lambda bad: {"provider_adapters": [{"supported_sites": [bad]}]},
}


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("bad", BAD_SITE_IDS, ids=repr)
def test_a_malformed_site_id_proves_nothing(tmp_path, place, bad) -> None:
    """True == 1 and 2.0 == 2 in Python: a set alone would take them for Sites."""
    malformed_status(tmp_path, PLACES[place](bad))


@pytest.mark.parametrize("key", ["sealed_sites", "admission_record_sites", "supported_sites", "sessions",
                                 "provider_adapters"])
@pytest.mark.parametrize("value", [None, {}, {1: "x", 2: "x"}, "12", 1, True, (1, 2)], ids=repr)
def test_a_site_list_that_is_no_list_proves_nothing(tmp_path, key, value) -> None:
    if key == "provider_adapters" and value == {}:
        value = {"supported_sites": [1]}
    malformed_status(tmp_path, {"sealed_sites": [1, 2], key: value})


def malformed_status(tmp_path, change) -> None:
    manager, _identity, expected = isolate(tmp_path)
    physical(manager, {**CLEAN, "sealed_sites": [2]})
    asked = []
    manager._site_worker_verifier = lambda site, _timeout_s: asked.append(site)
    manager._site_faults = {2: "SAFE_OFF_NOT_VERIFIED"}  # the last good answer
    before = manager.resource_reservation_snapshot()
    assert before["state"] == "RECOVERY_REQUIRED"
    physical(manager, {**CLEAN, **change})
    assert manager._site_worker_proof(1.0) is None
    manager.settle_expired_reservation()
    with pytest.raises(PlasmaError, match="RECOVERY_REQUIRED"):
        acquire(manager, expected, "batch-2")
    assert _m3_b3_refused(manager)
    assert manager.resource_reservation_snapshot() == before  # same isolation, same reason
    assert manager._site_faults == {2: "SAFE_OFF_NOT_VERIFIED"}
    if set(change) == {"sealed_sites"}:
        manager.verify_sealed_sites()  # no Site is taken from a malformed list
        assert asked == [] and manager._site_faults == {2: "SAFE_OFF_NOT_VERIFIED"}
    physical(manager, CLEAN)
    assert acquire(manager, expected, "batch-2")


@pytest.mark.parametrize("left", [[], [2]])
def test_a_sealed_site_isolates_only_itself(tmp_path, left) -> None:
    """#1956 PR E: the Site Worker refuses it; the PPU is free for the others."""
    manager, _identity, expected = isolate(tmp_path)
    rows = lambda: {row["site_id"]: row["state"] for row in manager.status()["sites"]}  # noqa: E731
    before = manager.registry._jobs["job-bad"].result
    physical(manager, {**CLEAN, "sealed_sites": [2], "admission_record_sites": left})
    token = acquire(manager, expected, "batch-2")
    assert manager.registry._jobs.pop("job-bad").result is before  # a stub that STATUS cannot list
    assert rows() == {1: "idle", 2: "error"}
    assert manager.ppu_snapshot()["sealed_sites"] == {"2": "SITE_SEALED"}
    manager.resource_reservation("release", owner_id="batch-2", token=token)
    physical(manager, CLEAN)  # verified, or a reboot
    manager._site_worker_proof(1.0)
    assert rows() == {1: "idle", 2: "idle"} and manager.ppu_snapshot()["sealed_sites"] == {}


def test_a_site_that_bypasses_the_worker_is_not_proven_by_it(tmp_path) -> None:
    manager, _identity, _expected = isolate(tmp_path)
    physical(manager, CLEAN)
    manager._site_configs[2].interface = "fpga"
    manager.settle_expired_reservation()
    assert state(manager) == "RECOVERY_REQUIRED"


def test_running_mock_job_cancelled_then_the_next_batch_runs(tmp_path) -> None:
    async def scenario():
        manager, identity, expected = _m3_manager(tmp_path)
        manager._site_worker_status_reader = None
        manager.interfaces[1].default_delay_s = 0.2
        await manager.start()
        try:
            token = acquire(manager, expected)
            request = _m3_job(identity, 1, token=token)
            running = manager.enqueue(request)
            await asyncio.sleep(0.1)
            manager.cancel(request.job_id)
            assert (await running).state is JobState.CANCELLED
            assert manager.resource_reservation(
                "release", owner_id="batch-1", token=token)["state"] == "RELEASED"
            assert manager.registry.get(request.job_id).state is JobState.CANCELLED
            manager.interfaces[1].default_delay_s = 0
            token = acquire(manager, expected)
            assert (await manager.enqueue(_m3_job(identity, 1, token=token))).state is JobState.SUCCESS
            manager.resource_reservation("release", owner_id="batch-1", token=token)
        finally:
            await manager.shutdown()
    asyncio.run(scenario())


def test_real_sites_without_a_worker_are_not_proven(tmp_path) -> None:
    manager, _identity, _expected = isolate(tmp_path)
    physical(manager, CLEAN)
    manager._site_worker_status_reader = None
    manager.settle_expired_reservation()
    assert state(manager) == "RECOVERY_REQUIRED"


def test_a_mock_site_with_failed_safe_off_stays_isolated(tmp_path) -> None:
    manager, _identity, _expected = isolate(tmp_path)
    manager._site_worker_status_reader = None
    manager.interfaces[1].safe_off_fails = True
    manager.settle_expired_reservation()
    assert state(manager) == "RECOVERY_REQUIRED"


def test_a_proof_never_ends_an_isolation_that_came_after_it_was_asked(tmp_path) -> None:
    manager, _identity, _expected = isolate(tmp_path)
    asked, answer = threading.Event(), threading.Event()

    def read(_timeout_s):
        asked.set()
        assert answer.wait(5)
        return CLEAN
    physical(manager, CLEAN)
    manager._site_worker_status_reader = read
    settling = threading.Thread(target=manager.settle_expired_reservation)
    settling.start()
    assert asked.wait(5)
    assert state(manager) == "RECOVERY_REQUIRED"  # STATUS does not wait for the Worker
    with manager._execution_lock:
        manager._isolate(manager._recovery_record({}, "RESERVED_FPGA_IDENTITY_CHANGED"))
    answer.set()
    settling.join(5)
    snapshot = manager.resource_reservation_snapshot()
    assert (snapshot["state"], snapshot["reason"]) == ("RECOVERY_REQUIRED", "RESERVED_FPGA_IDENTITY_CHANGED")


def test_a_running_job_is_never_released_and_the_worker_is_not_asked(tmp_path) -> None:
    manager, _identity, _expected = isolate(tmp_path)
    physical(manager, CLEAN)
    manager._site_worker_status_reader = lambda _t: pytest.fail("asked while a Job runs")
    from plasma_server.site_manager import PPUExecutionLease
    manager._execution_lease = PPUExecutionLease("rest_client", "batch-1", {"job-late"})
    manager.settle_expired_reservation()
    assert state(manager) == "RECOVERY_REQUIRED"


def test_unreadable_receipts_are_not_a_hardware_question(tmp_path) -> None:
    manager, _identity, _expected = _m3_manager(tmp_path)
    physical(manager, CLEAN)
    damaged = receipt(manager, new_job_id())
    with unreadable(damaged):
        manager.output.maintain_receipts()
        manager.settle_expired_reservation()
        manager.settle_expired_reservation()
        snapshot = manager.resource_reservation_snapshot()
        assert (snapshot["state"], snapshot["reason"]) == ("RECOVERY_REQUIRED", "RECEIPT_STORAGE_UNREADABLE")
    restarted, _, _ = _m3_manager(tmp_path)  # readable again
    physical(restarted, CLEAN)
    restarted.output.maintain_receipts()
    restarted.settle_expired_reservation()
    assert state(restarted) == "NONE"


def test_a_record_that_cannot_be_deleted_stays_isolated(tmp_path, monkeypatch) -> None:
    manager, _identity, _expected = isolate(tmp_path)
    physical(manager, CLEAN)
    with monkeypatch.context() as patch:
        patch.setattr(type(manager.reservation_path), "unlink",
                      lambda *_a, **_k: (_ for _ in ()).throw(OSError(30, "read-only")))
        manager.settle_expired_reservation()
        assert state(manager) == "RECOVERY_REQUIRED" and _m3_b3_refused(manager)
    manager.settle_expired_reservation()
    assert state(manager) == "NONE" and not manager.reservation_path.exists()


def test_the_real_worker_core_is_understood(tmp_path) -> None:
    """The reply of the shipped Worker, over its socket, not a copy of its shape."""
    manager, _identity, _expected = isolate(tmp_path / "ppu")
    rig = c3.Rig(tmp_path)
    try:
        physical(manager, CLEAN)
        manager._site_worker_status_reader = lambda timeout_s: rig.client.call(
            "status", _socket_timeout_s=timeout_s)
        child = rig.package(c3.PROBE2)
        session = rig.open(child)
        manager.settle_expired_reservation()
        assert state(manager) == "RECOVERY_REQUIRED"  # a Session is open
        rig.client.close_session(session["session_id"])
        (rig.seals / "site1.sealed").write_text("{}")
        rig.restart()
        manager.settle_expired_reservation()
        assert state(manager) == "NONE"  # sealed across a Worker restart: only that Site
        assert "SITE_WORKER:" + rig.core.epoch in log(manager)
        assert manager.ppu_snapshot()["sealed_sites"] == {"1": "SITE_SEALED"}
        (rig.seals / "site1.sealed").unlink()
        rig.restart()
        started = time.monotonic()
        assert manager._site_worker_proof(1.0) and time.monotonic() - started < 1
        assert manager.ppu_snapshot()["sealed_sites"] == {}
    finally:
        rig.close()
