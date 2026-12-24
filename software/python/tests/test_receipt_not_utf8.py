"""ISO-01 R1: a Receipt that is not UTF-8 is handled like one that is not JSON.

The Runtime starts, the damaged Receipt stays as it is and its Job ID stays
refused; an interrupted Batch still needs recovery. Host-only.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.models import new_job_id
from plasma_server.mock_resources import install_mock_resources
from plasma_server.site_manager import SiteManager

from .test_runtime_activation import _m3_job, _m3_manager

DAMAGE = {"not_json": b"{broken", "not_utf8": b"\xff\xfe\x00{}", "truncated_utf8": b'{"state":"\xe4\xb8'}
FILES = ("job_state.json", "manager-evidence-ack.json", "retired-receipt.json", "result.json")


def receipt(manager, job_id, state="success"):
    directory = manager.output.root / job_id
    directory.mkdir(parents=True)
    body = json.dumps({"job_id": job_id, "site_id": 1, "operation": "programming", "state": state,
                       "finished_at": datetime.now(timezone.utc).isoformat(),
                       "job_binding": {"ppu_id": manager.config.ppu.id}})
    for name in ("job_state.json", "result.json"):
        (directory / name).write_text(body)
    return directory


def content(directory):
    return {path.name: path.read_bytes() for path in directory.iterdir()}


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("damage", DAMAGE.values(), ids=DAMAGE)
def test_runtime_starts_and_the_damaged_id_stays_refused(tmp_path, name, damage):
    async def scenario():
        manager, identity, expected = _m3_manager(tmp_path)
        damaged, healthy = new_job_id(), new_job_id()
        directory = receipt(manager, damaged)
        (directory / name).write_bytes(damage)
        before = content(directory)
        receipt(manager, healthy)
        await manager.start()
        try:
            shown = {item["job_id"] for item in manager.status()["terminal_evidence"]}
            # An unreadable ACK is no ACK: that intact result is still pending.
            assert healthy in shown and (damaged in shown) is (name == "manager-evidence-ack.json")
            token = manager.resource_reservation("acquire", owner_id="batch-1",
                                                 expected=expected)["token"]
            job = _m3_job(identity, 1, token=token)
            with pytest.raises(PlasmaError) as refused:
                manager.enqueue(replace(job, job_id=damaged))
            assert refused.value.code is ErrorCode.DUPLICATE_JOB
            assert (await manager.enqueue(job)).state.value == "success"
            assert manager.resource_reservation("release", owner_id="batch-1",
                                                token=token)["state"] == "RELEASED"
            # Capacity pressure 60 days later, below the replay floor: still kept, still refused.
            output, later = manager.output, datetime.now(timezone.utc) + timedelta(days=60)
            output.max_receipts, output.replay_guard = 1, lambda: True
            newest = "job-" + (later - timedelta(days=1)).strftime("%Y%m%d-%H%M%S") + "-00000009"
            receipt(manager, newest)
            output.maintain_receipts(now=later.timestamp())
            assert content(directory) == before
            with pytest.raises(PlasmaError) as expired:
                output.check_job_admission(damaged, now=later.timestamp())
            assert expired.value.context["job_id_admission"] == "BELOW_REPLAY_FLOOR"
        finally:
            await manager.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("damage", DAMAGE.values(), ids=DAMAGE)
def test_an_interrupted_batch_still_needs_recovery(tmp_path, damage):
    async def scenario():
        before, identity, expected = _m3_manager(tmp_path)
        before.resource_reservation("acquire", owner_id="batch-1", expected=expected)
        (receipt(before, new_job_id(), state="running") / "job_state.json").write_bytes(damage)
        manager = SiteManager(before.config)
        install_mock_resources(manager)
        await manager.start()
        try:
            snapshot = manager.resource_reservation_snapshot()
            assert (snapshot["state"], snapshot["reason"]) == ("RECOVERY_REQUIRED", "RUNTIME_RESTARTED")
            with pytest.raises(PlasmaError, match="RECOVERY_REQUIRED"):
                manager.enqueue(_m3_job(identity, 1))
        finally:
            await manager.shutdown()

    asyncio.run(scenario())


def test_a_damaged_replay_floor_still_prevents_the_start(tmp_path):
    async def scenario():
        manager, _identity, _expected = _m3_manager(tmp_path)
        manager.output.root.mkdir(parents=True, exist_ok=True)
        floor = manager.output.root / "replay-floor.json"
        floor.write_bytes(DAMAGE["not_utf8"])
        with pytest.raises(PlasmaError, match="replay floor is unreadable"):
            await manager.start()
        assert floor.read_bytes() == DAMAGE["not_utf8"]

    asyncio.run(scenario())
