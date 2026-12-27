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
    assert ("error='EBADMSG'" in text) is not log


def test_a_failed_release_write_is_tried_again(tmp_path, monkeypatch) -> None:
    """Not confirmed and never free while the record is on disk; then tried again."""
    manager, _identity, expected = _m3_manager(tmp_path)
    token = acquire(manager, expected)
    # Nothing pruned yet: release unlinks the file.
    with monkeypatch.context() as patch:
        patch.setattr(type(manager.reservation_path), "unlink",
                      lambda *_a, **_k: (_ for _ in ()).throw(OSError(errno.EROFS, "read-only")))
        with pytest.raises(PlasmaError, match="could not be ended") as error:
            manager.resource_reservation("release", owner_id="batch-1", token=token)
        assert error.value.code is ErrorCode.PPU_BUSY
        for _ in range(2):
            manager.settle_expired_reservation()
            assert state(manager) == ("EXPIRED", None) and _m3_b3_refused(manager)
        with pytest.raises(PlasmaError, match="EXPIRED"):
            acquire(manager, expected, "batch-2")
    assert "OSError:EROFS" in logged(manager)
    manager.settle_expired_reservation()  # the disk works again
    assert state(manager) == ("NONE", None) and not manager.reservation_path.exists()
    assert not _m3_b3_refused(manager)


@pytest.mark.parametrize("left", ["active", "not-json", "not-utf8", "not-removable"])
def test_the_file_of_a_killed_runtime_never_becomes_a_reservation(tmp_path, monkeypatch, left) -> None:
    """Its token died with that Runtime. If the file cannot be removed, it still
    refuses a manual FPGA load (Root reads it), and the next Batch replaces it."""
    async def scenario():
        killed, _identity, expected = _m3_manager(tmp_path)
        token = acquire(killed, expected)
        path = killed.reservation_path
        assert "token" not in path.read_text()
        if left.startswith("not-") and left != "not-removable":
            path.write_bytes({"not-json": b"{not json", "not-utf8": b"\xff\xfe"}[left])
        manager, _identity, expected = _m3_manager(tmp_path)
        with monkeypatch.context() as patch:
            if left == "not-removable":
                patch.setattr(type(path), "unlink", lambda *_a, **_k: (
                    _ for _ in ()).throw(OSError(errno.EROFS, "read-only")))
            await manager.start()
        try:
            assert path.exists() is (left == "not-removable")
            manager.server_log.flush()
            assert ("persist_failed" in logged(manager)) is (left == "not-removable")
            assert state(manager) == ("NONE", None)
            for action in ("check", "release"):
                with pytest.raises(PlasmaError):
                    manager.resource_reservation(action, owner_id="batch-1", token=token)
            new = acquire(manager, expected, "batch-2")
            assert json.loads(path.read_text())["owner_id"] == "batch-2"
            manager.resource_reservation("release", owner_id="batch-2", token=new)
            assert not path.exists()
        finally:
            await manager.shutdown()
    asyncio.run(scenario())
