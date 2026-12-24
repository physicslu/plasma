"""ISO-01: a failed Reservation write is contained; an unreadable one is kept.

Write errors are injected at ``os.fsync``, below ``atomic_write_json``, so its
real exception type is exercised. Host-only; they model no real SD card.
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import io
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.models import new_job_id
from plasma_server.site_manager import RESERVATION_FILE

from .test_receipt_unreadable import UNREADABLE, acquire, receipt, state, unreadable
from .test_runtime_activation import _m3_b3_refused, _m3_manager

LOST = ("RECOVERY_REQUIRED", "RESERVATION_STATE_UNREADABLE")


@contextlib.contextmanager
def write_fails(monkeypatch, code=errno.EIO, name=RESERVATION_FILE, log=False):
    real_sync, real_open = os.fsync, io.open

    def fsync(fd):
        if name in os.readlink(f"/proc/self/fd/{fd}"):
            raise OSError(code, os.strerror(code))
        return real_sync(fd)

    def opened(file, mode="r", *args, **kwargs):
        if log and mode == "a" and str(file).endswith("server.log"):
            raise OSError(code, os.strerror(code), str(file))
        return real_open(file, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fsync)
        patch.setattr(io, "open", opened)
        yield


def logged(manager):
    return "".join(path.read_text() for path in manager.config.server.log_root.rglob("server.log"))


@pytest.mark.parametrize("log", [False, True], ids=["log-works", "log-refused"])
@pytest.mark.parametrize("code", [errno.EIO, errno.ENOSPC])
def test_a_reservation_that_is_not_durable_is_refused(tmp_path, monkeypatch, code, log) -> None:
    manager, _identity, expected = _m3_manager(tmp_path)
    with write_fails(monkeypatch, code, log=log):
        with pytest.raises(PlasmaError, match="could not be made durable") as error:
            acquire(manager, expected)
    assert error.value.code is ErrorCode.PPU_BUSY
    assert state(manager) == ("NONE", None)
    text = logged(manager)
    assert ("ppu_resource_reservation_persist_failed" in text
            and f"OSError:{errno.errorcode[code]}" in text) is not log
    assert acquire(manager, expected)  # the disk works again


@pytest.mark.parametrize("log", [False, True], ids=["log-works", "log-refused"])
def test_isolation_holds_when_its_record_cannot_be_written(tmp_path, monkeypatch, log) -> None:
    manager, _identity, expected = _m3_manager(tmp_path)
    damaged = receipt(manager, new_job_id())
    with write_fails(monkeypatch, log=log), unreadable(damaged):
        manager.output.maintain_receipts()
        manager.status()  # the first observation, not only the next one
        assert state(manager) == UNREADABLE
        with pytest.raises(PlasmaError, match="RECOVERY_REQUIRED"):
            acquire(manager, expected, "batch-2")
        assert _m3_b3_refused(manager)
    text = logged(manager)
    assert ("persist_failed" in text) is not log
    assert ("error='EBADMSG'" in text) is not log


def test_a_failed_release_write_is_a_recovery_after_restart(tmp_path, monkeypatch) -> None:
    """The memory state is released; the older record on disk only blocks more."""
    manager, _identity, expected = _m3_manager(tmp_path)
    token = acquire(manager, expected)
    # Nothing pruned yet: release unlinks the file.
    with monkeypatch.context() as patch:
        patch.setattr(type(manager._reservation_path), "unlink",
                      lambda *_a, **_k: (_ for _ in ()).throw(OSError(errno.EROFS, "read-only")))
        assert manager.resource_reservation(
            "release", owner_id="batch-1", token=token)["state"] == "RELEASED"
    assert "OSError:EROFS" in logged(manager)
    restarted, _, _ = _m3_manager(tmp_path)
    assert state(restarted) == ("RECOVERY_REQUIRED", "RUNTIME_RESTARTED")


def test_startup_survives_a_replay_guard_that_cannot_be_written(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        manager, _identity, _expected = _m3_manager(tmp_path)
        old_at = datetime.now(timezone.utc) - timedelta(days=8)
        old = receipt(manager, old_at.strftime("job-%Y%m%d-%H%M%S-00000001"), acked_days_ago=8)
        receipt(manager, new_job_id())  # moves the floor past the old Receipt
        with write_fails(monkeypatch):
            await manager.start()
        assert manager.output.replay_floor() > 0
        assert old.exists() and not manager._reservation_path.exists()  # never pruned unguarded
        assert "ppu_replay_floor_guard_failed" in logged(manager)
        manager.output.maintain_receipts()
        assert not old.exists() and manager._reservation_path.exists()
        await manager.shutdown()
    asyncio.run(scenario())


@pytest.mark.parametrize("damage", ["EIO", "not-json", "not-utf8", "not-an-object"])
def test_an_unreadable_reservation_file_is_kept_until_recovery(tmp_path, monkeypatch, damage) -> None:
    manager, _identity, expected = _m3_manager(tmp_path)
    manager._reservation = manager._recovery_record(
        {"owner_id": "batch-7"}, "RELEASE_SAFE_OFF_NOT_PROVEN", ["job-unproven"])
    manager._persist_reservation(manager._reservation)
    path = manager._reservation_path
    if damage != "EIO":
        path.write_bytes({"not-json": b"{not json", "not-utf8": b"\xff\xfe", "not-an-object": b"[]"}[damage])
    evidence = path.read_bytes()

    def start():
        real = io.open

        def opened(file, *args, **kwargs):
            if damage == "EIO" and str(file) == str(path):
                raise OSError(errno.EIO, "Input/output error", str(file))
            return real(file, *args, **kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(io, "open", opened)
            return _m3_manager(tmp_path)[0]

    first, second = start(), start()  # every restart isolates again
    for restarted in (first, second):
        assert state(restarted) == LOST
        assert path.read_bytes() == evidence
    assert "ppu_resource_reservation_unreadable" in logged(second)
    damaged = receipt(second, new_job_id())
    with unreadable(damaged):  # later damage renews the recovery, not the file
        before = second.resource_reservation_snapshot()["recovery_id"]
        second.output.maintain_receipts()
        snapshot = second.resource_reservation_snapshot()
        assert snapshot["recovery_id"] != before and state(second) == LOST
        assert path.read_bytes() == evidence
    with pytest.raises(PlasmaError, match="RECOVERY_REQUIRED"):
        acquire(second, expected, "batch-2")
    with pytest.raises(PlasmaError):
        second.recover_resource_reservation(before)
    assert path.read_bytes() == evidence
    if damage == "EIO":  # readable again: the original record was not lost
        healthy = _m3_manager(tmp_path)[0].resource_reservation_snapshot()
        assert healthy["reason"] == "RELEASE_SAFE_OFF_NOT_PROVEN"
        assert json.loads(path.read_text())["unproven_job_ids"] == ["job-unproven"]
    second.recover_resource_reservation(snapshot["recovery_id"])
    assert state(second) == ("NONE", None) and acquire(second, expected)
