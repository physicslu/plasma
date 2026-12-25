"""#1845: Binding admission compares the Active Set with the Reservation's own.

A change or damage found at admission isolates the PPU. The 30 s renewal reads
no Bundle (POLL-01): it proves the lock, the next Job admission the content.
Host-only.
"""
from __future__ import annotations

import asyncio
import json
import os
import time

import pytest

from plasma_core.errors import ErrorCode, PlasmaError
from plasma_opf import bundle_v3

from .test_c3_rest_flash_cycle import run, short_tmp
from .test_ofe1b_resource_reuse_job_image import FW_A, c3_route, job_body, route_stack, submit
from .test_pal01_p1_p2a import _count_verifications, _writable
from .test_runtime_activation import _m3_b3_refused, _m3_job, _m3_manager, _m3_outcome

CHANGED = ("RECOVERY_REQUIRED", "RESERVED_RESOURCE_IDENTITY_CHANGED")


def state(manager):
    snapshot = manager.resource_reservation_snapshot()
    return snapshot["state"], snapshot.get("reason")


async def refused(manager, request, match="reserved Resource identity changed"):
    with pytest.raises(PlasmaError, match=match) as denied:
        await manager.enqueue(request)
    assert denied.value.code is ErrorCode.PPU_BUSY
    assert request.job_id not in manager.registry._jobs
    assert all(worker.queue.empty() for worker in manager.workers.values())
    return denied.value


def test_generation_edit_of_the_real_active_set_is_refused_before_hardware():
    async def scenario():
        with short_tmp() as folder:
            stack, _built = route_stack(folder)
            async with stack:
                manager = stack.manager
                body = job_body(bundle_v3.resource_set_descriptor(c3_route()), FW_A)
                await stack.reserved(body)
                pointer = _writable(stack.opf["product_root"] / "assets/active.json")
                original = pointer.read_text()
                record = json.loads(original)
                pointer.write_text(json.dumps({**record, "generation": record["generation"] + 1}))
                _status, answer = await submit(stack, body)
                assert "reserved Resource identity changed" in json.dumps(answer), answer
                assert stack.sim.argvs == []
                assert state(manager) == CHANGED
                saved = json.loads(manager._reservation_path.read_text())
                assert (saved["state"], saved["reason"], saved["unproven_job_ids"]) == (*CHANGED, [])
                assert manager.execution_lease_snapshot()["busy"] is False
                # Restoring the pointer does not lift the isolation by itself.
                pointer.write_text(original)
                _status, answer = await submit(stack, body)
                assert "RECOVERY_REQUIRED" in json.dumps(answer)
                assert stack.sim.argvs == []
    run(scenario())


@pytest.mark.parametrize("change", [
    {"generation": 9}, {"asset_set_sha256": "a" * 64}, {"resource_set_sha256": "b" * 64}])
def test_any_changed_identity_isolates_and_needs_explicit_recovery(tmp_path, monkeypatch, change):
    async def scenario():
        manager, identity, expected = _m3_manager(tmp_path)
        await manager.start()
        try:
            token = manager.resource_reservation("acquire", owner_id="batch-1",
                                                 expected=expected)["token"]
            first = await manager.enqueue(_m3_job(identity, 1, token=token))
            assert first.state.value == "success"  # unchanged identity: admitted
            deadline = manager._reservation["deadline"]
            await manager.enqueue(_m3_job(identity, 2, token=token))
            assert manager._reservation["deadline"] == deadline  # admission never renews

            resolve = manager._resolve_active_resources
            monkeypatch.setattr(manager, "_resolve_active_resources",
                                lambda: {**resolve(), **change})
            await refused(manager, _m3_job(identity, 1, token=token))
            monkeypatch.undo()
            assert state(manager) == CHANGED
            assert manager.resource_reservation_snapshot()["unproven_job_ids"] == []
            # The Batch now cannot close cleanly.
            with pytest.raises(PlasmaError, match="RECOVERY_REQUIRED"):
                manager.resource_reservation("release", owner_id="batch-1", token=token)
            await refused(manager, _m3_job(identity, 2, token=token), "RECOVERY_REQUIRED")
            assert _m3_b3_refused(manager)
            manager.recover_resource_reservation(
                manager.resource_reservation_snapshot()["recovery_id"])
            assert manager.resource_reservation("acquire", owner_id="batch-2",
                                                expected=expected)["state"] == "ACTIVE"
        finally:
            await manager.shutdown()

    asyncio.run(scenario())


def test_other_jobs_without_proof_are_named_but_not_the_refused_one(tmp_path, monkeypatch):
    async def scenario():
        manager, identity, expected = _m3_manager(tmp_path)
        await manager.start()
        token = manager.resource_reservation("acquire", owner_id="batch-1", expected=expected)["token"]
        _m3_outcome(manager, "job-unproven", "outcome_unknown")
        resolve = manager._resolve_active_resources
        monkeypatch.setattr(manager, "_resolve_active_resources",
                            lambda: {**resolve(), "generation": 9})
        error = await refused(manager, _m3_job(identity, 1, token=token))
        assert error.context["resource_reservation"]["unproven_job_ids"] == ["job-unproven"]
        await manager.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("event", ["isolated", "expired"])
def test_change_while_the_job_is_in_admission_is_still_refused(tmp_path, monkeypatch, event):
    """Another Job isolates the PPU, or the TTL lapses, during verification."""
    async def scenario():
        manager, identity, expected = _m3_manager(tmp_path)
        await manager.start()
        token = manager.resource_reservation("acquire", owner_id="batch-1", expected=expected)["token"]
        resolve = manager._resolve_active_resources
        loop = asyncio.get_running_loop()

        def during():
            if event == "expired":
                manager._reservation["deadline"] = 0.0
                return {**resolve(), "generation": 9}
            monkeypatch.setattr(manager, "_resolve_active_resources",
                                lambda: {**resolve(), "generation": 9})
            asyncio.run_coroutine_threadsafe(  # verification runs in a thread
                refused(manager, _m3_job(identity, 2, token=token)), loop).result(10)
            return resolve()

        monkeypatch.setattr(manager, "_resolve_active_resources", during)
        await refused(manager, _m3_job(identity, 1, token=token),
                "RECOVERY_REQUIRED" if event == "isolated" else "identity changed")
        assert state(manager) == CHANGED
        await manager.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("renewed", [True, False])
@pytest.mark.parametrize("damage", ["content", "missing", "extra", "pointer"])
def test_the_next_job_refuses_and_isolates_damaged_reserved_resources(monkeypatch, damage, renewed):
    """Real Active Set and REST submission, whether or not a renewal ran before."""
    async def scenario():
        with short_tmp() as folder:
            stack, _built = route_stack(folder)
            async with stack:
                manager = stack.manager
                body = await stack.reserved(job_body(bundle_v3.resource_set_descriptor(c3_route()), FW_A))
                held, root = manager._reservation, stack.opf["product_root"]
                if damage == "pointer":
                    pointer = _writable(root / "assets/active.json")
                    record = json.loads(pointer.read_text())
                    pointer.write_text(json.dumps({**record, "generation": record["generation"] + 1}))
                else:
                    packages = root / "assets/staged" / held["asset_set_sha256"] / "payload/packages"
                    victim = _writable(next(packages.rglob("*.json")))
                    os.chmod(victim.parent, 0o755)
                    if damage == "content":  # same size and mtime
                        info, raw = victim.stat(), bytearray(victim.read_bytes())
                        raw[-2] = 32 if raw[-2] != 32 else 9
                        victim.write_bytes(bytes(raw))
                        os.utime(victim, ns=(info.st_atime_ns, info.st_mtime_ns))
                    elif damage == "missing":
                        victim.unlink()
                    else:
                        (victim.parent / "extra.txt").write_text("x")
                if renewed:
                    calls = _count_verifications(stack, monkeypatch)
                    held["deadline"] = time.monotonic() + 5
                    manager.resource_reservation(
                        "check", owner_id=held["owner_id"], token=held["token"])
                    assert not calls and held["deadline"] > time.monotonic() + 80
                status, answer = await submit(stack, body)
                # Each Job is refused by name: the Manager never reads UNKNOWN.
                assert status == 202, answer
                assert [item["accepted"] for item in answer["admissions"]] == [False]
                assert stack.sim.argvs == []
                assert state(manager) == (CHANGED if damage == "pointer" else (
                    "RECOVERY_REQUIRED", "RESERVED_RESOURCE_IDENTITY_UNVERIFIABLE"))
                assert manager.execution_lease_snapshot()["busy"] is False
                with pytest.raises(PlasmaError):
                    manager.acquire_asset_set_quiesce()
    run(scenario())


def test_one_failed_read_that_recovers_neither_refuses_nor_isolates(monkeypatch):
    async def scenario():
        with short_tmp() as folder:
            stack, _built = route_stack(folder)
            async with stack:
                manager = stack.manager
                body = await stack.reserved(job_body(bundle_v3.resource_set_descriptor(c3_route()), FW_A))
                resolver, reads = manager._resolve_active_resources, []

                def once():
                    reads.append(1)
                    if len(reads) == 1:
                        raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED, "transient")
                    return resolver()

                monkeypatch.setattr(manager, "_resolve_active_resources", once)
                status, answer = await submit(stack, body)
                assert status == 202 and answer["state"] == "success" and len(reads) >= 2, answer
                assert manager.resource_reservation_snapshot()["state"] == "ACTIVE"
    run(scenario())


def test_a_renewal_still_proves_owner_token_ttl_and_runtime(tmp_path):
    manager, _identity, expected = _m3_manager(tmp_path)
    held = manager.resource_reservation("acquire", owner_id="batch-1", expected=expected)
    check = lambda owner, token: manager.resource_reservation(  # noqa: E731
        "check", owner_id=owner, token=token)
    assert check("batch-1", held["token"]) == held and held["ttl_s"] == 90
    for owner, token in (("batch-2", held["token"]), ("batch-1", "0" * 32), ("batch-1", None)):
        with pytest.raises(PlasmaError, match="expired or owner/token changed"):
            check(owner, token)
    restarted, *_ = _m3_manager(tmp_path)
    with pytest.raises(PlasmaError, match="RECOVERY_REQUIRED"):
        restarted.resource_reservation("check", owner_id="batch-1", token=held["token"])
    manager._reservation["deadline"] = time.monotonic() - 1
    with pytest.raises(PlasmaError):
        check("batch-1", held["token"])
