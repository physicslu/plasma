"""Bootstrap upload retention (Gate 1 #1581), Host-only.

Uploads that no Bootstrap record names and whose retention expired are pruned
before a new upload; unreadable records prune nothing and a prune failure
never fails the upload.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from .ppu_control_plane_fixture import control_plane_or_script

from .test_ppu_bootstrap_request_auth import UPLOAD, _signed, ppu  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[3]


def _load(name: str, file_name: str):
    spec = importlib.util.spec_from_file_location(name, control_plane_or_script(file_name))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


service = _load("ppu_bootstrap_service_retention", "ppu-bootstrap-service.py")
NOW = 1_800_000_000.0
HOUR = 3600.0


def _paths(tmp_path: Path):
    paths = service.ServicePaths(state_root=tmp_path / "state")
    paths.uploads_root.mkdir(parents=True)
    os.chmod(paths.state_root, 0o700)
    return paths


def _private_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(0o600)


def _upload(paths, upload_id: str, *, state: str = "committed", age_s: float = 2 * HOUR,
            now: float = NOW) -> str:
    root = paths.uploads_root
    meta = {"schema_version": 1, "upload_id": upload_id, "state": state,
            "size": 4, "sha256": "ab" * 32, "received_bytes": 4}
    files = [root / f"{upload_id}.json"]
    (root / f"{upload_id}.json").write_text(json.dumps(meta), encoding="utf-8")
    if state == "committed":
        for suffix, data in ((".tar.gz", b"PK.."), (".tar.gz.sha256", b"ab  x\n")):
            (root / f"{upload_id}{suffix}").write_bytes(data)
            files.append(root / f"{upload_id}{suffix}")
    else:
        (root / f"{upload_id}.part").write_bytes(b"PK")
        files.append(root / f"{upload_id}.part")
    for file in files:
        os.utime(file, (now - age_s, now - age_s))
    return upload_id


def _ids(paths) -> set[str]:
    return {name.split(".")[0] for name in os.listdir(paths.uploads_root)}


def _api_record(paths, upload_id: str, state: str = "succeeded") -> None:
    _private_json(paths.deployment_record, {
        "schema_version": 1, "transaction_id": "t" * 32, "upload_id": upload_id, "state": state})


def _journal(paths, artifact: str) -> None:
    _private_json(paths.coordinator_journal, {
        "schema_version": 1, "transaction_id": "j1", "sequence": 3,
        "state": "asset_set_active", "release_artifact": artifact})


def test_unreferenced_expired_uploads_are_pruned_and_all_files_removed(tmp_path):
    paths = _paths(tmp_path)
    old = _upload(paths, "a" * 32)
    stale_part = _upload(paths, "b" * 32, state="receiving", age_s=25 * HOUR)
    assert service.prune_uploads(paths, now=NOW) == [old, stale_part]
    assert os.listdir(paths.uploads_root) == []


@pytest.mark.parametrize("record_state", ["succeeded", "admitted", "recovery_required", "running"])
def test_r1_deployment_record_upload_is_kept_in_any_state(tmp_path, record_state):
    paths = _paths(tmp_path)
    kept = _upload(paths, "a" * 32, age_s=30 * 24 * HOUR)
    gone = _upload(paths, "b" * 32)
    _api_record(paths, kept, record_state)
    assert service.prune_uploads(paths, now=NOW) == [gone]
    assert _ids(paths) == {kept}


def test_r2_coordinator_journal_artifact_is_kept(tmp_path):
    paths = _paths(tmp_path)
    kept = _upload(paths, "c" * 32)
    gone = _upload(paths, "d" * 32)
    _journal(paths, str(paths.uploads_root / f"{kept}.tar.gz"))
    assert service.prune_uploads(paths, now=NOW) == [gone]
    assert _ids(paths) == {kept}


def test_r2_journal_naming_a_path_outside_uploads_protects_nothing(tmp_path):
    paths = _paths(tmp_path)
    gone = _upload(paths, "c" * 32)
    _journal(paths, f"/var/lib/elsewhere/{gone}.tar.gz")
    assert service.prune_uploads(paths, now=NOW) == [gone]


def test_r3_receiving_upload_is_kept_for_24h_of_inactivity(tmp_path):
    paths = _paths(tmp_path)
    active = _upload(paths, "e" * 32, state="receiving", age_s=23 * HOUR)
    assert service.prune_uploads(paths, now=NOW) == []
    assert service.prune_uploads(paths, now=NOW + 2 * HOUR) == [active]


def test_r4_committed_upload_is_kept_for_the_b2_admission_window(tmp_path):
    paths = _paths(tmp_path)
    fresh = _upload(paths, "f" * 32, age_s=HOUR - 60)
    assert service.UPLOAD_COMMITTED_GRACE_S == service.B2_ADMISSION_TTL_S
    assert service.prune_uploads(paths, now=NOW) == []
    assert service.prune_uploads(paths, now=NOW + 120) == [fresh]


@pytest.mark.parametrize("broken", ["record", "journal"])
def test_unreadable_record_or_journal_prunes_nothing(tmp_path, broken):
    paths = _paths(tmp_path)
    _upload(paths, "a" * 32)
    target = paths.deployment_record if broken == "record" else paths.coordinator_journal
    _private_json(target, {"schema_version": 1})
    target.write_text("{not json", encoding="utf-8")
    with pytest.raises(service.BootstrapServiceError):
        service.prune_uploads(paths, now=NOW)
    assert _ids(paths) == {"a" * 32}


def test_foreign_names_directories_and_symlinks_are_untouched(tmp_path):
    paths = _paths(tmp_path)
    root = paths.uploads_root
    gone = _upload(paths, "a" * 32)
    linked = _upload(paths, "b" * 32)
    (root / f"{linked}.tar.gz").unlink()
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"keep")
    (root / f"{linked}.tar.gz").symlink_to(outside)
    (root / "README").write_text("operator note")
    (root / ("c" * 32 + ".part")).mkdir()
    old = NOW - 48 * HOUR
    for name in ("README", "c" * 32 + ".part"):
        os.utime(root / name, (old, old))
    assert service.prune_uploads(paths, now=NOW) == [gone]
    assert sorted(os.listdir(root)) == sorted(
        ["README", "c" * 32 + ".part", f"{linked}.json", f"{linked}.tar.gz",
         f"{linked}.tar.gz.sha256"])
    assert outside.read_bytes() == b"keep"


def test_orphan_files_without_metadata_follow_the_24h_rule(tmp_path):
    paths = _paths(tmp_path)
    orphan = _upload(paths, "a" * 32)
    (paths.uploads_root / f"{orphan}.json").unlink()
    assert service.prune_uploads(paths, now=NOW) == []
    assert service.prune_uploads(paths, now=NOW + 23 * HOUR) == [orphan]
    assert os.listdir(paths.uploads_root) == []


def test_missing_uploads_directory_is_a_noop(tmp_path):
    paths = service.ServicePaths(state_root=tmp_path / "state")
    assert service.prune_uploads(paths, now=NOW) == []


def test_owner_skips_during_deployment_and_never_raises(tmp_path, capsys):
    paths = _paths(tmp_path)
    _upload(paths, "a" * 32, age_s=time.time() - NOW + 2 * HOUR)
    running = threading.Thread(target=threading.Event().wait, args=(5,), daemon=True)
    running.start()
    owner = SimpleNamespace(bootstrap_paths=paths, deployment_thread=running)
    assert service.BootstrapHTTPServer.prune_stale_uploads(owner) == []
    assert _ids(paths) == {"a" * 32}

    owner.deployment_thread = None
    paths.deployment_record.write_text("{broken", encoding="utf-8")
    paths.deployment_record.chmod(0o600)
    assert service.BootstrapHTTPServer.prune_stale_uploads(owner) == []
    assert "upload prune skipped" in capsys.readouterr().err
    assert _ids(paths) == {"a" * 32}


def test_new_upload_request_prunes_stale_and_keeps_referenced(ppu):  # noqa: F811
    server, paths = ppu
    paths.uploads_root.mkdir(parents=True, exist_ok=True)
    now = time.time()
    stale = _upload(paths, "a" * 32, now=now)
    kept = _upload(paths, "b" * 32, now=now)
    fresh = _upload(paths, "c" * 32, age_s=60, now=now)
    _api_record(paths, kept)
    status, raw, _headers, _header, _context = _signed(server.server_port, "POST",
                                                       "/v1/uploads", UPLOAD)
    assert status == 201, raw
    created = json.loads(raw)["upload"]["upload_id"]
    assert _ids(paths) == {kept, fresh, created}
    assert stale not in _ids(paths)
