"""R1: a Bundle archive the PPU still keeps is not sent again.

Real Bootstrap HTTP service and real Manager client, Host-only. Reuse only ever
replaces the transfer: the bytes are hashed again, and everything that is not
exactly the wanted archive is uploaded.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from types import SimpleNamespace

import pytest

from .test_bundle_programming_workflow import ALIAS, FakeCoordinator, make
from .test_ppu_bootstrap_request_auth import TOKEN, _manager, _signed, ppu, service  # noqa: F401

DATA = b"PK-one-bundle" * 50
DIGEST = hashlib.sha256(DATA).hexdigest()
HOUR = 3600


@pytest.fixture
def unit(ppu, tmp_path):  # noqa: F811
    server, paths = ppu
    store, coordinator = _manager(tmp_path, server.server_port)
    store.set("z2", server.device_id(), TOKEN, generation=1)

    def end():
        """The DEPLOYMENT an upload began is over; the PPU is IDLE again."""
        server.operation_gate.release(server.operation_gate.read()["owner"]["id"])

    def ask(data=DATA, **fields):
        return coordinator.create_upload("z2", {
            "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), **fields})

    def send(data=DATA):
        code, answer = ask(data)
        assert code == 201
        uid, digest = answer["upload"]["upload_id"], hashlib.sha256(data).hexdigest()
        assert coordinator.append_chunk("z2", uid, {
            "offset": 0, "data_base64": base64.b64encode(data).decode(), "sha256": digest})[0] == 200
        assert coordinator.commit_upload("z2", uid)[0] == 200
        end()
        return uid
    return SimpleNamespace(server=server, paths=paths, ask=ask, send=send, end=end,
                           file=lambda uid, suffix=".tar.gz": paths.uploads_root / (uid + suffix),
                           files=lambda: sorted(os.listdir(paths.uploads_root)))


def test_a_kept_archive_is_offered_again_and_owned_by_the_new_deployment(unit):
    uid = unit.send()
    before = unit.files(), unit.file(uid, ".json").stat().st_mtime_ns
    for _ in range(3):
        code, answer = unit.ask(reuse=True)
        assert code == 200
        assert (answer["upload"]["upload_id"], answer["upload"]["state"],
                answer["upload"]["sha256"]) == (uid, "committed", DIGEST)
        gate = unit.server.operation_gate.read()
        assert gate["operation_state"] == "DEPLOYMENT" and gate["owner"]["upload_id"] == uid
        unit.end()
    # Nothing accumulates, and a reuse does not prolong the retention.
    assert (unit.files(), unit.file(uid, ".json").stat().st_mtime_ns) == before


def damage(unit, uid, kind):
    archive, meta = unit.file(uid), unit.file(uid, ".json")
    archive.chmod(0o600)
    if kind == "changed":
        archive.write_bytes(b"X" + DATA[1:])
    elif kind == "short":
        archive.write_bytes(DATA[:-1])
    elif kind == "missing":
        archive.unlink()
    elif kind == "symlink":
        real = archive.with_name("elsewhere")
        archive.rename(real)
        archive.symlink_to(real)
    elif kind == "meta_unreadable":
        meta.write_text("{")
    elif kind == "not_committed":
        meta.write_text(json.dumps({**json.loads(meta.read_text()), "state": "receiving"}))


@pytest.mark.parametrize("kind", [
    "changed", "short", "missing", "symlink", "meta_unreadable", "not_committed"])
def test_anything_but_the_exact_archive_is_uploaded(unit, kind):
    uid = unit.send()
    damage(unit, uid, kind)
    code, answer = unit.ask(reuse=True)
    assert code == 201 and answer["upload"]["state"] == "receiving"
    assert answer["upload"]["upload_id"] != uid


def test_a_damaged_copy_does_not_hide_a_good_one(unit):
    uids = [unit.send(), unit.send()]
    damage(unit, min(uids), "changed")
    code, answer = unit.ask(reuse=True)
    assert code == 200 and answer["upload"]["upload_id"] == max(uids)


def test_another_archive_of_the_same_size_is_another_bundle(unit):
    unit.send()
    assert unit.ask(DATA[::-1], reuse=True)[0] == 201


@pytest.mark.parametrize("age,code", [(HOUR - 60, 200), (HOUR + 60, 201)])
def test_the_retention_after_the_commit_is_unchanged(unit, age, code):
    uid = unit.send()
    then = time.time() - age
    os.utime(unit.file(uid, ".json"), (then, then))
    assert unit.ask(reuse=True)[0] == code
    assert unit.file(uid).exists() is (code == 200)


def test_only_a_request_for_it_gets_a_reuse(unit):
    uid = unit.send()
    code, answer = unit.ask()
    assert code == 201 and answer["upload"]["upload_id"] != uid


@pytest.mark.parametrize("state,fields", [
    ("IDLE", {"reuse": False}), ("IDLE", {"reuse": 1}), ("RECOVERY", {"reuse": True, "force": True})])
def test_a_malformed_or_forced_reuse_is_refused(unit, state, fields):
    """A Force starts from RECOVERY and always brings its own archive."""
    unit.send()
    if state == "RECOVERY":
        unit.server.operation_gate.transition("RECOVERY", reason="host test")
    body = json.dumps({"size": len(DATA), "sha256": DIGEST, **fields}).encode()
    status, raw, *_ = _signed(unit.server.server_port, "POST", "/v1/uploads", body)
    assert status >= 400 and "upload request fields are invalid" in raw.decode(), raw
    assert unit.server.operation_gate.read()["operation_state"] == state


def test_a_ppu_in_recovery_offers_nothing(unit):
    unit.send()
    unit.server.operation_gate.transition("RECOVERY", reason="host test")
    code, answer = unit.ask(reuse=True)
    assert code >= 400 and "upload" not in answer


def test_a_ppu_without_the_contract_is_never_asked(unit, monkeypatch):
    unit.send()
    monkeypatch.delitem(service.INTERFACE_CONTRACTS, "upload_reuse")
    monkeypatch.setattr(service, "find_committed_upload", lambda *_a, **_k: pytest.fail("asked"))
    assert unit.ask(reuse=True)[0] == 201


@pytest.mark.parametrize("kept,sent", [(None, True), ("", False), ("f" * 64, True)])
def test_the_manager_skips_only_the_transfer(tmp_path, kept, sent):
    """An offered archive with another digest is not taken as this Bundle."""
    coordinator = FakeCoordinator(active_sha=None)
    coordinator.kept_upload = kept
    workflow, _coordinator, _gateway = make(tmp_path, coordinator=coordinator)
    steps = []
    workflow._activate_bundle(ALIAS, SimpleNamespace(archive=DATA, archive_sha256=DIGEST),
                              step=lambda name, result, **fields: steps.append((name, result, fields)))
    assert coordinator.upload_body == {"size": len(DATA), "sha256": DIGEST, "reuse": True}
    transfer = ["B1_chunk", "B1_commit"] if sent else []
    assert [call for call in coordinator.calls if call.startswith("B")] == [
        "B1_create", *transfer, "B2", "B3"]
    assert steps[0][:2] == ("B1_UPLOAD", "PASS") and steps[0][2]["reused"] is not sent
