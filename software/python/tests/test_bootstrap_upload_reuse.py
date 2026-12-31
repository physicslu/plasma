"""R1: a Bundle archive the PPU still keeps is not sent again.

Real Bootstrap HTTP service and real Manager client, Host-only. Reuse only ever
replaces the transfer: the bytes are hashed again, and everything that is not
exactly the wanted archive is uploaded.
"""
from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import time
from pathlib import Path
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
    return SimpleNamespace(server=server, paths=paths, coordinator=coordinator, ask=ask, send=send, end=end,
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


# --- Free space before an upload (#2050) ------------------------------------

GIB = 1024 ** 3
policy = service._storage_policy()


@pytest.fixture
def disk(monkeypatch):
    """The free space of every disk; an exception: it cannot be read."""
    state = SimpleNamespace(free=2 ** 40)

    def usage(_path):
        if isinstance(state.free, Exception):
            raise state.free
        return SimpleNamespace(total=2 ** 40, used=0, free=state.free)
    monkeypatch.setattr("shutil.disk_usage", usage)
    return state


def _idle(unit):
    return unit.server.operation_gate.read()["operation_state"]


def test_the_policy_is_eight_times_the_size_and_the_floor_of_new_jobs():
    from plasma_core.job_logging import STORAGE_FLOOR_BYTES
    assert sum(policy.UPLOAD_SPACE.values()) == 8 and policy.STORAGE_RESERVE_BYTES == GIB == STORAGE_FLOOR_BYTES


@pytest.mark.parametrize("fields,factor", [({}, 8), ({"reuse": True}, 8), ({"force": True}, 8)])
def test_an_upload_needs_its_space_to_the_byte(unit, disk, fields, factor):
    if "force" in fields:                                          # Force starts from RECOVERY
        unit.server.operation_gate.transition("RECOVERY", reason="host test")
    before, needed = _idle(unit), factor * len(DATA) + GIB
    disk.free = needed - 1
    code, answer = unit.ask(**fields)
    assert (code, answer["ok"], answer["error"]) == (409, False, "bootstrap_request_rejected")
    assert (answer["code"], answer["free_bytes"], answer["required_bytes"]) == (
        "UPLOAD_STORAGE_INSUFFICIENT", needed - 1, needed)
    assert f"free_bytes={needed - 1} required_bytes={needed}" in answer["message"]
    assert _idle(unit) == before and not list(unit.paths.uploads_root.glob("*"))
    disk.free = needed
    assert unit.ask(**fields)[0] == 201


def test_a_kept_archive_is_not_counted_twice(unit, disk):
    uid = unit.send()
    needed = 7 * len(DATA) + GIB
    disk.free = needed - 1
    code, answer = unit.ask(reuse=True)
    assert (code, answer["code"], answer["required_bytes"]) == (409, "UPLOAD_STORAGE_INSUFFICIENT", needed)
    assert _idle(unit) == "IDLE" and unit.file(uid).exists()
    disk.free = needed
    code, answer = unit.ask(reuse=True)
    assert code == 200 and answer["upload"]["upload_id"] == uid


@pytest.mark.parametrize("kept", [False, True])
def test_unreadable_space_refuses_the_upload(unit, disk, kept):
    if kept:
        unit.send()
    disk.free = OSError("no answer")
    code, answer = unit.ask(reuse=True)
    assert (code, answer["code"], answer["free_bytes"]) == (409, "UPLOAD_STORAGE_UNKNOWN", None)
    assert answer["required_bytes"] == (7 if kept else 8) * len(DATA) + GIB and _idle(unit) == "IDLE"


def test_the_size_limit_is_unchanged(unit):
    status, raw, *_ = _signed(unit.server.server_port, "POST", "/v1/uploads", json.dumps(
        {"size": 512 * 1024 * 1024 + 1, "sha256": DIGEST}).encode())
    assert status == 409 and "size must be an integer in range 1..536870912" in raw.decode()


@pytest.mark.parametrize("step", ["create", "chunk", "commit"])
def test_a_write_error_is_answered_and_frees_the_ppu(unit, monkeypatch, step):
    uid = None
    if step != "create":
        uid = unit.ask()[1]["upload"]["upload_id"]
    chunk = {"offset": 0, "data_base64": base64.b64encode(DATA).decode(), "sha256": DIGEST}
    if step == "commit":
        assert unit.coordinator.append_chunk("z2", uid, chunk)[0] == 200

    name = {"create": "_open", "chunk": "_atomic_json", "commit": "_replace"}[step]
    real = getattr(service, name)

    def full(path, *args, **kwargs):
        if Path(path).parent == unit.paths.uploads_root:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(path, *args, **kwargs)
    monkeypatch.setattr(service, name, full)
    code, answer = (unit.ask() if step == "create" else
                    unit.coordinator.append_chunk("z2", uid, chunk) if step == "chunk" else
                    unit.coordinator.commit_upload("z2", uid))
    assert (code, answer["code"], answer["errno"]) == (409, "UPLOAD_STORAGE_WRITE_FAILED", "ENOSPC")
    assert _idle(unit) == "IDLE" and not list(unit.paths.uploads_root.glob("*.part"))
    monkeypatch.undo()
    if uid is not None:                                            # that upload cannot be continued
        assert unit.coordinator.append_chunk("z2", uid, chunk)[1]["code"] == "UPLOAD_NOT_OWNED_BY_DEPLOYMENT"
    unit.send()


class Disk:
    """A folder on a named disk."""
    def __init__(self, name, device, found=True, parent=None):
        self.name, self.device, self.found, self.parent = name, device, found, parent

    exists = lambda self: self.found                               # noqa: E731
    stat = lambda self: SimpleNamespace(st_dev=self.device)        # noqa: E731
    __str__ = lambda self: self.name                               # noqa: E731


@pytest.mark.parametrize("devices,free,refused", [
    ((1, 1, 1), {1: 80 + GIB}, None),                              # one disk: 8 x size, one reserve
    ((1, 1, 1), {1: 79 + GIB}, ("uploads", 80 + GIB)),
    ((1, 2, 2), {1: 10 + GIB, 2: 70 + GIB}, None),                 # uploads on a disk of their own
    ((1, 2, 2), {1: 9 + GIB, 2: 2 ** 40}, ("uploads", 10 + GIB)),
    ((1, 2, 2), {1: 2 ** 40, 2: 69 + GIB}, ("product", 70 + GIB)),
    ((1, 1, 3), {1: 40 + GIB, 3: 40}, None),                       # a temporary disk needs no reserve
    ((1, 1, 3), {1: 2 ** 40, 3: 39}, ("temporary", 40)),
])
def test_each_disk_is_asked_for_what_it_gets(monkeypatch, devices, free, refused):
    uploads, product, temporary = (
        Disk(name, device) for name, device in zip(("uploads", "product", "temporary"), devices))
    missing = Disk("later", None, found=False, parent=product)     # not created yet: its disk is known
    monkeypatch.setattr(policy, "Path", lambda _path: temporary)
    monkeypatch.setattr(policy.shutil, "disk_usage", lambda path: SimpleNamespace(free=free[path.device]))
    answer = policy.storage_refusal("UPLOAD", {uploads: 10, missing: 30}, temporary=40)
    assert (answer and (answer["path"], answer["required_bytes"])) == refused


@pytest.mark.parametrize("where", ["create", "chunk", "commit"])
def test_the_manager_keeps_the_reason_of_a_refused_upload(tmp_path, where):
    coordinator = FakeCoordinator(active_sha=None)
    refusal = {"ok": False, "error": "bootstrap_request_rejected", "message": "UPLOAD_STORAGE_INSUFFICIENT: ...",
               "code": "UPLOAD_STORAGE_INSUFFICIENT", "free_bytes": 5, "required_bytes": 9}
    setattr(coordinator, {"create": "create_upload", "chunk": "append_chunk", "commit": "commit_upload"}[where],
            lambda *_args: (409, refusal))
    workflow, _coordinator, _gateway = make(tmp_path, coordinator=coordinator)
    steps = []
    with pytest.raises(Exception) as failed:
        workflow._activate_bundle(ALIAS, SimpleNamespace(archive=DATA, archive_sha256=DIGEST),
                                  step=lambda name, result, **fields: steps.append((name, result, fields)))
    assert failed.value.reason == {"create": "B1_UPLOAD_REJECTED", "chunk": "B1_CHUNK_REJECTED",
                                   "commit": "B1_COMMIT_REJECTED"}[where]
    assert steps == [("B1_UPLOAD", "FAIL", {key: refusal[key] for key in (
        "code", "message", "free_bytes", "required_bytes")})]


def test_the_manager_keeps_the_reason_of_a_refused_installation(tmp_path):
    coordinator = FakeCoordinator(active_sha=None, b3_final="failed")
    real = coordinator.deployment_record
    storage = {"code": "INSTALL_STORAGE_INSUFFICIENT", "free_bytes": 5, "required_bytes": 9, "path": "/opt/plasma"}
    coordinator.deployment_record = lambda alias: {
        **real(alias), "error_code": storage["code"], "result": {"result": "FAIL", "storage": storage}}
    workflow, _coordinator, _gateway = make(tmp_path, coordinator=coordinator)
    steps = []
    with pytest.raises(Exception, match="B3_FAILED"):
        workflow._activate_bundle(ALIAS, SimpleNamespace(archive=DATA, archive_sha256=DIGEST),
                                  step=lambda name, result, **fields: steps.append((name, result, fields)))
    name, result, fields = steps[-1]
    assert (name, result) == ("B3_ACTIVATE", "FAIL") and fields["code"] == storage["code"]
    assert (fields["free_bytes"], fields["required_bytes"]) == (5, 9)
