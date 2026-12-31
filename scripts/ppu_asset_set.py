#!/usr/bin/env python3
"""Single Active Asset Set contract for the existing PPU Deployment Engine.

A Bundle v3 archive SHA256 is the *exact* Asset Set identity for this
generation. This module adds no independent Installer, daemon, FPGA loader,
code execution or device authority. Activation must run under the existing
Coordinator lock AND a trusted exclusive Runtime/Job quiescence lease.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import re
import socket
import stat
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Collection, Mapping

HEX64 = re.compile(r"[0-9a-f]{64}\Z")
SCHEMA = "plasma.ppu.active-assets.v1"
BUNDLE = "plasma.ppu.bundle.v3"


class AssetSetError(RuntimeError):
    pass


def _m0_timing(event: str, **fields: Any) -> None:
    """Best-effort stderr measurement: never changes verification results."""
    if os.environ.get("PLASMA_M0_TIMING") != "1":
        return
    try:
        sys.stderr.write("PLASMA_M0 " + json.dumps(
            {"event": event, "pid": os.getpid(),
             "thread_id": threading.get_ident(), "monotonic_ns": time.monotonic_ns(),
             **fields},
            sort_keys=True, separators=(",", ":"),
        ) + "\n")
    except (OSError, TypeError, ValueError):
        pass


def _json_file(path: Path, *, max_bytes: int = 65536) -> dict[str, Any]:
    try:
        info = os.lstat(path)
    except (OSError, ValueError) as exc:
        raise AssetSetError("ASSET_SET_FILE_UNTRUSTED") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
        raise AssetSetError("ASSET_SET_FILE_UNTRUSTED")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise AssetSetError("ASSET_SET_JSON_INVALID") from exc
    if not isinstance(value, dict):
        raise AssetSetError("ASSET_SET_JSON_INVALID")
    return value


def _digest(path: Path) -> str:
    started = (time.monotonic()
               if os.environ.get("PLASMA_M0_TIMING") == "1" else None)
    bytes_hashed = 0
    try:
        checksum = hashlib.sha256()
        if path.is_symlink() or not path.is_file():
            raise AssetSetError("ASSET_SET_FILE_UNTRUSTED")
        with path.open("rb") as data:
            for chunk in iter(lambda: data.read(1024 * 1024), b""):
                if started is not None:
                    bytes_hashed += len(chunk)
                checksum.update(chunk)
        return checksum.hexdigest()
    finally:
        if started is not None:
            _m0_timing("ppu_asset_sha256", bytes_hashed=bytes_hashed,
                       duration_ms=round((time.monotonic() - started) * 1000, 3))


def _own_folder(path: Path | str) -> bool:
    """A real folder: no symlink and, on Windows, no reparse point. A junction
    is a folder for ``is_dir`` and ``lstat``, but it leads somewhere else."""
    try:
        info = os.lstat(path)
    except (OSError, ValueError):
        return False
    return stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400


def _root(product_root: Path) -> tuple[Path, Path, Path]:
    if not isinstance(product_root, Path) or not product_root.is_absolute():
        raise AssetSetError("ASSET_SET_ROOT_INVALID")
    root = product_root / "assets"
    staged = root / "staged"
    active = root / "active.json"
    for directory in (product_root, root, staged):
        if os.path.lexists(directory) and not _own_folder(directory):
            raise AssetSetError("ASSET_SET_ROOT_UNTRUSTED")
    if active.is_symlink():
        raise AssetSetError("ASSET_SET_ACTIVE_SYMLINK_DENIED")
    return root, staged, active


def _inventory_fingerprint(root: Path) -> tuple:
    return tuple((str(path.relative_to(root)), info.st_dev, info.st_ino, info.st_mode,
                  info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                 for path in [root, *sorted(root.rglob("*"))] for info in [path.lstat()])


def _declared_file(target: Path, package_id: str, entry: Any, parents: set[str]) -> Path:
    """The staged file that one Manifest entry names: inside its own Package
    and behind no symlinked folder. It reads no content. ``parents`` holds the
    folders of this Set that this caller has already checked."""
    if type(entry) is not dict:
        raise AssetSetError("ASSET_SET_FILE_DESCRIPTOR_INVALID")
    name, checksum, size = entry.get("path"), entry.get("sha256"), entry.get("size")
    if (type(name) is not str
            or not name.startswith("payload/packages/" + package_id + "/")
            or "\\" in name or ".." in name.split("/")
            or type(checksum) is not str or not HEX64.fullmatch(checksum)
            or type(size) is not int or size < 0):
        raise AssetSetError("ASSET_SET_FILE_DESCRIPTOR_INVALID")
    # Reject symlinked intermediate directories BEFORE reading any
    # content; a leaf-only symlink check would be insufficient.
    # One lstat for each folder, on plain text: the list does this for 100 Sets.
    parent = str(target)
    for part in name.split("/")[:-1]:
        parent += "/" + part
        if parent in parents:
            continue
        if not _own_folder(parent):
            raise AssetSetError("ASSET_SET_PARENT_UNTRUSTED")
        parents.add(parent)
    return target / name


def verify_staged(product_root: Path, asset_set_sha256: str, *, _proofs: dict | None = None) -> dict[str, Any]:
    """Independently verify an immutable B3 Set before use or activation.

    This validates exact stored files, not the Console's identity claim.
    B3 already checked the complete original ZIP and device-specific target.
    """
    if type(asset_set_sha256) is not str or not HEX64.fullmatch(asset_set_sha256):
        raise AssetSetError("ASSET_SET_SHA_INVALID")
    _assets, staged, _active = _root(product_root)
    target = staged / asset_set_sha256
    if not _own_folder(target):
        raise AssetSetError("ASSET_SET_NOT_STAGED")
    # Inventory passes a fresh per-request dictionary. Cache only a successful
    # full proof with unchanged filesystem identity; no programming caller uses it.
    key = (str(product_root), asset_set_sha256)
    fingerprint = _inventory_fingerprint(target) if _proofs is not None else None
    if _proofs is not None and key in _proofs and _proofs[key][0] == fingerprint:
        return dict(_proofs[key][1])
    receipt = _json_file(target / "b3-install.json")
    manifest = _json_file(target / "manifest.json")
    if (receipt.get("schema") != "plasma.ppu.b3-install.v1"
            or receipt.get("archive_sha256") != asset_set_sha256
            or receipt.get("manifest_sha256") != _digest(target / "manifest.json")
            or receipt.get("bundle_name") != manifest.get("name")
            or manifest.get("schema") != BUNDLE
            or manifest.get("actions") != ["install", "verify"]
            or type(manifest.get("packages")) is not list
            or not 1 <= len(manifest["packages"]) <= 32):
        raise AssetSetError("ASSET_SET_MANIFEST_OR_RECEIPT_INVALID")
    expected = {"manifest.json", "b3-install.json"}
    for package in manifest["packages"]:
        if type(package) is not dict or type(package.get("id")) is not str:
            raise AssetSetError("ASSET_SET_PACKAGE_INVALID")
        entries = package.get("files")
        if type(entries) is not list or not entries:
            raise AssetSetError("ASSET_SET_PACKAGE_INVALID")
        for entry in entries:
            dest = _declared_file(target, package["id"], entry, set())
            if entry["path"] in expected:
                raise AssetSetError("ASSET_SET_FILE_DESCRIPTOR_INVALID")
            if (dest.is_symlink() or not dest.is_file()
                    or dest.stat().st_size != entry["size"] or _digest(dest) != entry["sha256"]):
                raise AssetSetError("ASSET_SET_FILE_MISMATCH")
            expected.add(entry["path"])
    if receipt.get("files_verified") != len(expected) - 2:
        raise AssetSetError("ASSET_SET_FILE_COUNT_MISMATCH")
    # Deny any extra file, symlink or unexpected filesystem object. One walk
    # both denies and collects: a second walk would only re-read the tree.
    observed = set()
    for item in target.rglob("*"):
        if item.is_symlink():
            raise AssetSetError("ASSET_SET_TREE_SYMLINK_DENIED")
        if item.is_file():
            name = item.relative_to(target).as_posix()
            if name not in expected:
                raise AssetSetError("ASSET_SET_FILE_SET_MISMATCH")
            observed.add(name)
        elif not item.is_dir():
            raise AssetSetError("ASSET_SET_SPECIAL_FILE_DENIED")
    if observed != expected:
        raise AssetSetError("ASSET_SET_FILE_SET_MISMATCH")
    result = {
        "asset_set_sha256": asset_set_sha256,
        "bundle_name": receipt["bundle_name"],
        "bundle_version": receipt["bundle_version"],
        "manifest_sha256": receipt["manifest_sha256"],
        "package_count": len(manifest["packages"]),
        "file_count": receipt["files_verified"],
        "state": "VERIFIED",
    }
    if _proofs is not None:
        if _inventory_fingerprint(target) != fingerprint:
            raise AssetSetError("ASSET_SET_CHANGED_DURING_VERIFICATION")
        _proofs[key] = (fingerprint, dict(result))
    return result


def read_active(product_root: Path, *, _proofs: dict | None = None) -> dict[str, Any]:
    """Report verified Active identity. Never equate ACTIVE with FPGA READY."""
    return _verified_active(product_root, _proofs=_proofs)[0]


def _active_record(active: Path) -> dict[str, Any]:
    record = _json_file(active)
    if (record.get("schema") != SCHEMA
            or type(record.get("generation")) is not int
            or record["generation"] < 1
            or type(record.get("asset_set_sha256")) is not str
            or not HEX64.fullmatch(record["asset_set_sha256"])):
        raise AssetSetError("ASSET_SET_ACTIVE_RECORD_INVALID")
    return record


def _verified_active(product_root: Path, *, _proofs: dict | None = None) -> tuple[dict[str, Any], str | None]:
    """``read_active`` plus the manifest SHA256 its full verification proved.

    The digest is the content identity this very call verified (manifest
    bytes against the B3 receipt, every declared file against the manifest,
    no extra file): never a stat tuple and never a remembered result.
    """
    _assets, _staged, active = _root(product_root)
    if not active.exists():
        return {
            "schema": SCHEMA, "state": "EMPTY",
            "asset_set_sha256": None, "ready": False, "fpga": "NOT_VERIFIED",
        }, None
    record = _active_record(active)
    verified = verify_staged(product_root, record["asset_set_sha256"], _proofs=_proofs)
    return {
        "schema": SCHEMA, "state": "ACTIVE",
        "asset_set_sha256": verified["asset_set_sha256"],
        "generation": record["generation"],
        "ready": False, "fpga": "NOT_VERIFIED",
        "profile": "NOT_VERIFIED",
    }, verified["manifest_sha256"]


def _require_trusted_control_socket(socket_path: Path) -> None:
    if (not isinstance(socket_path, Path) or not socket_path.is_absolute()
            or socket_path.is_symlink() or socket_path.parent.is_symlink()):
        raise AssetSetError("ASSET_SET_CONTROL_SOCKET_UNTRUSTED")
    try:
        node = socket_path.stat()
        directory = socket_path.parent.stat()
    except OSError as exc:
        raise AssetSetError("ASSET_SET_CONTROL_SOCKET_UNAVAILABLE") from exc
    if (not stat.S_ISSOCK(node.st_mode) or node.st_mode & 0o077
            or not stat.S_ISDIR(directory.st_mode) or directory.st_mode & 0o022
            or node.st_uid != directory.st_uid):
        raise AssetSetError("ASSET_SET_CONTROL_SOCKET_UNTRUSTED")



def resolve_active_firmware(
    product_root: Path, *, asset_set_sha256: str, asset_package_id: str,
    profile_package_id: str, asset_sha256: str,
) -> dict[str, Any]:
    """Read verified Firmware bytes from ONE currently Active Bundle v3.

    Caller MUST hold the Runtime's Job reservation/activation-exclusion lease.
    This routine never opens hardware, switches Active Set or authorizes Flash.
    A bundle package ID is not a path and never grants execution permission.
    """
    package_id = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")
    if (type(asset_set_sha256) is not str
            or HEX64.fullmatch(asset_set_sha256) is None
            or type(asset_sha256) is not str
            or HEX64.fullmatch(asset_sha256) is None
            or any(type(v) is not str or package_id.fullmatch(v) is None
                   for v in (asset_package_id, profile_package_id))):
        raise AssetSetError("BUNDLE_FIRMWARE_REFERENCE_INVALID")
    before = read_active(product_root)
    if (before["state"] != "ACTIVE"
            or before["asset_set_sha256"] != asset_set_sha256):
        raise AssetSetError("BUNDLE_FIRMWARE_ACTIVE_SET_MISMATCH")
    stage = product_root / "assets" / "staged" / asset_set_sha256
    manifest = _json_file(stage / "manifest.json")
    matches = [p for p in manifest["packages"] if p["id"] == asset_package_id]
    profiles = [p for p in manifest["packages"] if p["id"] == profile_package_id]
    if (len(matches) != 1 or matches[0]["kind"] != "firmware-asset"
            or len(profiles) != 1 or profiles[0]["kind"] != "programming-profile"
            or profile_package_id not in matches[0]["requires"]):
        raise AssetSetError("BUNDLE_FIRMWARE_PACKAGE_OR_PROFILE_INVALID")
    package = matches[0]
    prefix = f"payload/packages/{asset_package_id}/data/"
    entries = package["files"]
    if (len(entries) != 1 or type(entries[0]) is not dict
            or entries[0]["executable"] is not False):
        raise AssetSetError("BUNDLE_FIRMWARE_FILE_SET_INVALID")
    entry = entries[0]
    filename = entry["path"]
    if (not filename.startswith(prefix)
            or not filename.endswith(".bin")
            or "/" in filename[len(prefix):]
            or not 0 < entry["size"] <= 32 * 1024 * 1024
            or entry["sha256"] != asset_sha256):
        raise AssetSetError("BUNDLE_FIRMWARE_FILE_INVALID")
    path = stage / filename
    if path.is_symlink() or not path.is_file():
        raise AssetSetError("BUNDLE_FIRMWARE_FILE_UNTRUSTED")
    payload = path.read_bytes()
    if (len(payload) != entry["size"]
            or hashlib.sha256(payload).hexdigest() != asset_sha256):
        raise AssetSetError("BUNDLE_FIRMWARE_CONTENT_CHANGED")
    after = read_active(product_root)
    if (after["state"] != "ACTIVE"
            or after["asset_set_sha256"] != asset_set_sha256
            or after["generation"] != before["generation"]):
        raise AssetSetError("BUNDLE_FIRMWARE_ACTIVE_SET_CHANGED")
    return {
        "image": payload,
        "image_name": filename[len(prefix):],
        "image_sha256": asset_sha256,
        "asset_set_sha256": asset_set_sha256,
        "asset_package_id": asset_package_id,
        "profile_package_id": profile_package_id,
    }


RESOURCES_SCHEMA = "plasma.ppu.active-resources.v1"

#: Verified Resource Snapshot (WO-2 F2 M2): the Resource identity DERIVED
#: from one verified content identity, process-local and bounded. It never
#: replaces verification: every lookup first fully re-verifies the Active Set
#: (``verify_staged``), and the key is the manifest SHA256 that verification
#: just proved. The derivation is a pure function of those manifest bytes
#: (every file it reads is pinned by SHA256 in that manifest), so a hit is the
#: value a fresh derivation would return. 0 disables it. Runtime restart
#: empties it; nothing is persisted or rebuilt from metadata.
RESOURCE_SNAPSHOT_MAX = 8
_resource_snapshots: dict[tuple[str, str, str], tuple[dict[str, Any], str]] = {}
_resource_snapshot_lock = threading.Lock()


def read_active_resource_identity(product_root: Path) -> dict[str, Any]:
    """PPU-derived Programming Resource identity of the ONE Active Set (OFE-1B).

    Derived only from the B3-verified staged bytes of the current Active Set
    (``read_active`` -> ``verify_staged``) with the shared OFE-1A
    ``identity_from_manifest``; a Console/Manager Resource claim is never an
    input. Provider and Profile come from the same pinned Set, so Packages of
    different Bundles cannot mix. The Active pointer/generation must be
    unchanged across the derivation. Opens no hardware, switches nothing and
    authorizes nothing: the caller compares it with a Job Binding.

    A Snapshot hit (same product root, Active Set and verified manifest
    SHA256) skips the derivation and therefore its read window: nothing is
    read between this call's full verification and the answer, so the second
    verification that brackets a derivation has nothing left to bracket.
    """
    before, manifest_sha256 = _verified_active(product_root)
    if before["state"] != "ACTIVE":
        raise AssetSetError("ASSET_SET_RESOURCE_NOT_ACTIVE")
    key = (str(product_root), before["asset_set_sha256"], manifest_sha256)
    with _resource_snapshot_lock:
        snapshot = _resource_snapshots.get(key) if RESOURCE_SNAPSHOT_MAX > 0 else None
    if snapshot is not None:
        resource, digest = snapshot
        return {
            "schema": RESOURCES_SCHEMA, "state": "VERIFIED",
            "asset_set_sha256": before["asset_set_sha256"],
            "generation": before["generation"],
            "resource_set": json.loads(json.dumps(resource)),
            "resource_set_sha256": digest,
            "active_set": dict(before),  # the read_active record this call verified
        }
    try:
        from plasma_opf import bundle_v3
    except ImportError as exc:  # Bootstrap control plane does not ship plasma_opf.
        raise AssetSetError("ASSET_SET_RESOURCE_IDENTITY_UNAVAILABLE") from exc
    _assets, staged, _active = _root(product_root)
    target = staged / before["asset_set_sha256"]
    manifest_path = target / "manifest.json"
    # Derive from exactly the manifest bytes verified above, read ONCE: the
    # Snapshot key names them, so a manifest swapped in and back during the
    # derivation can never be stored under it.
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise AssetSetError("ASSET_SET_FILE_UNTRUSTED")
    raw = manifest_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest_sha256:
        raise AssetSetError("ASSET_SET_RESOURCE_ACTIVE_SET_CHANGED")
    manifest = json.loads(raw)  # verified above as a JSON object
    # verify_staged already pinned every declared file by size/SHA256 and
    # denied symlinked parents; only manifest-declared paths may be read.
    declared = {entry["path"] for package in manifest["packages"]
                for entry in package["files"]}

    def read_file(path: str) -> bytes:
        if path not in declared:
            raise AssetSetError("ASSET_SET_RESOURCE_FILE_UNDECLARED")
        location = target / path
        if location.is_symlink() or not location.is_file():
            raise AssetSetError("ASSET_SET_FILE_UNTRUSTED")
        return location.read_bytes()

    try:
        resource, _image = bundle_v3.identity_from_manifest(manifest, read_file)
        digest = bundle_v3.resource_set_sha256(resource)
    except bundle_v3.BundleBuildError as exc:
        raise AssetSetError(f"ASSET_SET_RESOURCE_IDENTITY_INVALID:{exc}") from exc
    after, after_manifest = _verified_active(product_root)
    if (after["state"] != "ACTIVE"
            or after["asset_set_sha256"] != before["asset_set_sha256"]
            or after["generation"] != before["generation"]
            or after_manifest != manifest_sha256):
        raise AssetSetError("ASSET_SET_RESOURCE_ACTIVE_SET_CHANGED")
    if RESOURCE_SNAPSHOT_MAX > 0:
        # Stored only after the bracketing verification proved the bytes
        # derived from are the bytes this key names.
        with _resource_snapshot_lock:
            while len(_resource_snapshots) >= RESOURCE_SNAPSHOT_MAX:
                _resource_snapshots.pop(next(iter(_resource_snapshots)))
            _resource_snapshots[key] = (json.loads(json.dumps(resource)), digest)
    return {
        "schema": RESOURCES_SCHEMA, "state": "VERIFIED",
        "asset_set_sha256": before["asset_set_sha256"],
        "generation": before["generation"],
        "resource_set": resource,
        "resource_set_sha256": digest,
        "active_set": dict(before),  # the read_active record this call verified
    }


@contextmanager
def held_runtime_asset_lease(
    socket_path: Path = Path("/run/plasma-server/control.sock"),
    *, mock_windows_instance: str | None = None,
):
    """Borrow the existing Runtime's exclusive Job-admission gate.

    The Runtime owns the gate; holding the Unix stream keeps it active.
    Local Bootstrap must hold this context for the *entire* atomic switch.
    A missing/untrusted socket or busy Sites refuse the switch. This does
    not prove separate FPGA/PL hardware quiescence or IC readiness.
    """
    if sys.platform == "win32":
        from plasma_server.mock_ppu._windows_pipe import MockPipeConnection
        control = MockPipeConnection(mock_windows_instance, "runtime", timeout_s=5)
        try:
            record = json.loads(control.exchange(b'{"operation":"hold_asset_activation"}\n', 8192))
            result = record.get("result") if isinstance(record, dict) and record.get("ok") is True else None
            if (not isinstance(result, dict) or result.get("lease_kind") != "connection_held"
                    or result.get("active_job_count") != 0 or not result.get("ppu_id")):
                raise AssetSetError("ASSET_SET_QUIESCE_NOT_GRANTED")
            yield result
        finally:
            control.close()
        return
    _require_trusted_control_socket(socket_path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as control:
        control.settimeout(5)
        try:
            control.connect(str(socket_path))
            control.sendall(b'{"operation":"hold_asset_activation"}\n')
            buffer = bytearray()
            while b"\n" not in buffer:
                chunk = control.recv(4096)
                if not chunk or len(buffer) + len(chunk) > 8192:
                    raise AssetSetError("ASSET_SET_QUIESCE_REPLY_INVALID")
                buffer.extend(chunk)
            record = json.loads(bytes(buffer).split(b"\n", 1)[0])
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise AssetSetError("ASSET_SET_QUIESCE_TRANSPORT_UNAVAILABLE") from exc
        if (not isinstance(record, dict) or record.get("ok") is not True
                or not isinstance(record.get("result"), dict)
                or record["result"].get("lease_kind") != "connection_held"
                or record["result"].get("active_job_count") != 0
                or type(record["result"].get("ppu_id")) is not str
                or not record["result"]["ppu_id"]):
            raise AssetSetError("ASSET_SET_QUIESCE_NOT_GRANTED")
        # Connection must stay open until the final durable fsync. The
        # Runtime releases the gate in its socket handler's finally block.
        control.settimeout(None)
        yield record["result"]


def bundle_has_fpga_image(product_root: Path, asset_set_sha256: str, *, _proofs: dict | None = None) -> bool:
    """True when the verified staged Set carries an ``fpga-image`` Package."""
    verify_staged(product_root, asset_set_sha256, _proofs=_proofs)
    _, staged, _ = _root(product_root)
    manifest = _json_file(staged / asset_set_sha256 / "manifest.json")
    return any(type(p) is dict and p.get("kind") == "fpga-image"
               for p in manifest["packages"])


def _declared_fpga_image(target: Path) -> dict[str, Any]:
    """The one FPGA Image a staged Set declares. It proves no content:
    ``resolve_staged_fpga_handoff`` adds the hashes that a use needs. A path is
    checked before it is read, because the Manifest itself may be damaged."""
    manifest = _json_file(target / "manifest.json")
    if manifest.get("schema") != BUNDLE:
        raise AssetSetError("ASSET_SET_MANIFEST_OR_RECEIPT_INVALID")
    packages = manifest["packages"]
    fpga_packages = [p for p in packages if type(p) is dict and p.get("kind") == "fpga-image"]
    if len(fpga_packages) != 1:
        raise AssetSetError("ASSET_HANDOFF_FPGA_PACKAGE_NOT_UNIQUE_OR_MISSING")
    fpga = fpga_packages[0]
    for value in (fpga.get("id"), fpga.get("version")):
        if (type(value) is not str or not 0 < len(value) <= 128
                or not re.fullmatch(r"[A-Za-z0-9_.-]+", value)):
            raise AssetSetError("ASSET_HANDOFF_IDENTITY_INVALID")
    parents: set[str] = set()
    for item in fpga["files"]:
        _declared_file(target, fpga["id"], item, parents)

    def files_with_suffix(suffix: str) -> list[dict[str, Any]]:
        return [item for item in fpga["files"]
                if item["path"].endswith(suffix)]

    binaries = files_with_suffix(".bin")
    bitstreams = files_with_suffix(".bit")
    hwhs = files_with_suffix(".hwh")
    if len(binaries) != 1 or bitstreams or len(hwhs) != 1:
        # Z2 Root's current FPGA Manager expects a pre-converted BIN.
        raise AssetSetError("ASSET_HANDOFF_REQUIRES_PREBUILT_BIN_AND_HWH")
    image = binaries[0]
    hwh = hwhs[0]
    candidates = []
    for entry in files_with_suffix(".json"):
        image_manifest = _json_file(target / entry["path"], max_bytes=8192)
        if image_manifest.get("schema") == "plasma.fpga.image.v1":
            candidates.append((entry, image_manifest))
    if len(candidates) != 1:
        raise AssetSetError("ASSET_HANDOFF_FPGA_MANIFEST_NOT_UNIQUE_OR_MISSING")
    entry, paired = candidates[0]
    if (type(paired.get("image_id")) is not str
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", paired["image_id"])
            or paired.get("firmware_name") != Path(image["path"]).name
            or paired.get("firmware_sha256") != image["sha256"]
            or paired.get("board_id") != manifest["target"]["board"]
            or paired.get("fpga_part") != manifest["target"]["fpga_part"]
            or paired.get("recovery_name") != "base.bin"
            or type(paired.get("recovery_sha256")) is not str
            or not HEX64.fullmatch(paired["recovery_sha256"])
            or paired.get("firmware_name") == paired.get("recovery_name")
            or type(paired.get("abi_version")) is not int):
        raise AssetSetError("ASSET_HANDOFF_FPGA_MANIFEST_INCOMPATIBLE")
    return {
        "package_id": fpga["id"],
        "package_version": fpga["version"],
        "image_id": paired["image_id"],
        "bin_relative_path": image["path"],
        "bin_sha256": image["sha256"],
        "hwh_relative_path": hwh["path"],
        "hwh_sha256": hwh["sha256"],
        "manifest_relative_path": entry["path"],
        "manifest_sha256": entry["sha256"],
        "board_id": paired["board_id"],
        "fpga_part": paired["fpga_part"],
        "abi_version_claim": paired["abi_version"],
    }


def resolve_staged_fpga_handoff(
    product_root: Path, asset_set_sha256: str, *, _proofs: dict | None = None,
) -> dict[str, Any]:
    """Resolve the FPGA handoff of a just-installed immutable B3 Set.

    The Bundle itself selects the Image: exactly one ``fpga-image`` Package.
    The Set need
    not be Active yet: B3 ``fpga_load`` publishes ``active.json`` only after
    Root Identity PASS. This performs NO installation or load; the protected
    Root re-derives and re-verifies everything independently from the Set
    SHA-256 alone. Never pass Bundle-defined absolute paths to Root.
    """
    stage = verify_staged(product_root, asset_set_sha256, _proofs=_proofs)
    _, staged, _ = _root(product_root)
    target = staged / stage["asset_set_sha256"]
    image = _declared_fpga_image(target)
    # The root loader independently owns the full FPGA Manifest schema,
    # ABI/Identity/UIO validation and actual /lib/firmware authorization.
    # This handoff never replaces or bypasses those protections.
    # Without a request's proofs every file is hashed again at its use. With
    # them, verify_staged hashed these exact entries in this request and the
    # unchanged tree is proven once, after the last read.
    for name, code in (("bin", "IMAGE"), ("manifest", "MANIFEST"), ("hwh", "HWH")):
        if _proofs is None and _digest(target / image[f"{name}_relative_path"]) != image[f"{name}_sha256"]:
            raise AssetSetError(f"ASSET_HANDOFF_{code}_CHANGED")
    if (_proofs is not None and _inventory_fingerprint(target)
            != _proofs[(str(product_root), asset_set_sha256)][0]):
        raise AssetSetError("ASSET_HANDOFF_SET_CHANGED")
    return {
        "schema": "plasma.ppu.fpga-asset-handoff.v1",
        "status": "VERIFIED_NOT_LOADED",
        "asset_set_sha256": asset_set_sha256,
        "fpga_image": image,
        "root_hardware_validation": "NOT_RUN",
        "fpga_install": "NOT_RUN",
        "fpga_load": "NOT_RUN",
        "dut": "NOT_RUN",
        "ready": False,
    }


def restore_previous(
    product_root: Path, previous: Mapping[str, Any], candidate: str, *,
    runtime_quiesced: bool = False,
) -> dict[str, Any]:
    """Recover pointer-only publication under the existing lock and lease.

    Never restores PL or claims hardware READY. Refuse unexpected pointer
    drift, corrupt previous assets and legacy transactions without a snapshot.
    Repeating after a crash during rollback is safe.
    """
    if runtime_quiesced is not True:
        raise AssetSetError("ASSET_SET_RUNTIME_QUIESCE_NOT_QUALIFIED")
    if type(candidate) is not str or not HEX64.fullmatch(candidate):
        raise AssetSetError("ASSET_SET_SHA_INVALID")
    old_sha = previous.get("asset_set_sha256")
    old_generation = previous.get("generation", 0)
    if (previous.get("schema") != SCHEMA
            or previous.get("state") not in {"ACTIVE", "EMPTY"}
            or type(old_generation) is not int or old_generation < 0
            or (previous["state"] == "EMPTY" and (old_sha is not None or old_generation != 0))
            or (previous["state"] == "ACTIVE" and
                (type(old_sha) is not str or not HEX64.fullmatch(old_sha) or old_generation < 1))):
        raise AssetSetError("ASSET_SET_PREVIOUS_INVALID")
    if old_sha is not None:
        verify_staged(product_root, old_sha)
    current = read_active(product_root)
    if (current["asset_set_sha256"] == old_sha
            and current.get("generation", 0) in {old_generation, old_generation + 2}):
        return current
    if (current["asset_set_sha256"] != candidate
            or current.get("generation") != old_generation + 1):
        raise AssetSetError("ASSET_SET_ROLLBACK_POINTER_DRIFT")
    if old_sha is not None:
        activate_verified(product_root, old_sha, runtime_quiesced=True)
    else:
        root, _, active = _root(product_root)
        active.unlink()
        if sys.platform != "win32":
            directory = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    return read_active(product_root)


def activate_verified(
    product_root: Path, asset_set_sha256: str, *,
    runtime_quiesced: bool = False,
) -> dict[str, Any]:
    """Commit under Coordinator flock PLUS a held trusted runtime quiesce lease.

    runtime_quiesced is INTERNAL ONLY and must never be taken from HTTP/ZIP.
    Production Bootstrap does not expose this function without a trusted
    Runtime/Job lease provider; fail closed until that integration is proven.
    """
    if runtime_quiesced is not True:
        raise AssetSetError("ASSET_SET_RUNTIME_QUIESCE_NOT_QUALIFIED")
    stage = verify_staged(product_root, asset_set_sha256)
    root, _staged, active = _root(product_root)
    old = read_active(product_root)
    if old["asset_set_sha256"] == asset_set_sha256:
        return {
            "result": "PASS", "asset_set_sha256": asset_set_sha256,
            "generation": old["generation"], "already_active": True,
            "fpga": "NOT_RUN", "ready": False,
        }
    if product_root == Path("/opt/plasma") and os.geteuid() != 0:
        raise AssetSetError("ASSET_SET_PRIVILEGE_DENIED")
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink():
        raise AssetSetError("ASSET_SET_ROOT_UNTRUSTED")
    new_record = {
        "schema": SCHEMA, "asset_set_sha256": asset_set_sha256,
        "generation": old.get("generation", 0) + 1,
        "activated_epoch_s": time.time(),
        "previous_asset_set_sha256": old["asset_set_sha256"],
        "manifest_sha256": stage["manifest_sha256"],
    }
    descriptor, temp_name = tempfile.mkstemp(prefix=".active.", dir=root)
    temp = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(new_record, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # Root-owned, read-only for everyone: the non-root Runtime (Stage C
        # Package Actions) must read the Active identity; nothing secret here.
        temp.chmod(0o444)
        if active.is_symlink():
            raise AssetSetError("ASSET_SET_ACTIVE_SYMLINK_DENIED")
        if sys.platform == "win32":
            from plasma_core import windows_state as _windows_state
            _windows_state.validate_path(root)
            # Windows read-only attributes prevent replacement, unlike POSIX
            # mode bits. The service-only DACL is the native write boundary.
            temp.chmod(0o600)
            if active.exists():
                active.chmod(0o600)
            _windows_state.replace(temp, active)
        else:
            os.replace(temp, active)
        if sys.platform != "win32":
            directory = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if temp.exists():
            temp.unlink()
    now = read_active(product_root)
    if now["asset_set_sha256"] != asset_set_sha256:
        raise AssetSetError("ASSET_SET_ACTIVATION_NOT_CONFIRMED")
    return {
        "result": "PASS", "asset_set_sha256": asset_set_sha256,
        "generation": now["generation"], "already_active": False,
        "fpga": "NOT_RUN", "ready": False,
    }


#: Stored Sets kept on a PPU. An older one is sent again when it is needed.
STAGED_SET_LIMIT = 100
UNFINISHED_REMOVAL = re.compile(r"\.[0-9a-f]{64}\.removed\Z")


def prune_staged(product_root: Path, *, runtime_quiesced: bool = False,
                 limit: int = STAGED_SET_LIMIT) -> list[str]:
    """Remove the oldest stored Sets above ``limit`` (#2050).

    Same rule as ``activate_verified``: only under the Coordinator lock and a
    held Runtime lease, so no Site works. The Active Set, the one before it and
    every catalogued Set stay. Nothing goes, not even the rest of an earlier
    removal, unless the Active record is valid, its Set verifies in full and
    the one before it is stored. Without anything to remove, nothing is hashed.
    """
    if runtime_quiesced is not True:
        raise AssetSetError("ASSET_SET_RUNTIME_QUIESCE_NOT_QUALIFIED")
    _assets, staged, active = _root(product_root)
    record = _active_record(active)
    current, previous = record["asset_set_sha256"], record["previous_asset_set_sha256"]
    if previous is not None and (type(previous) is not str or not HEX64.fullmatch(previous)
                                 or not _own_folder(staged / previous)):
        raise AssetSetError("ASSET_SET_ACTIVE_RECORD_INVALID")
    kept = {current, previous, *(entry["asset_set_sha256"] for entry in FPGA_LIBRARY)}
    stored = sorted((path.stat().st_mtime_ns, path.name) for path in staged.iterdir()
                    if HEX64.fullmatch(path.name) and _own_folder(path))
    excess = max(0, len(stored) - limit)
    removed = [name for _age, name in stored if name not in kept][:excess]
    unfinished = [path for path in staged.iterdir()
                  if UNFINISHED_REMOVAL.fullmatch(path.name) and _own_folder(path)]
    if not removed and not unfinished:
        return []
    verify_staged(product_root, current)
    for name in removed:
        # The name goes first: an interrupted removal is never half a Set.
        unfinished.append((staged / name).rename(staged / f".{name}.removed"))
    for path in unfinished:
        if sys.platform == "win32":  # nothing read-only can be deleted there
            for folder, folders, files in os.walk(path):
                folders[:] = [name for name in folders if _own_folder(os.path.join(folder, name))]
                for name in folders + files:
                    os.chmod(os.path.join(folder, name), 0o600)
        shutil.rmtree(path)
    return removed


# --- DEP-B B04: Default FPGA Image Library and Job-driven resolution -------
#
# The Library is the set of verified immutable staged Sets on this PPU that
# carry exactly one ``fpga-image`` Package (Root ``bundle-load`` loads such a
# Set by SHA alone). The catalog below pins the owner-approved default images
# (PR #1703, owner comment 7540382667) by exact Bundle/BIN/Manifest digests and
# records each one's ACTUAL validation level. Installed is not qualified:
# only ``programming`` grants Job-driven use, and only for the listed Sites
# and operations. Golden ``base.bin`` stays under the protected Root.
FPGA_LIBRARY_SCHEMA = "plasma.ppu.fpga-library.v1"
FPGA_LIBRARY = (
    {
        "image_id": "z2-swd-opp-v1-cd216fca3509",
        "asset_set_sha256": "071985a37632809ae675425074b8c3ad72e255f9d2380c66b2f64695612618c4",
        "bin_sha256": "c48624ec4eaa45efb8ea508d9a93d6481bbe7bddbf0e1a5d9d790d3e33ba60e0",
        "manifest_sha256": "060abac302d77ae4b3355a7c17dce559c7672e5eb3762f0cfa67b70472e5b818",
        "source_commit": "cd216fca35090b365b6f42bf39fa69a2729fb0d0", "build_run": 46276576435,
        "sites": 2,
        # docs/evidence/unified-openocd-u2-2026-11-30: two Sites x five, E/P/V 10/10 PASS.
        "programming": {"protocol": "swd", "sites": [1, 2],
                        "operations": ["erase", "program", "verify"]},
        "verified": ["fpga_load", "identity", "swd_epv_sites_1_2"],
        "not_verified": ["read", "electrical_protection"],
    },
    {
        "image_id": "plasma-multi-v3-pynq-z2-4s-m15-b7b35543600d",
        "asset_set_sha256": "a87e40a02c5261730f45ef6192906382453c65d5cdddfcfa3f28d37c35618e53",
        "bin_sha256": "50b21b81bda102bd29ddb6af9da05e0b482fa88acbd51ce6047f46ecc160aef6",
        "manifest_sha256": "daccf44af9862f25f9b75d6ca7e175d295455db3c3d488246eda9367baafd140",
        "source_commit": "b7b35543600dd4359f140942326fe067c7a09860", "build_run": 46898668743,
        "sites": 4,
        # #1611/#1615: load, identity, Common/Pin Router ABI 2.0, Site 2 DPIDR only.
        "programming": None,
        "verified": ["fpga_load", "identity", "common_register", "pin_router_abi_2_0",
                     "site2_swd_dpidr"],
        "not_verified": ["epv", "site3_site4_swd", "electrical_protection"],
    },
)
SWD_SITE_RESOURCE = "swd-v5-site{}"
JOB_OPERATIONS = frozenset({"erase", "program", "verify", "read"})


def _catalog_entry(handoff_image: Mapping[str, Any], asset_set_sha256: str) -> dict[str, Any] | None:
    for entry in FPGA_LIBRARY:
        if (entry["asset_set_sha256"] == asset_set_sha256
                and entry["image_id"] == handoff_image["image_id"]
                and entry["bin_sha256"] == handoff_image["bin_sha256"]
                and entry["manifest_sha256"] == handoff_image["manifest_sha256"]):
            return entry
    return None


def fpga_library(product_root: Path, *, verify: Collection[str | None] | None = None,
                 _proofs: dict | None = None) -> list[dict[str, Any]]:
    """Every staged Set with one FPGA Image.

    Without ``verify`` each Set is verified in full. With it only those are; the
    others are listed from their own Manifest with ``verified: False``, which
    proves nothing for a use: activation, Job resolution and the Root load each
    verify the Set they use (#2050).
    """
    _assets, staged, _active = _root(product_root)
    entries: list[dict[str, Any]] = []
    if not staged.is_dir():
        return entries
    for candidate in sorted(staged.iterdir()):
        if not HEX64.fullmatch(candidate.name) or not _own_folder(candidate):
            continue
        verified = verify is None or candidate.name in verify
        try:
            if not verified:
                image = _declared_fpga_image(candidate)
            elif bundle_has_fpga_image(product_root, candidate.name, _proofs=_proofs):
                image = resolve_staged_fpga_handoff(product_root, candidate.name, _proofs=_proofs)["fpga_image"]
            else:
                continue
            entries.append({**_job_image(candidate, image), "verified": verified})
        except (AssetSetError, KeyError, TypeError, AttributeError, OSError):
            continue  # damaged or foreign: never a resolution candidate
    return entries


def _job_image(staged: Path, image: Mapping[str, Any]) -> dict[str, Any]:
    paired = _json_file(staged / image["manifest_relative_path"], max_bytes=8192)
    resources = paired.get("mmio_resources")
    # Root already supports the original two-Site ABI-v5 shape without a
    # resource list. The same geometry is independently enforced on the load.
    if resources is None and (paired.get("expected_uio") or {}).get("backend") == "devmem":
        resources = [SWD_SITE_RESOURCE.format(1), SWD_SITE_RESOURCE.format(2)]
    return {
        "asset_set_sha256": staged.name,
        **{key: image[key] for key in ("image_id", "bin_sha256", "manifest_sha256",
                                       "board_id", "fpga_part")},
        "abi_version": image["abi_version_claim"],
        "mmio_resources": resources if isinstance(resources, list) else [],
        "site_bitmap": paired.get("site_bitmap"),
        "catalog": _catalog_entry(image, staged.name),
    }


def active_job_image(product_root: Path, verified_active: Mapping[str, Any]) -> dict[str, Any] | None:
    """Bind the exact Image and Profile from the Coordinator's verified Active Set."""
    digest = verified_active["asset_set_sha256"]
    staged = product_root / "assets/staged" / digest
    packages = _json_file(staged / "manifest.json")["packages"]
    if not any(p["kind"] == "fpga-image" for p in packages):
        return None
    image = resolve_staged_fpga_handoff(product_root, digest)["fpga_image"]
    profiles = [p for p in packages if p["kind"] == "programming-profile"]
    result = _job_image(staged, image)
    # Repackaging a factory BIN cannot change its existing operation grant.
    result["catalog"] = next((e for e in FPGA_LIBRARY if e["bin_sha256"] == image["bin_sha256"]),
                             result["catalog"])
    if result["catalog"] is not None and not profiles:
        return result
    if len(profiles) != 1:
        raise AssetSetError("FPGA_PROGRAMMING_PROFILE_NOT_UNIQUE")
    profile = profiles[0]
    path = f'payload/packages/{profile["id"]}/data/plasma-provider.json'
    if not any(f["path"] == path for f in profile["files"]):
        raise AssetSetError("FPGA_PROVIDER_DESCRIPTOR_MISSING")
    descriptor = _json_file(staged / path, max_bytes=8192)
    provider = next((p for p in packages if p["id"] == descriptor.get("provider_package")
                     and p["kind"] == "platform-provider"), None)
    if (descriptor.get("schema") != "plasma.ppu.provider-capabilities.v2"
            or descriptor.get("transport") != "fpga"
            or descriptor.get("fpga_package") != image["package_id"]
            or image["package_id"] not in profile["requires"]
            or provider is None or provider["id"] not in profile["requires"]
            or type(descriptor.get("operations")) is not list
            or any(type(op) is not str or op not in JOB_OPERATIONS
                   for op in descriptor["operations"])):
        raise AssetSetError("FPGA_PROVIDER_BINDING_INVALID")
    return {**result, "provider_abi": descriptor.get("driver_abi"),
            "operations": descriptor["operations"]}


def resolve_job_fpga(
    *, library: list[Mapping[str, Any]], loaded: Mapping[str, Any] | None, boot_id: str | None,
    requirement: Mapping[str, Any], target: Mapping[str, Any] | None,
    engine_abi: int | None, active_image: Mapping[str, Any] | None,
    adapter_driver: str | None = None,
) -> dict[str, Any]:
    """ADR-0004 PPU-level decision before any Site work: reuse | switch | refuse.

    A current-boot Root checkpoint can justify reuse. Otherwise the only
    positive result is a request for Root's guarded load.
    """
    def refuse(code: str) -> dict[str, Any]:
        return {"decision": "refuse", "code": code, "asset_set_sha256": None, "image_id": None}

    sites, operations = requirement.get("site_ids"), requirement.get("operations")
    if (type(sites) is not list or not sites
            or any(type(s) is not int or not 1 <= s <= 64 for s in sites)
            or len(set(sites)) != len(sites)
            or type(operations) is not list or not operations
            or any(type(op) is not str or op not in JOB_OPERATIONS for op in operations)):
        return refuse("FPGA_REQUIREMENT_INVALID")
    current_boot = bool(boot_id and loaded is not None and loaded.get("boot_id") == boot_id)
    other_boot = bool(boot_id and loaded is not None and loaded.get("boot_id")) and not current_boot
    if (loaded is not None and not other_boot  # Root's load proves Golden of this boot first
            and loaded.get("status") not in {"IMAGE", "RECOVERY"}):
        return refuse("FPGA_STATE_UNKNOWN")
    if not isinstance(target, Mapping) or type(engine_abi) is not int:
        return refuse("FPGA_PLATFORM_UNKNOWN")
    needed = {SWD_SITE_RESOURCE.format(site) for site in sites}

    def compatible(entry: Mapping[str, Any]) -> bool:
        return ((entry["board_id"], entry["fpga_part"]) == (target.get("board"), target.get("fpga_part"))
                and type(entry["abi_version"]) is int and entry["abi_version"] >> 16 == engine_abi
                and needed <= set(entry["mmio_resources"])
                and type(entry["site_bitmap"]) is int
                and all(entry["site_bitmap"] & (1 << (site - 1)) for site in sites))

    def qualified(entry: Mapping[str, Any]) -> bool:
        catalog = entry.get("catalog")
        if active_image is not None and "provider_abi" in entry:
            if (adapter_driver is None or entry["provider_abi"] != f"{adapter_driver}:{engine_abi}"
                    or not set(operations) <= set(entry["operations"])):
                return False
            if catalog is None:
                return True
        grant = (catalog or {}).get("programming")
        return (isinstance(grant, Mapping) and set(sites) <= set(grant["sites"])
                and set(operations) <= set(grant["operations"]))

    pool = library if active_image is None else [active_image]
    usable = [e for e in pool if compatible(e) and qualified(e)]
    if current_boot and loaded.get("status") == "IMAGE":
        current = next((e for e in usable if (e["image_id"], e["bin_sha256"], e["manifest_sha256"])
                        == (loaded.get("image_id"), loaded.get("firmware_sha256"),
                            loaded.get("manifest_sha256"))), None)
        if current is not None:
            return {"decision": "reuse", "code": "FPGA_ACTIVE_IMAGE_COMPATIBLE",
                    "asset_set_sha256": current["asset_set_sha256"], "image_id": current["image_id"]}
    if not pool:
        return refuse("FPGA_IMAGE_NOT_IN_LIBRARY")
    if not any(compatible(e) for e in pool):
        return refuse("FPGA_IMAGE_INCOMPATIBLE")
    if not usable:
        return refuse("FPGA_IMAGE_NOT_QUALIFIED")
    images = {(e["image_id"], e["bin_sha256"], e["manifest_sha256"]) for e in usable}
    if len(images) != 1:
        return refuse("FPGA_RESOLUTION_AMBIGUOUS")
    chosen = sorted(usable, key=lambda e: e["asset_set_sha256"])[0]
    return {"decision": "switch", "code": "FPGA_SWITCH_REQUIRED",
            "asset_set_sha256": chosen["asset_set_sha256"], "image_id": chosen["image_id"]}
