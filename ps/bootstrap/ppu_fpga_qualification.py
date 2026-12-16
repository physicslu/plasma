#!/usr/bin/env python3
"""Static FPGA checks for an already verified, owner authorized Bundle v3."""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import re
import sys
import zipfile
from pathlib import Path
from typing import Any, Mapping

RESULT_SCHEMA = "plasma.ppu.fpga-static-qualification.v1"
NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
TARGET_FIELDS = {"platform", "board", "fpga_part"}
LIMITS = {".bin": 16_000_000, ".hwh": 4_000_000, ".json": 8192}
DRIVER_ABI = 0x00050001


class FpgaQualificationDenied(ValueError):
    pass


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise FpgaQualificationDenied(code)


def root_code_root() -> Path:
    """The one protected Root code tree (#1817 P1), never a Bootstrap copy:
    beside the installed Bootstrap, /opt/plasma/bootstrap ->
    /opt/plasma/privileged/fpga-root (the Coordinator's root_code_root)."""
    return Path(__file__).resolve().parent.parent / "privileged" / "fpga-root"


ROOT_CODE_MODULES = ("pl.hil.fpga_image_root", "pl.hil.fpga_image_guard",
                     "pl.hil.fpga_image_admission")


def _verify_root_code(base: Path) -> tuple:
    """The Root's own closure verifier (ppu_privileged_source.py beside this
    Bootstrap, the Root's CODE_VERIFIER): manifest present and root-private,
    every pinned file present with its SHA256, nothing else in the tree."""
    source = Path(__file__).with_name("ppu_privileged_source.py")
    spec = importlib.util.spec_from_file_location("plasma_b2_root_code_verifier", source)
    if spec is None or spec.loader is None:
        raise FpgaQualificationDenied("FPGA_ROOT_CODE_VERIFIER_MISSING")
    verifier = importlib.util.module_from_spec(spec)
    previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(verifier)
        report = verifier.verify_source(base)
        manifest = (base / verifier.MANIFEST).stat(follow_symlinks=False)
    except (verifier.PrivilegedSourceDenied, OSError) as exc:
        raise FpgaQualificationDenied(f"FPGA_ROOT_CODE_UNVERIFIED:{exc}") from exc
    finally:
        sys.dont_write_bytecode = previous
    return (report["code_manifest_sha256"], manifest.st_dev, manifest.st_ino,
            manifest.st_size, manifest.st_mtime_ns, manifest.st_ctime_ns)


def load_root_manifest_parser():
    """Import the Root Image Manifest parser from the protected Root tree,
    only as verified now: never a cached module, never a tree that changed
    (manifest digest or identity) while it was imported."""
    base = root_code_root()
    candidate = base / "pl" / "hil" / "fpga_image_root.py"
    if not candidate.is_file() or candidate.is_symlink():
        raise FpgaQualificationDenied("FPGA_ROOT_MANIFEST_PARSER_MISSING")
    before = _verify_root_code(base)
    # A long-running Bootstrap may hold an earlier tree's modules (also as
    # attributes of the cached pl.hil package): import them afresh.
    package = sys.modules.get("pl.hil")
    for name in ROOT_CODE_MODULES:
        sys.modules.pop(name, None)
        if package is not None and hasattr(package, name.rpartition(".")[2]):
            delattr(package, name.rpartition(".")[2])
    if str(base) in sys.path:
        sys.path.remove(str(base))
    sys.path.insert(0, str(base))
    # The Root closure is pinned file by file: importing it here, in the
    # Bootstrap service, must never leave bytecode beside it.
    previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        module = importlib.import_module("pl.hil.fpga_image_root")
    except ImportError as exc:
        raise FpgaQualificationDenied("FPGA_ROOT_MANIFEST_PARSER_MISSING") from exc
    finally:
        sys.dont_write_bytecode = previous
    _require(all(Path(sys.modules[name].__file__).resolve() ==
                 (base / (name.replace(".", "/") + ".py")).resolve()
                 for name in ROOT_CODE_MODULES),
             "FPGA_ROOT_MANIFEST_PARSER_UNTRUSTED")
    _require(_verify_root_code(base) == before, "FPGA_ROOT_CODE_CHANGED")
    return module


def _read_member(archive: zipfile.ZipFile, member, limit: int) -> bytes:
    _require(0 < member.size <= limit, "FPGA_IMAGE_FILE_SIZE_DENIED")
    info = archive.getinfo(member.path)
    _require(info.file_size == member.size, "FPGA_IMAGE_FILE_SIZE_DENIED")
    with archive.open(info) as stream:
        raw = stream.read(limit + 1)
    _require(len(raw) == member.size and
             hashlib.sha256(raw).hexdigest() == member.sha256,
             "FPGA_IMAGE_FILE_SHA256_MISMATCH")
    return raw


def _qualify_package(archive, package, *, root, trusted_target) -> dict:
    prefix = f"payload/packages/{package.id}/fpga/"
    by_suffix = {suffix: [f for f in package.files if f.path.endswith(suffix)]
                 for suffix in LIMITS}
    _require(all(len(items) == 1 for items in by_suffix.values()) and
             len(package.files) == 3 and
             all(f.path.startswith(prefix) and not f.executable and
                 NAME.fullmatch(f.path[len(prefix):]) for f in package.files),
             "FPGA_IMAGE_TRIPLE_REQUIRED")
    files = {suffix: by_suffix[suffix][0] for suffix in LIMITS}
    raw = {suffix: _read_member(archive, files[suffix], LIMITS[suffix])
           for suffix in LIMITS}
    try:
        manifest = root.parse_image_manifest_bytes(raw[".json"])
        root.validate_hwh_bytes(raw[".hwh"], manifest)
    except root.ImageDeploymentDenied as exc:
        raise FpgaQualificationDenied(f"FPGA_IMAGE_MANIFEST_DENIED:{exc}") from exc
    _require(files[".bin"].path == prefix + manifest.firmware_name,
             "FPGA_IMAGE_BIN_NAME_MISMATCH")
    _require(files[".bin"].sha256 == manifest.firmware_sha256,
             "FPGA_IMAGE_BIN_SHA_MISMATCH")
    _require(manifest.board_id == trusted_target["board"] and
             manifest.fpga_part == trusted_target["fpga_part"],
             "FPGA_IMAGE_TARGET_MISMATCH")
    _require(manifest.abi_version == DRIVER_ABI,
             "FPGA_IMAGE_DRIVER_ABI_UNSUPPORTED")
    return {
        "package_id": package.id, "package_version": package.version,
        "image_id": manifest.image_id,
        "bin_path": files[".bin"].path, "bin_sha256": files[".bin"].sha256,
        "hwh_path": files[".hwh"].path, "hwh_sha256": files[".hwh"].sha256,
        "manifest_path": files[".json"].path,
        "manifest_sha256": files[".json"].sha256,
        "board_id": manifest.board_id, "fpga_part": manifest.fpga_part,
        "abi_version": manifest.abi_version, "site_bitmap": manifest.site_bitmap,
        "result": "STATIC_QUALIFIED", "identity_readback": "NOT_RUN",
        "fpga_loaded": False,
    }


def qualify_bundle_fpga(archive_path: Path, bundle, *,
                        trusted_target: Mapping[str, str]) -> dict[str, Any] | None:
    """Inspect FPGA files in a previously verified canonical Bundle."""
    _require(getattr(bundle, "schema", None) == "plasma.ppu.bundle.v3" and
             getattr(bundle, "kind", None) == "bundle",
             "FPGA_QUALIFICATION_CANONICAL_ONLY")
    _require(isinstance(trusted_target, Mapping) and
             set(trusted_target) == TARGET_FIELDS and
             dict(trusted_target) == dict(bundle.target),
             "FPGA_QUALIFICATION_TARGET_INVALID")
    fpga = [p for p in bundle.packages if p.kind == "fpga-image"]
    if not fpga:
        return None
    _require(len(fpga) == 1, "FPGA_IMAGE_PACKAGE_NOT_UNIQUE")
    root = load_root_manifest_parser()
    _require(isinstance(archive_path, Path) and not archive_path.is_symlink(),
             "FPGA_QUALIFICATION_ARCHIVE_UNTRUSTED")
    try:
        with zipfile.ZipFile(archive_path) as archive:
            images = [_qualify_package(archive, package, root=root,
                                       trusted_target=trusted_target)
                      for package in fpga]
    except (OSError, zipfile.BadZipFile, KeyError) as exc:
        raise FpgaQualificationDenied("FPGA_QUALIFICATION_ARCHIVE_UNREADABLE") from exc
    return {
        "schema": RESULT_SCHEMA, "result": "STATIC_QUALIFIED",
        "archive_sha256": bundle.archive_sha256, "images": images,
        "fpga_loaded": False, "identity_readback": "NOT_RUN",
        "execution_permitted": False,
    }
