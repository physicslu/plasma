#!/usr/bin/env python3
"""Install a verified Plasma PPU release on a PYNQ-Z2 PS-only Linux target.

The bootstrap is deliberately compatible with Python 3.10 so the stock PYNQ
image can launch it. Plasma Server and Plasma Gateway never use that interpreter:
``--plasma-python`` must identify a separate Plasma-owned ARMv7 final Python
release >= 3.11.

This installer keeps the hardware boundary closed. It installs only the PS
software node and cannot load PL, control target power, or program a real IC.
"""

from __future__ import annotations

import argparse
import grp
import hashlib
import ipaddress
import importlib.util
import json
import os
import platform
import pwd
import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile
import re
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Mapping, Sequence

CONTROLLER_ADMISSION_SOCKET = "/run/plasma-bootstrap/controller-admission.sock"
MIN_PYTHON = (3, 11, 0)
EXPECTED_CONTRACTS = {"plasma_protocol": "3.3", "web_rest_api": "3"}
EXPECTED_HARDWARE_BOUNDARY = {
    "loads_fpga": False,
    "accesses_pl": False,
    "changes_target_power": False,
    "programs_real_ic": False,
}
MAX_ARCHIVE_FILES = 10_000
MAX_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024
RELEASE_ROOT = "plasma-release"
SERVICE_USER = "plasma"
SERVICE_GROUP = "plasma"
CONFIG_ROOT_MODE = 0o770
MAX_SUPPORTED_SITES = 8


class Z2InstallerError(RuntimeError):
    """Raised when installer verification, activation, or rollback fails."""


@dataclass(frozen=True)
class PythonRuntime:
    path: Path
    version: str
    architecture: str
    releaselevel: str = "final"


@dataclass(frozen=True)
class VerifiedRelease:
    root: Path
    manifest: Mapping[str, object]
    runtime_manifest: Mapping[str, object]
    archive_sha256: str

    @property
    def product_version(self) -> str:
        return str(self.manifest["product_version"])

    @property
    def git_sha(self) -> str:
        return str(self.manifest["git_sha"])

    @property
    def release_id(self) -> str:
        return f"{self.product_version}-{self.git_sha[:12]}"


@dataclass(frozen=True)
class InstallPaths:
    product_root: Path = Path("/opt/plasma")
    config_root: Path = Path("/etc/plasma")
    state_root: Path = Path("/var/lib/plasma")
    log_root: Path = Path("/var/log/plasma")
    systemd_root: Path = Path("/etc/systemd/system")

    @property
    def releases_root(self) -> Path:
        return self.product_root / "releases"

    @property
    def current(self) -> Path:
        return self.product_root / "current"

    @property
    def install_root(self) -> Path:
        return self.product_root / "install"


@dataclass(frozen=True)
class FileSnapshot:
    path: Path
    existed: bool
    content: bytes | None
    mode: int | None
    uid: int | None
    gid: int | None


@dataclass(frozen=True)
class DirectorySnapshot:
    path: Path
    existed: bool
    mode: int | None
    uid: int | None
    gid: int | None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()



# A single PS Installer must *verify* the pre-existing engineering module
# format before it can ever be allowed into the canonical deployment journal.
# This does NOT authorize installation: no install_engineering_package exists.
ENGINEERING_MODULES = frozenset({"wordport", "openocd-integration", "abtest"})
_ENGINEERING_Z2 = frozenset({
    "scripts/plasma_wordport_program.py",
    "scripts/bluepill-wordport-session.py",
    "software/python/plasma_interfaces/native_bluepill_word_port.py",
    "software/python/plasma_interfaces/wordport_stage_monitor.py",
    "software/python/plasma_interfaces/bluepill_remote_bitbang.py",
})
_ENGINEERING_SWPC = frozenset({
    "scripts/plasma_wordport_program.py",
    "scripts/plasma_ab_burn_in.py",
})
_ENGINEERING_HEX40 = re.compile(r"[0-9a-f]{40}\Z")
_ENGINEERING_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_ENGINEERING_MANIFEST_FIELDS = frozenset({
    "schema", "module", "source_commit", "z2_files", "swpc_files",
    "target_helper_sha256", "bundle_sha256",
})


@dataclass(frozen=True)
class VerifiedEngineeringBundle:
    """Integrity-checked, NOT publisher-authenticated, NOT install-approved."""

    module: str
    source_commit: str
    archive_sha256: str
    file_names: tuple[str, ...]
    install_qualified: bool = False


def _unique_engineering_json_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Z2InstallerError("ENGINEERING_MANIFEST_DUPLICATE_JSON_KEY")
        result[key] = value
    return result


def verify_engineering_package(
    release_artifact: Path,
    *,
    module: str,
    source_commit: str,
    expected_sha256: str,
) -> VerifiedEngineeringBundle:
    """Host-compatible preflight for the current reviewed ppu-deploy ZIP format.

    This is deliberately not an installation capability. Never run or import
    Python supplied inside a bundle under Root. SHA verifies byte integrity,
    not an approved Git provenance or publisher identity. An actual installer
    must separately pin publisher/source, OS owner and staging at dispatch.
    """
    if (type(module) is not str or module not in ENGINEERING_MODULES
        or type(source_commit) is not str or not _ENGINEERING_HEX40.fullmatch(source_commit)
        or type(expected_sha256) is not str or not _ENGINEERING_HEX64.fullmatch(expected_sha256)):
        raise Z2InstallerError("ENGINEERING_MANIFEST_IDENTITY_DENIED")
    if (not isinstance(release_artifact, Path)
        or release_artifact.is_symlink()
        or not release_artifact.is_file()
        or release_artifact.stat().st_size > 2_000_000):
        raise Z2InstallerError("ENGINEERING_PACKAGE_UNTRUSTED")
    if _sha256(release_artifact) != expected_sha256:
        raise Z2InstallerError("ENGINEERING_PACKAGE_SHA256_MISMATCH")
    try:
        with zipfile.ZipFile(release_artifact) as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            if (len(names) != len(set(names))
                or set(names) != _ENGINEERING_Z2 | {"manifest.json"}
                or len(infos) > len(_ENGINEERING_Z2) + 1
                or sum(info.file_size for info in infos) > 2_000_000
                or any(
                    info.is_dir() or info.file_size > 500_000
                    or info.flag_bits & 0x1
                    or (stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG))
                    for info in infos
                )):
                raise Z2InstallerError("ENGINEERING_PACKAGE_FILE_SET_DENIED")
            manifest = json.loads(
                archive.read("manifest.json"), object_pairs_hook=_unique_engineering_json_pairs
            )
            if not isinstance(manifest, dict) or set(manifest) != _ENGINEERING_MANIFEST_FIELDS:
                raise Z2InstallerError("ENGINEERING_MANIFEST_FIELDS_DENIED")
            if (manifest["schema"] != "plasma.ppu.deploy.v1"
                or manifest["module"] != module
                or manifest["source_commit"] != source_commit
                or manifest["bundle_sha256"] != hashlib.sha256(
                    json.dumps({
                        key: value for key, value in manifest.items() if key != "bundle_sha256"
                    }, sort_keys=True).encode()
                ).hexdigest()
                or not isinstance(manifest["target_helper_sha256"], str)
                or not _ENGINEERING_HEX64.fullmatch(manifest["target_helper_sha256"])
                or not isinstance(manifest["z2_files"], dict)
                or set(manifest["z2_files"]) != _ENGINEERING_Z2
                or not isinstance(manifest["swpc_files"], dict)
                or set(manifest["swpc_files"]) != (
                    _ENGINEERING_SWPC if module == "abtest"
                    else {"scripts/plasma_wordport_program.py"}
                )):
                raise Z2InstallerError("ENGINEERING_MANIFEST_CONTENT_DENIED")
            for relative, digest in manifest["z2_files"].items():
                if (not isinstance(digest, str)
                    or not _ENGINEERING_HEX64.fullmatch(digest)
                    or hashlib.sha256(archive.read(relative)).hexdigest() != digest):
                    raise Z2InstallerError("ENGINEERING_PACKAGE_CONTENT_SHA256_MISMATCH")
            for digest in manifest["swpc_files"].values():
                if not isinstance(digest, str) or not _ENGINEERING_HEX64.fullmatch(digest):
                    raise Z2InstallerError("ENGINEERING_SWPC_DIGEST_DENIED")
    except (OSError, zipfile.BadZipFile, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, Z2InstallerError):
            raise
        raise Z2InstallerError("ENGINEERING_PACKAGE_PARSE_DENIED") from exc
    return VerifiedEngineeringBundle(
        module=module,
        source_commit=source_commit,
        archive_sha256=expected_sha256,
        file_names=tuple(sorted(_ENGINEERING_Z2)),
    )


def _verify_sidecar(artifact: Path, sidecar: Path | None = None) -> str:
    sidecar = Path(str(artifact) + ".sha256") if sidecar is None else sidecar
    try:
        fields = sidecar.read_text(encoding="utf-8").strip().split()
    except OSError as exc:
        raise Z2InstallerError(f"cannot read detached SHA-256 sidecar: {exc}") from exc
    if len(fields) != 2 or fields[1].lstrip("*") != artifact.name:
        raise Z2InstallerError("detached SHA-256 sidecar does not identify the release artifact")
    expected = fields[0].lower()
    if len(expected) != 64 or any(ch not in "0123456789abcdef" for ch in expected):
        raise Z2InstallerError("detached SHA-256 sidecar contains an invalid digest")
    actual = _sha256(artifact)
    if actual != expected:
        raise Z2InstallerError("release artifact SHA-256 does not match detached sidecar")
    return actual


def _safe_member_name(name: str) -> PurePosixPath:
    canonical_name = name.rstrip("/")
    if not canonical_name or "\\" in canonical_name or canonical_name.startswith("/"):
        raise Z2InstallerError(f"unsafe archive member path: {name!r}")
    pure = PurePosixPath(canonical_name)
    if ".." in pure.parts or not pure.parts or pure.parts[0] != RELEASE_ROOT:
        raise Z2InstallerError(f"archive member escapes canonical release root: {name!r}")
    if pure.as_posix() != canonical_name:
        raise Z2InstallerError(f"archive member is not canonical POSIX form: {name!r}")
    return pure


def _extract_verified_tar(artifact: Path, destination: Path) -> Path:
    destination.mkdir(parents=True, exist_ok=False)
    seen: set[str] = set()
    file_count = 0
    expanded = 0
    try:
        archive = tarfile.open(artifact, "r:gz")
    except (OSError, tarfile.TarError) as exc:
        raise Z2InstallerError(f"cannot open PPU release archive: {exc}") from exc

    with archive:
        for member in archive.getmembers():
            pure = _safe_member_name(member.name)
            canonical = pure.as_posix()
            if canonical in seen:
                raise Z2InstallerError(f"duplicate archive member: {canonical}")
            seen.add(canonical)
            target = destination / Path(*pure.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                target.chmod(0o755)
                continue
            if not member.isfile():
                raise Z2InstallerError(f"non-regular archive member is forbidden: {canonical}")
            file_count += 1
            expanded += int(member.size)
            if file_count > MAX_ARCHIVE_FILES or expanded > MAX_UNCOMPRESSED_BYTES:
                raise Z2InstallerError("release archive exceeds extraction safety limits")
            target.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            if source is None:
                raise Z2InstallerError(f"cannot read archive member: {canonical}")
            with source, target.open("wb") as output:
                shutil.copyfileobj(source, output)
            target.chmod((member.mode & 0o555) | 0o400)
    return destination / RELEASE_ROOT


def _read_object(path: Path, label: str) -> dict[str, object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise Z2InstallerError(f"cannot read {label}: {exc}") from exc
    if not isinstance(payload, dict):
        raise Z2InstallerError(f"{label} must be a JSON object")
    return payload


def _verify_internal_hashes(root: Path) -> None:
    sums = root / "SHA256SUMS"
    if root.is_symlink() or not root.is_dir():
        raise Z2InstallerError("release root must be a regular directory")
    if sums.is_symlink() or not sums.is_file():
        raise Z2InstallerError("SHA256SUMS must be a regular file")
    # The verified archive contains regular files and directories only. Do
    # not accept installed symlinks or special nodes as inventory evidence.
    for path in root.rglob("*"):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise Z2InstallerError(f"non-regular installed release member: {path.relative_to(root)}")
    try:
        lines = sums.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise Z2InstallerError(f"cannot read SHA256SUMS: {exc}") from exc

    expected: dict[str, str] = {}
    for line in lines:
        if not line.strip():
            continue
        fields = line.split(maxsplit=1)
        if len(fields) != 2:
            raise Z2InstallerError("invalid SHA256SUMS entry")
        digest, name = fields
        name = name.lstrip("*").strip()
        pure = PurePosixPath(name)
        if (
            not name
            or "\\" in name
            or pure.is_absolute()
            or ".." in pure.parts
            or pure.as_posix() != name
            or name == "SHA256SUMS"
        ):
            raise Z2InstallerError(f"unsafe SHA256SUMS path: {name!r}")
        digest = digest.lower()
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise Z2InstallerError(f"invalid SHA256SUMS digest for {name!r}")
        if name in expected:
            raise Z2InstallerError(f"duplicate SHA256SUMS entry: {name}")
        expected[name] = digest

    actual_files = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and path.name != "SHA256SUMS"
    }
    if set(expected) != actual_files:
        unhashed = sorted(actual_files - set(expected))
        missing = sorted(set(expected) - actual_files)
        raise Z2InstallerError(
            f"release file set does not match SHA256SUMS: unhashed={unhashed}, missing={missing}"
        )
    for name, expected_digest in expected.items():
        if _sha256(root / name) != expected_digest:
            raise Z2InstallerError(f"internal SHA-256 mismatch: {name}")


def _verify_release_manifest(root: Path) -> dict[str, object]:
    manifest = _read_object(root / "release.json", "release.json")
    required = {
        "schema_version": 1,
        "product": "plasma",
        "role": "ppu",
        "platform": "linux",
        "architecture": "armv7l",
        "target": "linux-armv7l",
        "archive_format": "tar.gz",
        "contracts": EXPECTED_CONTRACTS,
    }
    for field, expected in required.items():
        if manifest.get(field) != expected:
            raise Z2InstallerError(
                f"release manifest mismatch for {field}: expected {expected!r}, got {manifest.get(field)!r}"
            )
    version = manifest.get("product_version")
    git_sha = manifest.get("git_sha")
    if not isinstance(version, str) or not version:
        raise Z2InstallerError("release product_version is missing")
    if (
        not isinstance(git_sha, str)
        or len(git_sha) != 40
        or any(ch not in "0123456789abcdefABCDEF" for ch in git_sha)
    ):
        raise Z2InstallerError("release git_sha must be a full 40-character hexadecimal SHA")
    layout = manifest.get("layout")
    if not isinstance(layout, dict) or layout.get("runtime") != "runtime":
        raise Z2InstallerError("release runtime layout is invalid")
    return manifest


def _verify_runtime(root: Path) -> dict[str, object]:
    runtime = root / "runtime"
    manifest = _read_object(runtime / "ppu-runtime.json", "PPU runtime manifest")
    if manifest.get("schema_version") != 1 or manifest.get("role") != "ppu":
        raise Z2InstallerError("invalid PPU runtime identity/schema")
    if manifest.get("hardware_boundary") != EXPECTED_HARDWARE_BOUNDARY:
        raise Z2InstallerError("PPU runtime hardware boundary is not closed")

    app = runtime / "ppu" / "ppu.pyz"
    if not app.is_file() or app.stat().st_size <= 0:
        raise Z2InstallerError("PPU runtime is missing ppu/ppu.pyz")

    # OPF S5 / PR-C1: IC Catalog / IC Support are offline governance, never a
    # PPU Runtime dependency. Their presence or absence is not an install input.
    return manifest


# PR-B Full-Copy: the PPU Runtime release carries the complete same-commit
# Bootstrap control plane (Bootstrap, Site Worker, Adapter, asset helpers). The
# Bootstrap deployment coordinator installs it together with the Runtime.
CONTROL_PLANE_PATH = "control-plane"
CONTROL_PLANE_MANIFEST = "control-plane-manifest.json"
CONTROL_PLANE_SCHEMA = "plasma.ppu.control-plane.v1"
CONTROL_PLANE_MAX_FILES = 256
CONTROL_PLANE_REQUIRED = (
    "ppu-bootstrap-installer.py",
    "ppu-bootstrap-deployment.py",
    "ppu_site_worker.py",
    "ppu_site_worker_service.py",
    "ppu_site_engine.py",
    "ppu_site_adapter_abi5.py",
    "ppu_asset_set.py",
)
_SITE_WORKER_PROTOCOL = re.compile(r"plasma\.ppu\.site-worker\.v[1-9][0-9]{0,3}\Z")
_DRIVER_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}\Z")


@dataclass(frozen=True)
class VerifiedControlPlane:
    root: Path
    manifest: Mapping[str, object]
    manifest_sha256: str

    @property
    def files(self) -> Mapping[str, str]:
        return self.manifest["files"]  # type: ignore[return-value]

    @property
    def site_worker_protocol(self) -> str:
        return str(self.manifest["site_worker_protocol"])


def _control_plane_relative(name: object) -> str:
    if not isinstance(name, str) or not name or "\\" in name or name.startswith("/"):
        raise Z2InstallerError(f"unsafe control-plane path: {name!r}")
    pure = PurePosixPath(name)
    if (".." in pure.parts or pure.as_posix() != name
            or any(part in ("", ".") for part in pure.parts)
            or name == CONTROL_PLANE_MANIFEST):
        raise Z2InstallerError(f"unsafe control-plane path: {name!r}")
    return name


def verify_control_plane_tree(
    runtime_dir: Path, runtime_manifest: Mapping[str, object]
) -> VerifiedControlPlane:
    """Verify the bundled control plane against the Runtime it ships with.

    Exact file set and SHA-256, one Site Worker protocol shared by the Runtime
    client and the bundled Worker, and a declared Adapter driver ABI. Nothing is
    imported or executed here.
    """
    declared = runtime_manifest.get("control_plane")
    if (not isinstance(declared, dict)
            or set(declared) != {"path", "manifest", "site_worker_protocol"}
            or declared.get("path") != CONTROL_PLANE_PATH
            or declared.get("manifest") != CONTROL_PLANE_MANIFEST
            or not isinstance(declared.get("site_worker_protocol"), str)
            or not _SITE_WORKER_PROTOCOL.fullmatch(declared["site_worker_protocol"])):
        raise Z2InstallerError("RELEASE_CONTROL_PLANE_MISSING: Runtime does not declare its control plane")
    root = runtime_dir / CONTROL_PLANE_PATH
    manifest_path = root / CONTROL_PLANE_MANIFEST
    if root.is_symlink() or not root.is_dir() or manifest_path.is_symlink() or not manifest_path.is_file():
        raise Z2InstallerError("RELEASE_CONTROL_PLANE_MISSING: control-plane payload is absent")
    manifest = _read_object(manifest_path, "control-plane manifest")
    if set(manifest) != {"schema", "site_worker_protocol", "site_adapter", "files"} \
            or manifest.get("schema") != CONTROL_PLANE_SCHEMA:
        raise Z2InstallerError("RELEASE_CONTROL_PLANE_INVALID: manifest schema")
    if manifest.get("site_worker_protocol") != declared["site_worker_protocol"]:
        raise Z2InstallerError(
            "RELEASE_SITE_WORKER_PROTOCOL_MISMATCH: Runtime "
            f"{declared['site_worker_protocol']!r} vs Worker {manifest.get('site_worker_protocol')!r}")
    files = manifest.get("files")
    if not isinstance(files, dict) or not 0 < len(files) <= CONTROL_PLANE_MAX_FILES:
        raise Z2InstallerError("RELEASE_CONTROL_PLANE_INVALID: file list")
    for name, digest in files.items():
        _control_plane_relative(name)
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise Z2InstallerError(f"RELEASE_CONTROL_PLANE_INVALID: digest for {name!r}")
    missing_required = sorted(set(CONTROL_PLANE_REQUIRED) - set(files))
    if missing_required:
        raise Z2InstallerError(f"RELEASE_CONTROL_PLANE_INCOMPLETE: {missing_required}")
    adapter = manifest.get("site_adapter")
    if (not isinstance(adapter, dict) or set(adapter) != {"module", "driver_abi"}
            or adapter.get("module") not in files
            or not isinstance(adapter.get("driver_abi"), dict) or not adapter["driver_abi"]
            or any(not isinstance(k, str) or not _DRIVER_NAME.fullmatch(k)
                   or not isinstance(v, list) or not v
                   or any(type(i) is not int or not 0 < i < 1000 for i in v)
                   for k, v in adapter["driver_abi"].items())):
        raise Z2InstallerError("RELEASE_CONTROL_PLANE_INVALID: site_adapter ABI")
    actual = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if not path.is_dir() and path != manifest_path
    }
    if actual != set(files):
        raise Z2InstallerError(
            "RELEASE_CONTROL_PLANE_INVALID: file set mismatch "
            f"extra={sorted(actual - set(files))} missing={sorted(set(files) - actual)}")
    for name, digest in files.items():
        path = root / name
        if path.is_symlink() or not path.is_file() or _sha256(path) != digest:
            raise Z2InstallerError(f"RELEASE_CONTROL_PLANE_INVALID: SHA-256 mismatch for {name}")
    worker_source = (root / "ppu_site_worker.py").read_text(encoding="utf-8")
    if f'\nPROTOCOL = "{manifest["site_worker_protocol"]}"\n' not in worker_source:
        raise Z2InstallerError("RELEASE_SITE_WORKER_PROTOCOL_MISMATCH: bundled Worker source")
    return VerifiedControlPlane(root, manifest, _sha256(manifest_path))


def verify_control_plane(verified: VerifiedRelease) -> VerifiedControlPlane:
    return verify_control_plane_tree(verified.root / "runtime", verified.runtime_manifest)


def verify_release(
    artifact: Path,
    *,
    sidecar: Path | None = None,
    extract_to: Path,
) -> VerifiedRelease:
    artifact = artifact.resolve()
    if not artifact.is_file():
        raise Z2InstallerError(f"PPU release artifact is missing: {artifact}")
    archive_digest = _verify_sidecar(artifact, sidecar)
    root = _extract_verified_tar(artifact, extract_to)
    _verify_internal_hashes(root)
    manifest = _verify_release_manifest(root)
    runtime_manifest = _verify_runtime(root)
    verify_control_plane_tree(root / "runtime", runtime_manifest)
    return VerifiedRelease(root, manifest, runtime_manifest, archive_digest)


def _default_python_probe(path: Path) -> Mapping[str, object]:
    code = (
        "import json,platform,sys;"
        "print(json.dumps({'version':list(sys.version_info[:3]),"
        "'releaselevel':sys.version_info.releaselevel,"
        "'machine':platform.machine(),'executable':sys.executable}))"
    )
    try:
        completed = subprocess.run(
            [str(path), "-I", "-B", "-c", code],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Z2InstallerError(f"cannot execute isolated Plasma Python {path}: {exc}") from exc
    if completed.returncode != 0:
        raise Z2InstallerError(
            f"isolated Plasma Python failed to start: {completed.stdout.strip()}"
        )
    try:
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        raise Z2InstallerError("isolated Plasma Python probe returned invalid output") from exc
    if not isinstance(payload, dict):
        raise Z2InstallerError("isolated Plasma Python probe did not return an object")
    return payload


def validate_plasma_python(
    path: Path,
    *,
    product_root: Path = Path("/opt/plasma"),
    probe: Callable[[Path], Mapping[str, object]] = _default_python_probe,
) -> PythonRuntime:
    if not path.is_absolute():
        raise Z2InstallerError("--plasma-python must be an absolute path")
    resolved = path.resolve()
    python_root = (product_root / "python").resolve()
    try:
        resolved.relative_to(python_root)
    except ValueError as exc:
        raise Z2InstallerError(
            f"isolated Plasma Python must live under {python_root}; got {resolved}"
        ) from exc
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise Z2InstallerError(f"isolated Plasma Python is not executable: {resolved}")

    payload = probe(resolved)
    raw_version = payload.get("version")
    if (
        not isinstance(raw_version, list)
        or len(raw_version) < 3
        or not all(isinstance(item, int) for item in raw_version[:3])
    ):
        raise Z2InstallerError("isolated Plasma Python probe did not report a valid version")
    version_tuple = tuple(int(item) for item in raw_version[:3])
    if version_tuple < MIN_PYTHON:
        raise Z2InstallerError(
            f"isolated Plasma Python {version_tuple[0]}.{version_tuple[1]}.{version_tuple[2]} < required 3.11"
        )
    releaselevel = str(payload.get("releaselevel", ""))
    if releaselevel != "final":
        raise Z2InstallerError(
            f"isolated Plasma Python must be a final release, got releaselevel={releaselevel!r}"
        )
    architecture = str(payload.get("machine", "")).lower()
    if architecture not in {"armv7", "armv7l"}:
        raise Z2InstallerError(
            f"isolated Plasma Python is not running as ARMv7: {architecture!r}"
        )
    probed_executable = Path(str(payload.get("executable", ""))).resolve()
    if probed_executable != resolved:
        raise Z2InstallerError(
            f"isolated Plasma Python executable drift: requested {resolved}, runtime reported {probed_executable}"
        )
    return PythonRuntime(
        path=resolved,
        version=".".join(str(item) for item in version_tuple),
        architecture=architecture,
        releaselevel=releaselevel,
    )


def _validate_gateway_host(value: str) -> str:
    try:
        address = ipaddress.ip_address(value)
    except ValueError as exc:
        raise Z2InstallerError("--gateway-host must be an explicit IP address") from exc
    if address.version != 4 or address.is_unspecified or address.is_loopback or address.is_multicast:
        raise Z2InstallerError("--gateway-host must be a non-loopback unicast IPv4 address")
    return str(address)


def render_ppu_config(
    *,
    ppu_id: str,
    facility_id: str,
    display_name: str,
    state_root: Path,
    log_root: Path,
    site_count: int = MAX_SUPPORTED_SITES,
) -> str:
    for label, value in (
        ("ppu-id", ppu_id),
        ("facility-id", facility_id),
        ("display-name", display_name),
    ):
        if not value or "\n" in value or "\r" in value:
            raise Z2InstallerError(f"{label} must be a non-empty single-line value")
    if type(site_count) is not int or not 1 <= site_count <= MAX_SUPPORTED_SITES:
        raise Z2InstallerError("site_count must be an integer between 1 and 8")
    return "\n".join(
        [
            "ppu:",
            f"  id: {json.dumps(ppu_id)}",
            f"  facility_id: {json.dumps(facility_id)}",
            '  model: "PYNQ-Z2"',
            f"  display_name: {json.dumps(display_name)}",
            "",
            "server:",
            "  host: 127.0.0.1",
            "  port: 9900",
            f"  max_supported_sites: {MAX_SUPPORTED_SITES}",
            f"  max_concurrent_jobs: {site_count}",
            "  max_queue_depth_per_site: 16",
            f"  output_root: {state_root / 'output'}",
            f"  log_root: {log_root}",
            "  max_metadata_bytes: 65536",
            "  max_map_bytes: 1048576",
            "  max_binary_bytes: 67108864",
            "",
            render_default_sites(site_count),
        ]
    )


def render_default_sites(max_supported_sites: int = MAX_SUPPORTED_SITES) -> str:
    """Every supported Site exists, disabled, so the Gateway desired-state path
    (which edits existing Sites only) can enable and configure any of them."""
    lines = ["sites:"]
    for site_id in range(1, max_supported_sites + 1):
        lines.append(
            # No target: the exact ICPN is an explicit operator selection.
            f'  - {{id: {site_id}, enabled: false, interface: "mock"}}'
        )
    return "\n".join(lines) + "\n"


def _render_base_systemd_units(
    *,
    paths: InstallPaths,
    python_runtime: PythonRuntime,
    gateway_host: str,
) -> dict[str, str]:
    current_runtime = paths.current / "runtime"
    app = current_runtime / "ppu" / "ppu.pyz"
    config = paths.config_root / "ppu.yaml"
    common = [
        "User=plasma",
        "Group=plasma",
        "Restart=on-failure",
        "RestartSec=2",
        "NoNewPrivileges=true",
        "PrivateTmp=true",
        "ProtectHome=true",
        "ProtectSystem=strict",
        "Environment=PYTHONUNBUFFERED=1",
    ]
    server = "\n".join(
        [
            "[Unit]",
            "Description=Plasma PPU Programming Server",
            "After=network.target",
            "",
            "[Service]",
            "Type=simple",
            *common,
            f"ReadWritePaths={paths.state_root} {paths.log_root}",
            f"ExecStart={python_runtime.path} {app} server --config {config}",
            "",
            "[Install]",
            "WantedBy=multi-user.target",
            "",
        ]
    )
    gateway = "\n".join(
        [
            "[Unit]",
            "Description=Plasma Gateway",
            "After=network-online.target plasma-server.service",
            "Wants=network-online.target",
            "Requires=plasma-server.service",
            "",
            "[Service]",
            "Type=simple",
            *common,
            f"ReadWritePaths={paths.state_root} {paths.log_root} {paths.config_root}",
            (
                f"ExecStart={python_runtime.path} {app} gateway "
                f"--ppu-config {config} "
                f"--host {gateway_host} --port 18080 "
                # LOM-P2A-2 G13: every Gateway write is bound to the current
                # PPU controller via the root Bootstrap admission socket.
                f"--controller-admission-socket {CONTROLLER_ADMISSION_SOCKET} "
                "--plasma-host 127.0.0.1 --plasma-port 9900 "
                f"--output-root {paths.state_root / 'gateway-output'}"
            ),
            "",
            "[Install]",
            "WantedBy=multi-user.target",
            "",
        ]
    )
    return {"plasma-server.service": server, "plasma-web.service": gateway}


def _ensure_service_account() -> None:
    def ensure(user_name: str, home: str) -> tuple[int, int]:
        try:
            user = pwd.getpwnam(user_name)
        except KeyError:
            user = None
        try:
            group = grp.getgrnam(user_name)
        except KeyError:
            group = None
        if user is None and group is None:
            try:
                subprocess.run(
                    ["useradd", "--system", "--no-create-home", "--home-dir", home,
                     "--shell", "/usr/sbin/nologin", "--user-group", user_name],
                    check=True,
                )
                user = pwd.getpwnam(user_name)
                group = grp.getgrnam(user_name)
            except (OSError, KeyError, subprocess.CalledProcessError) as exc:
                raise Z2InstallerError(f"cannot create {user_name} service identity") from exc
        if (user is None or group is None or user.pw_gid != group.gr_gid
                or user.pw_uid == 0 or group.gr_gid == 0):
            raise Z2InstallerError(
                f"existing {user_name} user/group identity is incomplete or mismatched; refusing to mutate it"
            )
        return user.pw_uid, group.gr_gid

    runtime = ensure(SERVICE_USER, "/var/lib/plasma")
    package = ensure("plasma-package", "/nonexistent")
    if runtime[0] == package[0] or runtime[1] == package[1]:
        raise Z2InstallerError("Stage C package identity must be distinct from Runtime")
    if any(group.gr_gid == runtime[1] and "plasma-package" in group.gr_mem
           for group in grp.getgrall()):
        raise Z2InstallerError("Stage C package account must not belong to Runtime group")


def _repair_admission_socket_dac(path: Path, group_id: int) -> bool:
    """Bootstrap can predate the plasma group. Repair only its root-owned
    Unix socket, to the same 0660 policy used by AdmissionServer itself.
    No restart, credential or authentication change is required."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False  # Bootstrap / G13 readiness is verified by the existing caller.
    parent = path.parent.lstat()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0
            or parent.st_mode & 0o022 or not stat.S_ISSOCK(info.st_mode)
            or info.st_uid != 0):
        raise Z2InstallerError("controller admission socket is not a trusted root-owned socket")
    if info.st_gid == group_id and stat.S_IMODE(info.st_mode) == 0o660:
        return False
    os.chown(path, 0, group_id, follow_symlinks=False)
    os.chmod(path, 0o660)
    return True


def _prepare_config_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise Z2InstallerError(f"managed config root is not a regular directory: {path}")
    try:
        group = grp.getgrnam(SERVICE_GROUP)
    except KeyError as exc:
        raise Z2InstallerError("plasma service group is unavailable") from exc
    os.chown(path, 0, group.gr_gid)
    path.chmod(CONFIG_ROOT_MODE)


def _chown_tree(path: Path, user: str, group: str) -> None:
    uid = pwd.getpwnam(user).pw_uid
    gid = grp.getgrnam(group).gr_gid
    for item in [path, *path.rglob("*")]:
        os.chown(item, uid, gid)


def _atomic_symlink(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    temporary = link.with_name(link.name + ".new")
    try:
        temporary.unlink()
    except FileNotFoundError:
        pass
    os.symlink(str(target), str(temporary))
    os.replace(temporary, link)


def _systemctl(*args: str) -> None:
    try:
        subprocess.run(["systemctl", *args], check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise Z2InstallerError(f"systemctl {' '.join(args)} failed: {exc}") from exc


def _resource_readiness(gateway_host: str, opener) -> dict[str, object]:
    """Read the PPU status; a resolver is mandatory
    even with no Active Programming Resources yet. No Job or PL action."""
    url = f"http://{gateway_host}:18080/api/status"
    with opener.open(url, timeout=2.0) as response:
        payload = json.loads(response.read(65537).decode("utf-8"))
        if response.status != 200:
            raise Z2InstallerError("INSTALL_RESOURCE_STATUS_UNAVAILABLE")
    ppu = payload.get("ppu") if isinstance(payload, dict) else None
    resources = ppu.get("active_resources") if isinstance(ppu, dict) else None
    state = resources.get("state") if isinstance(resources, dict) else None
    if state not in ("VERIFIED", "UNAVAILABLE"):
        raise Z2InstallerError("INSTALL_RESOURCE_RESOLVER_NOT_WIRED")
    # UNAVAILABLE is normal on a fresh PPU, before its Job resources are
    # installed. Neither state proves provider, FPGA or DUT qualification.
    return {"resolver": "WIRED", "resources": state,
            "programming_qualification": "NOT_RUN"}


def _health_ready(gateway_host: str, *, deadline_s: float = 30.0) -> dict[str, object]:
    """Probe the local Z2 Gateway without inheriting HTTP proxy settings."""
    url = f"http://{gateway_host}:18080/api/health/ready"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + deadline_s
    last = "no response"
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=2.0) as response:
                raw = response.read()
                status = int(response.status)
            payload = json.loads(raw.decode("utf-8"))
            if (
                status == 200
                and isinstance(payload, dict)
                and payload.get("ok") is True
                and payload.get("gateway") == "alive"
                and payload.get("execution") == "ready"
            ):
                return {**payload, "installation_resources": _resource_readiness(gateway_host, opener)}
            last = f"HTTP {status}: {payload!r}"
        except (OSError, urllib.error.URLError, json.JSONDecodeError, UnicodeDecodeError,
                Z2InstallerError) as exc:
            last = str(exc)
        time.sleep(0.25)
    raise Z2InstallerError(f"Plasma Gateway readiness deadline exceeded: {last}")


def _write_text_atomic(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".new")
    temporary.write_text(content, encoding="utf-8")
    temporary.chmod(mode)
    os.replace(temporary, path)


def _write_bytes_atomic(path: Path, content: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".rollback")
    with temporary.open("wb") as stream:
        stream.write(content)
    temporary.chmod(mode)
    os.replace(temporary, path)


def _snapshot_file(path: Path) -> FileSnapshot:
    if not path.exists() and not path.is_symlink():
        return FileSnapshot(path, False, None, None, None, None)
    if not path.is_file() or path.is_symlink():
        raise Z2InstallerError(f"refusing to overwrite non-regular managed file: {path}")
    metadata = path.stat()
    return FileSnapshot(
        path=path,
        existed=True,
        content=path.read_bytes(),
        mode=stat.S_IMODE(metadata.st_mode),
        uid=metadata.st_uid,
        gid=metadata.st_gid,
    )


def _snapshot_directory(path: Path) -> DirectorySnapshot:
    if not path.exists() and not path.is_symlink():
        return DirectorySnapshot(path, False, None, None, None)
    if not path.is_dir() or path.is_symlink():
        raise Z2InstallerError(f"refusing to overwrite non-directory managed config root: {path}")
    metadata = path.stat()
    return DirectorySnapshot(
        path=path,
        existed=True,
        mode=stat.S_IMODE(metadata.st_mode),
        uid=metadata.st_uid,
        gid=metadata.st_gid,
    )


def _restore_file(snapshot: FileSnapshot) -> None:
    if not snapshot.existed:
        try:
            snapshot.path.unlink()
        except FileNotFoundError:
            pass
        return
    assert snapshot.content is not None
    assert snapshot.mode is not None
    assert snapshot.uid is not None
    assert snapshot.gid is not None
    _write_bytes_atomic(snapshot.path, snapshot.content, snapshot.mode)
    os.chown(snapshot.path, snapshot.uid, snapshot.gid)


def _restore_directory(snapshot: DirectorySnapshot) -> None:
    if not snapshot.existed:
        try:
            snapshot.path.rmdir()
        except FileNotFoundError:
            pass
        return
    assert snapshot.mode is not None
    assert snapshot.uid is not None
    assert snapshot.gid is not None
    snapshot.path.chmod(snapshot.mode)
    os.chown(snapshot.path, snapshot.uid, snapshot.gid)


def _service_invocations(units: Sequence[str]) -> dict[str, str]:
    """A running-version witness; absent or inactive units require activation."""
    result = {}
    try:
        for unit in units:
            reply = subprocess.run(["systemctl", "show", unit, "--property=ActiveState,InvocationID"],
                                   capture_output=True, text=True, timeout=5, check=True)
            fields = dict(line.split("=", 1) for line in reply.stdout.splitlines() if "=" in line)
            identity = fields.get("InvocationID", "")
            if fields.get("ActiveState") != "active" or not re.fullmatch(r"[0-9a-f]{32}", identity):
                continue
            result[unit] = identity
    except (OSError, subprocess.SubprocessError):
        return {}
    return result


def _release_fingerprint(root: Path) -> tuple:
    return tuple((str(path.relative_to(root)), info.st_dev, info.st_ino, info.st_mode,
                  info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                 for path in [root, *sorted(root.rglob("*"))]
                 for info in [path.lstat()])


def _copy_release(verified: VerifiedRelease, target: Path, *, in_use: bool = False,
                  proofs: dict | None = None) -> dict[str, object]:
    """Install, reuse or repair the immutable ``releases/<release-id>`` tree.

    Same-release repair (DEP-B B06-04): an installed tree that fails its own
    ``SHA256SUMS`` (corrupt, missing, extra or non-regular member) is rebuilt
    from this transaction's verified input. The damaged tree is renamed aside
    as evidence, never deleted or overwritten in place. ``in_use=True`` (the
    Coordinator's pre-quiesce staging of the release the Runtime currently
    runs) defers the swap to activation, after the Runtime quiesce. A tree
    that verifies but carries a different identity or payload stays a refusal.
    """
    if target.exists() or target.is_symlink():
        if not target.is_dir() or target.is_symlink():
            raise Z2InstallerError(f"release target is not a regular directory: {target}")
        binding = (verified.archive_sha256, _sha256(verified.root / "SHA256SUMS"))
        fingerprint = _release_fingerprint(target)
        key = (str(target), binding)
        try:
            if proofs is None or proofs.get(key) != fingerprint:
                _verify_internal_hashes(target)
                if _release_fingerprint(target) != fingerprint:
                    raise Z2InstallerError("release tree changed during verification")
                if proofs is not None:
                    proofs[key] = fingerprint
        except Z2InstallerError as exc:
            damage = str(exc)
        else:
            existing = _verify_release_manifest(target)
            if existing.get("git_sha") != verified.git_sha or existing.get("product_version") != verified.product_version:
                raise Z2InstallerError(f"release directory collision at {target}")
            # An installed tree that verifies against its own checksums can still
            # be a different build of the same source/version. Reuse only the
            # exact verified payload, never silently change release identity.
            if _sha256(target / "SHA256SUMS") != _sha256(verified.root / "SHA256SUMS"):
                raise Z2InstallerError(f"installed release checksum manifest differs from verified input: {target}")
            _verify_runtime(target)
            return {"action": "reused"}
        if in_use:
            return {"action": "repair_deferred", "damage": damage}
        _stage_release(verified, target)
        preserved = target.with_name(f"{target.name}.damaged-{time.time_ns()}")
        os.replace(target, preserved)
        try:
            os.replace(target.with_name(target.name + ".staging"), target)
        except OSError:
            os.replace(preserved, target)
            raise
        return {"action": "repaired", "damage": damage, "preserved_damaged_tree": str(preserved)}

    _stage_release(verified, target)
    os.replace(target.with_name(target.name + ".staging"), target)
    return {"action": "installed"}


def _stage_release(verified: VerifiedRelease, target: Path) -> None:
    staging = target.with_name(target.name + ".staging")
    if staging.exists():
        if staging.is_symlink() or not staging.is_dir():
            raise Z2InstallerError(f"unsafe stale release staging path: {staging}")
        shutil.rmtree(staging)
    shutil.copytree(verified.root, staging)
    for item in [staging, *staging.rglob("*")]:
        if item.is_dir():
            item.chmod(0o755)
        elif item.is_file():
            item.chmod((item.stat().st_mode & 0o555) | 0o400)


def _previous_current(current: Path) -> Path | None:
    if not current.exists() and not current.is_symlink():
        return None
    if not current.is_symlink():
        raise Z2InstallerError(f"managed current path is not a symlink: {current}")
    raw = Path(os.readlink(current))
    return raw if raw.is_absolute() else (current.parent / raw).resolve()


def _rollback_activation(
    *,
    paths: InstallPaths,
    previous: Path | None,
    snapshots: Sequence[FileSnapshot],
    config_root_snapshot: DirectorySnapshot,
    systemctl: Callable[..., None],
) -> None:
    errors: list[str] = []

    if previous is None:
        for service in ("plasma-web.service", "plasma-server.service"):
            try:
                systemctl("disable", "--now", service)
            except Exception as exc:
                errors.append(f"disable {service}: {exc}")
        try:
            paths.current.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            errors.append(f"remove current: {exc}")
    else:
        try:
            _atomic_symlink(paths.current, previous)
        except OSError as exc:
            errors.append(f"restore current: {exc}")

    for snapshot in snapshots:
        try:
            _restore_file(snapshot)
        except OSError as exc:
            errors.append(f"restore {snapshot.path}: {exc}")

    try:
        _restore_directory(config_root_snapshot)
    except OSError as exc:
        errors.append(f"restore {config_root_snapshot.path}: {exc}")

    try:
        systemctl("daemon-reload")
    except Exception as exc:
        errors.append(f"daemon-reload: {exc}")

    if previous is not None:
        for service in ("plasma-server.service", "plasma-web.service"):
            try:
                systemctl("restart", service)
            except Exception as exc:
                errors.append(f"restart {service}: {exc}")

    if errors:
        raise Z2InstallerError("rollback incomplete: " + "; ".join(errors))


STAGE_C_SERVICES = ("plasma-package-control.service", "plasma-site-worker.service")


def _stage_c_units_module():
    path = Path(__file__).resolve().parent / "ppu_package_units.py"
    spec = importlib.util.spec_from_file_location("ppu_package_units", path)
    if spec is None or spec.loader is None:
        raise Z2InstallerError(f"cannot load Stage C unit renderer: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def render_stage_c_refresh(
    *, paths: InstallPaths, python_runtime: PythonRuntime
) -> list[tuple[Path, str, int]]:
    """Render the complete managed Stage C service set, also on first install."""
    units = _stage_c_units_module()
    out = []
    for name, content in units.render_all(str(python_runtime.path)).items():
        p = Path(name)
        if p.is_relative_to("/etc/systemd/system"):
            destination = paths.systemd_root / p.relative_to("/etc/systemd/system")
        elif p.is_relative_to("/etc/plasma"):
            destination = paths.config_root / p.relative_to("/etc/plasma")
        elif p.is_relative_to("/etc/tmpfiles.d"):
            destination = paths.systemd_root.parent.parent / "tmpfiles.d" / p.name
        else:
            raise Z2InstallerError(f"unexpected Stage C file: {name}")
        out.append((destination, content, 0o640 if p.suffix == ".json" else 0o644))
    return out


def _prepare_stage_c_runtime(paths: InstallPaths) -> None:
    """Create only the three directories declared by the Stage C tmpfiles
    contract, before systemd applies ReadWritePaths. Boot uses tmpfiles."""
    run_root = paths.config_root.parent.parent / "run"
    uid = pwd.getpwnam(SERVICE_USER).pw_uid
    gid = grp.getgrnam(SERVICE_GROUP).gr_gid
    for name, mode, owner, group in (
        ("plasma-package-specs", 0o755, uid, gid),
        ("plasma-package", 0o755, 0, 0),
        ("plasma-z2-swd05", 0o700, 0, 0),
    ):
        p = run_root / name
        p.mkdir(parents=True, exist_ok=True)
        if p.is_symlink() or not p.is_dir():
            raise Z2InstallerError(f"untrusted Stage C runtime directory: {p}")
        os.chown(p, owner, group)
        p.chmod(mode)


def _install_base_release(
    verified: VerifiedRelease,
    *,
    python_runtime: PythonRuntime,
    gateway_host: str,
    paths: InstallPaths,
    ppu_id: str,
    facility_id: str,
    display_name: str,
    site_count: int = MAX_SUPPORTED_SITES,
    systemctl: Callable[..., None] = _systemctl,
    health_check: Callable[[str], Mapping[str, object]] = _health_ready,
    ensure_service_account: Callable[[], None] = _ensure_service_account,
    on_rollback: Callable[[], None] | None = None,
    unit_renderer: Callable[..., dict[str, str]] | None = None,
    config_writer: Callable[[Path, str, int], None] | None = None,
    activation_inputs: Mapping[str, object] | None = None,
    release_proofs: dict | None = None,
    helper_snapshot: FileSnapshot | None = None,
) -> dict[str, object]:
    """``on_rollback`` (Full-Copy) restores the previous control plane and its
    Worker before the previous Runtime is restarted; its failure is a rollback
    failure (recovery required), never a silent success."""
    gateway_host = _validate_gateway_host(gateway_host)
    release_target = paths.releases_root / verified.release_id
    previous = _previous_current(paths.current)

    config_path = paths.config_root / "ppu.yaml"
    server_unit = paths.systemd_root / "plasma-server.service"
    gateway_unit = paths.systemd_root / "plasma-web.service"
    config_root_snapshot = _snapshot_directory(paths.config_root)
    stage_c = render_stage_c_refresh(paths=paths, python_runtime=python_runtime)
    snapshots = tuple(
        _snapshot_file(path)
        for path in (config_path, server_unit, gateway_unit, *(item[0] for item in stage_c))
    )

    if helper_snapshot is not None:
        snapshots += (helper_snapshot,)

    ensure_service_account()
    _prepare_stage_c_runtime(paths)
    _repair_admission_socket_dac(
        paths.config_root.parent.parent / "run/plasma-bootstrap/controller-admission.sock",
        grp.getgrnam(SERVICE_GROUP).gr_gid,
    )
    paths.releases_root.mkdir(parents=True, exist_ok=True)
    paths.install_root.mkdir(parents=True, exist_ok=True)
    _prepare_config_directory(paths.config_root)
    paths.state_root.mkdir(parents=True, exist_ok=True)
    paths.log_root.mkdir(parents=True, exist_ok=True)
    release_tree = _copy_release(verified, release_target, proofs=release_proofs)
    _chown_tree(paths.state_root, SERVICE_USER, SERVICE_GROUP)
    _chown_tree(paths.log_root, SERVICE_USER, SERVICE_GROUP)

    if config_path.is_file():
        config = config_path.read_text(encoding="utf-8")
    else:
        if not all(isinstance(value, str) and value for value in (ppu_id, facility_id, display_name)):
            raise Z2InstallerError("first install requires explicit PPU identity inputs")
        config = render_ppu_config(
            ppu_id=ppu_id,
            facility_id=facility_id,
            display_name=display_name,
            state_root=paths.state_root,
            log_root=paths.log_root,
            site_count=site_count,
        )
    units = (unit_renderer or _render_base_systemd_units)(
        paths=paths,
        python_runtime=python_runtime,
        gateway_host=gateway_host,
    )

    try:
        (config_writer or _write_text_atomic)(config_path, config, 0o640)
        os.chown(
            config_path,
            pwd.getpwnam(SERVICE_USER).pw_uid,
            grp.getgrnam(SERVICE_GROUP).gr_gid,
        )
        _write_text_atomic(server_unit, units["plasma-server.service"])
        _write_text_atomic(gateway_unit, units["plasma-web.service"])
        if helper_snapshot is not None:
            _write_text_atomic(helper_snapshot.path, units[RUNTIME_ACTIVATION_SERVICE])
        for path, text, mode in stage_c:
            _write_text_atomic(path, text, mode)
            os.chown(path, 0, grp.getgrnam(SERVICE_GROUP).gr_gid if path.suffix == ".json" else 0)
        _atomic_symlink(paths.current, release_target)
        managed = (*STAGE_C_SERVICES, "plasma-server.service", "plasma-web.service",
                   RUNTIME_ACTIVATION_SERVICE)
        try:
            last = _read_object(paths.install_root / "last-install.json", "last activation")
        except Z2InstallerError:
            last = {}
        invocations = _service_invocations(managed)
        def proven(unit):
            return (last.get("result") == "PASS" and last.get("release_id") == verified.release_id
                    and invocations.get(unit)
                    and invocations[unit] == (last.get("service_invocations") or {}).get(unit))
        changed_paths = {item.path for item in snapshots if _snapshot_file(item.path) != item}
        units_changed = bool(changed_paths)
        inputs = activation_inputs or {}
        changed = (previous != release_target or release_tree["action"] != "reused"
                   or inputs.get("python_action") != "reused"
                   or inputs.get("control_plane_changed") is not False)
        own_units = {paths.systemd_root / unit for unit in managed}
        shared_stage_change = bool(changed_paths - own_units - {config_path})
        restart_server = (changed or shared_stage_change
                          or bool(changed_paths & {config_path, server_unit})
                          or not proven("plasma-server.service"))
        restart_gateway = (restart_server or gateway_unit in changed_paths
                           or (helper_snapshot is not None and helper_snapshot.path in changed_paths)
                           or not proven("plasma-web.service") or not proven(RUNTIME_ACTIVATION_SERVICE))
        if previous is not None and not restart_gateway:
            try:
                health_check(gateway_host)
            except Exception:
                restart_server = restart_gateway = True
        restarted = []
        if units_changed:
            systemctl("daemon-reload")
        existing = {item.path.name for item in snapshots if item.existed}
        for service in STAGE_C_SERVICES:
            if service in existing and (changed or shared_stage_change or not proven(service)
                                        or paths.systemd_root / service in changed_paths
                                        or (service == "plasma-site-worker.service"
                                            and inputs.get("engine_changed") is not False)):
                systemctl("restart", service)
                restarted.append(service)
        if previous is None or restart_gateway:
            systemctl("enable", "--now", "plasma-server.service")
            systemctl("enable", "--now", "plasma-web.service")
        if previous is not None and restart_gateway:
            # A single systemd transaction coalesces Requires=/PartOf= propagation.
            runtime_units = (["plasma-server.service"] if restart_server else []) + ["plasma-web.service"]
            systemctl("restart", *runtime_units)
            restarted.extend((*runtime_units, RUNTIME_ACTIVATION_SERVICE))
        readiness = dict(health_check(gateway_host))
        for service in STAGE_C_SERVICES:
            systemctl("is-active", "--quiet", service)
    except Exception as activation_exc:
        rollback_errors: list[str] = []
        # Stop/remove only newly introduced Stage C unit files before the
        # Coordinator's old-control-plane restart hook sees them.
        for item in snapshots:
            if not item.existed and item.path.name in STAGE_C_SERVICES:
                try:
                    if item.path.is_file():
                        systemctl("stop", item.path.name)
                        _restore_file(item)
                except Exception as exc:
                    rollback_errors.append(f"remove new Stage C service: {exc}")
        try:
            systemctl("daemon-reload")
        except Exception as exc:
            rollback_errors.append(f"daemon-reload Stage C rollback: {exc}")
        if on_rollback is not None:
            try:
                on_rollback()
            except Exception as exc:
                rollback_errors.append(f"control plane: {exc}")
        try:
            _rollback_activation(
                paths=paths,
                previous=previous,
                snapshots=snapshots,
                config_root_snapshot=config_root_snapshot,
                systemctl=systemctl,
            )
        except Exception as rollback_exc:
            rollback_errors.append(str(rollback_exc))
        if rollback_errors:
            raise Z2InstallerError(
                f"activation failed ({activation_exc}); rollback also failed ({'; '.join(rollback_errors)})"
            ) from activation_exc
        raise Z2InstallerError(
            f"activation failed and previous configuration/release was restored: {activation_exc}"
        ) from activation_exc

    evidence = {
        "schema_version": 1,
        "result": "PASS",
        "evidence_level": "z2-ps-installer-local-health",
        "product_version": verified.product_version,
        "git_sha": verified.git_sha,
        "archive_sha256": verified.archive_sha256,
        "release_id": verified.release_id,
        "release_root": str(release_target),
        "current": str(paths.current),
        "plasma_python": {
            "path": str(python_runtime.path),
            "version": python_runtime.version,
            "architecture": python_runtime.architecture,
            "releaselevel": python_runtime.releaselevel,
        },
        "gateway_host": gateway_host,
        "stage_c": {"managed_files": [str(item[0]) for item in stage_c],
                    "services_active": list(STAGE_C_SERVICES),
                    "python": str(python_runtime.path)},
        "gateway_readiness": {
            "gateway": readiness.get("gateway"),
            "execution": readiness.get("execution"),
        },
        "installation_resources": readiness.get("installation_resources", {"resolver": "NOT_VERIFIED"}),
        "site_desired_state": {
            "config_path": str(config_path),
            "gateway_write_root": str(paths.config_root),
            "runtime_apply_supported": False,
        },
        "previous_release": str(previous) if previous is not None else None,
        "release_tree": release_tree,
        "activation": {
            "restarted": restarted,
            "started": [u for u in managed if u not in restarted
                        and (u not in existing or previous is None)],
            "reused": [u for u in managed if u not in restarted
                       and u in existing and previous is not None],
            "daemon_reload": units_changed,
        },
        "service_invocations": _service_invocations(managed),
        "hardware_boundary": EXPECTED_HARDWARE_BOUNDARY,
        "not_claimed": [
            "Managed PS Loopback",
            "PS-to-PL",
            "FPGA execution",
            "Site I/O",
            "target power",
            "real IC programming",
            "8-Site hardware concurrency",
        ],
    }
    _write_text_atomic(
        paths.install_root / "last-install.json",
        json.dumps(evidence, indent=2, sort_keys=True) + "\n",
    )
    return evidence



def install_verified_bundle_v3(
    verified,
    *,
    archive: Path,
    paths: InstallPaths,
) -> dict[str, object]:
    """B3 ONLY: install an independently admitted/authorized canonical Bundle v3.

    Called solely by the existing locked DeploymentCoordinator. This method
    never executes package content, changes systemd, touches FPGA or DUT, or
    retains an old release. Errors after an attempted write MUST cause the
    Coordinator to enter recovery_required; no implicit B4 rollback.
    """
    if (getattr(verified, "schema", None) != "plasma.ppu.bundle.v3"
            or getattr(verified, "kind", None) != "bundle"
            or not getattr(verified, "packages", None)
            or not isinstance(archive, Path) or archive.is_symlink()
            or not archive.is_file()):
        raise Z2InstallerError("B3_BUNDLE_NOT_VERIFIED")
    if getattr(verified, "actions", ()) != ("install", "verify"):
        raise Z2InstallerError("B3_INSTALL_ONLY_ACTIONS_REQUIRED")
    if (not isinstance(paths, InstallPaths)
            or not paths.product_root.is_absolute()
            or paths.product_root.is_symlink()):
        raise Z2InstallerError("B3_PRODUCT_ROOT_UNTRUSTED")
    if paths.product_root == Path("/opt/plasma") and os.geteuid() != 0:
        raise Z2InstallerError("B3_PRODUCT_ROOT_PRIVILEGE_DENIED")
    # Content-addressed immutable staging: no application name, FPGA profile
    # or test fixture determines a product installation destination. B3 never
    # replaces the single active Asset Set (activation is a separate operation).
    assets_root = paths.product_root / "assets"
    base = assets_root / "staged"
    target = base / verified.archive_sha256
    candidate = base / ("." + verified.archive_sha256 + ".staging")
    if (not re.fullmatch(r"[0-9a-f]{64}", verified.archive_sha256)
            or any(p.is_symlink() for p in (paths.product_root, assets_root, base,
                                            target, candidate))
            or candidate.exists()):
        raise Z2InstallerError("B3_DESTINATION_UNTRUSTED_OR_RECOVERY_REQUIRED")
    if (assets_root.exists() and not assets_root.is_dir()
            or base.exists() and not base.is_dir()):
        raise Z2InstallerError("B3_DESTINATION_INVALID")
    if target.exists() and not target.is_dir():
        raise Z2InstallerError("B3_PREVIOUS_INSTALL_INVALID")
    marker = target / "b3-install.json"
    if target.exists():
        # Only a verified identical set can be reused; no B3 overwrite.
        if marker.is_symlink() or not marker.is_file():
            raise Z2InstallerError("B3_PREVIOUS_INSTALL_NOT_OWNED")
        try:
            previous = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError) as exc:
            raise Z2InstallerError("B3_PREVIOUS_INSTALL_RECEIPT_INVALID") from exc
        if (type(previous) is not dict
                or previous.get("schema") != "plasma.ppu.b3-install.v1"
                or previous.get("bundle_name") != verified.name
                or previous.get("archive_sha256") != verified.archive_sha256):
            raise Z2InstallerError("B3_PREVIOUS_INSTALL_RECEIPT_INVALID")
        for item in target.rglob("*"):
            if item.is_symlink():
                raise Z2InstallerError("B3_PREVIOUS_INSTALL_SYMLINK_DENIED")

    expected_files = {entry.path: entry for entry in verified.files}
    manifest_digest: str | None = None
    resolved_package_order = []
    packages_by_id = {item.id: item for item in verified.packages}
    visiting: set[str] = set()
    seen: set[str] = set()

    def visit(package_id: str) -> None:
        if package_id in visiting:
            raise Z2InstallerError("B3_PACKAGE_DEPENDENCY_CYCLE")
        if package_id in seen:
            return
        visiting.add(package_id)
        package = packages_by_id[package_id]
        for dependency in package.requires:
            if dependency not in packages_by_id:
                raise Z2InstallerError("B3_PACKAGE_DEPENDENCY_MISSING")
            visit(dependency)
        visiting.remove(package_id)
        seen.add(package_id)
        resolved_package_order.append(package_id)

    for package in verified.packages:
        visit(package.id)
    file_order = []
    for package_id in resolved_package_order:
        for item in packages_by_id[package_id].files:
            if not item.path.startswith("payload/packages/" + package_id + "/"):
                raise Z2InstallerError("B3_PACKAGE_FILE_SCOPE_DENIED")
            file_order.append(item)
    if len(file_order) != len(expected_files):
        raise Z2InstallerError("B3_PACKAGE_FILE_SET_DENIED")

    # Recheck content identity at write time, not only at B2/Coordinator.
    if _sha256(archive) != verified.archive_sha256:
        raise Z2InstallerError("B3_ARCHIVE_SHA256_CHANGED")
    if target.exists():
        # An installed Asset Set may be pinned by future Jobs; never destroy
        # or rewrite it during a repeated B3 transaction.
        required = set(expected_files) | {"b3-install.json", "manifest.json"}
        observed = {str(item.relative_to(target)) for item in target.rglob("*")
                    if not item.is_dir()}
        if observed != required or previous.get("files_verified") != len(expected_files):
            raise Z2InstallerError("B3_EXISTING_ASSET_SET_UNTRUSTED")
        if (not (target / "manifest.json").is_file()
                or (target / "manifest.json").is_symlink()
                or previous.get("manifest_sha256") != _sha256(target / "manifest.json")):
            raise Z2InstallerError("B3_EXISTING_MANIFEST_MISMATCH")
        for name, item in expected_files.items():
            file = target / name
            if (file.is_symlink() or not file.is_file()
                    or file.stat().st_size != item.size
                    or _sha256(file) != item.sha256):
                raise Z2InstallerError("B3_EXISTING_FILE_MISMATCH")
        return {"result": "PASS", **previous, "path": str(target)}
    base.mkdir(parents=True, exist_ok=True)
    candidate.mkdir(mode=0o700)
    installed = False
    try:
        with zipfile.ZipFile(archive) as source:
            if set(source.namelist()) != set(expected_files) | {"manifest.json"}:
                raise Z2InstallerError("B3_ARCHIVE_MEMBER_SET_CHANGED")
            # Retain the canonical validated manifest so future Active Set
            # resolution can be based on the exact staged Package inventory.
            manifest_data = source.read("manifest.json")
            if not 0 < len(manifest_data) <= 64 * 1024:
                raise Z2InstallerError("B3_MANIFEST_SIZE_INVALID")
            manifest_digest = hashlib.sha256(manifest_data).hexdigest()
            with (candidate / "manifest.json").open("xb") as descriptor:
                descriptor.write(manifest_data)
                descriptor.flush()
                os.fsync(descriptor.fileno())
            (candidate / "manifest.json").chmod(0o444)
            for item in file_order:
                out = candidate / item.path
                out.parent.mkdir(parents=True, exist_ok=True)
                with source.open(item.path) as input_stream, out.open("xb") as output_stream:
                    digest = hashlib.sha256()
                    size = 0
                    for block in iter(lambda: input_stream.read(1024 * 1024), b""):
                        size += len(block)
                        digest.update(block)
                        if size > item.size:
                            raise Z2InstallerError("B3_FILE_SIZE_CHANGED")
                        output_stream.write(block)
                    output_stream.flush()
                    os.fsync(output_stream.fileno())
                if digest.hexdigest() != item.sha256 or size != item.size:
                    raise Z2InstallerError("B3_FILE_SHA256_CHANGED")
                out.chmod(0o555 if item.executable else 0o444)
        if _sha256(archive) != verified.archive_sha256:
            raise Z2InstallerError("B3_ARCHIVE_CHANGED_DURING_INSTALL")
        for name, item in expected_files.items():
            file = candidate / name
            if (file.is_symlink() or not file.is_file()
                    or file.stat().st_size != item.size
                    or _sha256(file) != item.sha256):
                raise Z2InstallerError("B3_STAGED_FILE_VERIFICATION_FAILED")
        receipt = {
            "schema": "plasma.ppu.b3-install.v1",
            "bundle_name": verified.name,
            "bundle_version": verified.version,
            "source_commit": verified.source_commit,
            "archive_sha256": verified.archive_sha256,
            "manifest_sha256": manifest_digest,
            "package_order": resolved_package_order,
            "files_verified": len(expected_files),
            "runtime_activation_executed": False,
            "fpga": "NOT_RUN",
            "dut": "NOT_RUN",
        }
        marker_candidate = candidate / "b3-install.json"
        with marker_candidate.open("x", encoding="utf-8") as output:
            json.dump(receipt, output, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        # Root-owned, read-only (0444) like manifest.json: the non-root
        # Runtime re-verifies the staged Set before a Package Action. Staged
        # content still becomes Active only through the B3 activation.
        marker_candidate.chmod(0o444)
        for directory in candidate.rglob("*"):
            if directory.is_dir():
                directory.chmod(0o755)
        candidate.chmod(0o755)
        # A content-addressed destination is immutable: never replace or
        # delete an existing set, even in development mode.
        if target.exists():
            raise Z2InstallerError("B3_STAGED_SET_CONFLICT")
        os.replace(candidate, target)
        installed = True
        for name, item in expected_files.items():
            file = target / name
            if (not file.is_file() or file.is_symlink()
                    or file.stat().st_size != item.size
                    or _sha256(file) != item.sha256):
                raise Z2InstallerError("B3_INSTALLED_FILE_VERIFICATION_FAILED")
        if json.loads((target / "b3-install.json").read_text(encoding="utf-8")) != receipt:
            raise Z2InstallerError("B3_INSTALL_RECEIPT_MISMATCH")
        directory = os.open(base, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return {"result": "PASS", **receipt, "path": str(target)}
    except Exception:
        # Keep a failed candidate for forensic inspection. Recovery guard stays
        # locked by the Coordinator; an operator must resolve it explicitly.
        if installed:
            pass
        raise


def _require_target_baseline() -> None:
    if platform.system() != "Linux":
        raise Z2InstallerError("Z2 installer requires Linux")
    machine = platform.machine().lower()
    if machine not in {"armv7", "armv7l"}:
        raise Z2InstallerError(f"Z2 installer requires ARMv7, got {machine}")
    if not Path("/run/systemd/system").is_dir():
        raise Z2InstallerError("systemd is not running")
    if os.geteuid() != 0:
        raise Z2InstallerError("installation requires root privileges")



SERVER_CONTROL_SOCKET = Path("/run/plasma-server/control.sock")
RUNTIME_ACTIVATION_SOCKET = Path("/run/plasma-runtime-activation/helper.sock")
RUNTIME_ACTIVATION_SERVICE = "plasma-runtime-activation.service"


def render_runtime_activation_unit(*, paths, python_runtime) -> str:
    app = paths.current / "runtime" / "ppu" / "ppu.pyz"
    return "\n".join(
        [
            "[Unit]",
            "Description=Plasma bounded runtime activation helper",
            "After=plasma-server.service",
            "Requires=plasma-server.service",
            "PartOf=plasma-web.service",
            "",
            "[Service]",
            "Type=simple",
            "User=root",
            "Group=plasma",
            "RuntimeDirectory=plasma-runtime-activation",
            "RuntimeDirectoryMode=0750",
            "NoNewPrivileges=true",
            "PrivateTmp=true",
            "ProtectHome=true",
            "ProtectSystem=strict",
            "RestrictAddressFamilies=AF_UNIX",
            "Restart=on-failure",
            "RestartSec=2",
            (
                f"ExecStart={python_runtime.path} {app} runtime-activation-helper "
                f"--socket {RUNTIME_ACTIVATION_SOCKET} "
                f"--server-control-socket {SERVER_CONTROL_SOCKET}"
            ),
            "",
        ]
    )


def render_systemd_units(*, paths, python_runtime, gateway_host: str) -> dict[str, str]:
    units = _render_base_systemd_units(
        paths=paths,
        python_runtime=python_runtime,
        gateway_host=gateway_host,
    )
    server = units["plasma-server.service"]
    server = server.replace(
        "Type=simple\n",
        "Type=simple\nRuntimeDirectory=plasma-server\nRuntimeDirectoryMode=0700\n",
        1,
    )
    server = server.replace(
        f" server --config {paths.config_root / 'ppu.yaml'}",
        f" server --config {paths.config_root / 'ppu.yaml'} --runtime-control-socket {SERVER_CONTROL_SOCKET}",
        1,
    )

    gateway = units["plasma-web.service"]
    gateway = gateway.replace(
        "After=network-online.target plasma-server.service",
        f"After=network-online.target plasma-server.service {RUNTIME_ACTIVATION_SERVICE}",
        1,
    )
    gateway = gateway.replace(
        "Requires=plasma-server.service",
        f"Requires=plasma-server.service {RUNTIME_ACTIVATION_SERVICE}",
        1,
    )
    gateway = gateway.replace(
        f"--ppu-config {paths.config_root / 'ppu.yaml'} ",
        f"--ppu-config {paths.config_root / 'ppu.yaml'} --runtime-activation-socket {RUNTIME_ACTIVATION_SOCKET} ",
        1,
    )
    return {
        "plasma-server.service": server,
        "plasma-web.service": gateway,
        RUNTIME_ACTIVATION_SERVICE: render_runtime_activation_unit(
            paths=paths,
            python_runtime=python_runtime,
        ),
    }


def migrate_empty_sites(content: bytes) -> str | None:
    """Return the config with the legacy empty Site list replaced, else None.

    Only the exact installer-rendered top-level line ``sites: []`` qualifies;
    any other (operator- or Gateway-maintained) Site list is preserved as is.
    """
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return None
    lines = text.splitlines(keepends=True)
    matches = [index for index, line in enumerate(lines) if line.rstrip("\r\n") == "sites: []"]
    if len(matches) != 1 or any(
        line.startswith("sites") for index, line in enumerate(lines) if index != matches[0]
    ):
        return None
    lines[matches[0]] = render_default_sites()
    return "".join(lines)


def install_release(
    verified,
    *,
    python_runtime,
    gateway_host: str,
    paths,
    ppu_id: str,
    facility_id: str,
    display_name: str,
    site_count: int = MAX_SUPPORTED_SITES,
    systemctl=_systemctl,
    health_check=_health_ready,
    ensure_service_account=_ensure_service_account,
    on_rollback=None,
    activation_inputs=None,
    release_proofs=None,
) -> dict[str, object]:
    # Reject invalid fresh-install topology before any files or units are touched.
    if type(site_count) is not int or not 1 <= site_count <= MAX_SUPPORTED_SITES:
        raise Z2InstallerError("site_count must be an integer between 1 and 8")
    config_path = paths.config_root / "ppu.yaml"
    if not config_path.is_file() and not all(
            isinstance(value, str) and value for value in (ppu_id, facility_id, display_name)):
        raise Z2InstallerError("first install requires explicit PPU identity inputs")
    helper_unit = paths.systemd_root / RUNTIME_ACTIVATION_SERVICE
    helper_snapshot = _snapshot_file(helper_unit)
    existing_config = _snapshot_file(config_path)

    units = render_systemd_units(
        paths=paths,
        python_runtime=python_runtime,
        gateway_host=_validate_gateway_host(gateway_host),
    )

    helper_unit.parent.mkdir(parents=True, exist_ok=True)

    original_writer = _write_text_atomic

    migrated_sites = False

    def preserving_writer(path: Path, content: str, mode: int = 0o644) -> None:
        nonlocal migrated_sites
        if path == config_path and existing_config.existed:
            if _snapshot_file(path) != existing_config:
                raise Z2InstallerError("PPU configuration changed during deployment")
            migrated = migrate_empty_sites(existing_config.content or b"")
            if migrated is None:
                path.chmod(0o640)
                return
            migrated_sites = True
            original_writer(path, migrated, 0o640)
            return
        original_writer(path, content, mode)

    try:
        evidence = _install_base_release(
            verified,
            python_runtime=python_runtime,
            gateway_host=gateway_host,
            paths=paths,
            ppu_id=ppu_id,
            facility_id=facility_id,
            display_name=display_name,
            site_count=site_count,
            systemctl=systemctl,
            health_check=health_check,
            ensure_service_account=ensure_service_account,
            on_rollback=on_rollback,
            unit_renderer=render_systemd_units,
            config_writer=preserving_writer,
            activation_inputs=activation_inputs,
            release_proofs=release_proofs,
            helper_snapshot=helper_snapshot,
        )
    except Exception as activation_exc:
        helper_rollback_errors: list[str] = []
        try:
            _restore_file(helper_snapshot)
        except Exception as exc:
            helper_rollback_errors.append(f"restore helper unit: {exc}")
        try:
            systemctl("daemon-reload")
        except Exception as exc:
            helper_rollback_errors.append(f"daemon-reload helper rollback: {exc}")
        if helper_snapshot.existed:
            try:
                systemctl("restart", RUNTIME_ACTIVATION_SERVICE)
            except Exception as exc:
                helper_rollback_errors.append(f"restart previous helper: {exc}")
        if helper_rollback_errors:
            raise Z2InstallerError(
                f"{activation_exc}; runtime activation helper rollback also failed: "
                + "; ".join(helper_rollback_errors)
            ) from activation_exc
        raise

    # The helper is deliberately not independently enabled. plasma-web.service
    # Requires= it, so Gateway lifecycle owns helper start/stop and rollback via
    # PartOf=plasma-web.service. This avoids a post-activation enable step that
    # could leave an otherwise successful release only partially committed.
    site_state = evidence.get("site_desired_state")
    if isinstance(site_state, dict):
        site_state["runtime_apply_supported"] = True
        site_state["runtime_activation_socket"] = str(RUNTIME_ACTIVATION_SOCKET)
        site_state["server_control_socket"] = str(SERVER_CONTROL_SOCKET)
        site_state["upgrade_preserves_existing_config"] = True
        site_state["empty_sites_migrated_to_defaults"] = migrated_sites
    evidence["runtime_activation"] = {
        "service": RUNTIME_ACTIVATION_SERVICE,
        "lifecycle_owner": "plasma-web.service",
        "scope": "restart-plasma-server-only",
        "server_authoritative_quiesce": True,
        "quiesce_ttl_bounded": True,
    }
    original_writer(
        paths.install_root / "last-install.json",
        json.dumps(evidence, indent=2, sort_keys=True) + "\n",
    )
    return evidence


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install a verified Plasma PPU release on PYNQ-Z2 without replacing PYNQ System Python"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    verify = sub.add_parser("verify", help="verify release integrity and PS-only runtime boundary")
    verify.add_argument("--release-artifact", required=True, type=Path)
    verify.add_argument("--sidecar", type=Path)

    install = sub.add_parser("install", help="install and activate one PS-only PPU release")
    install.add_argument("--release-artifact", required=True, type=Path)
    install.add_argument("--sidecar", type=Path)
    install.add_argument("--plasma-python", required=True, type=Path)
    install.add_argument("--gateway-host", required=True)
    install.add_argument("--ppu-id", default="z2-dev-01")
    install.add_argument("--facility-id", default="lab")
    install.add_argument("--display-name", default="Plasma Z2 PS")
    install.add_argument("--site-count", type=int, default=MAX_SUPPORTED_SITES,
                         help="Site topology for a fresh ppu.yaml (1..8); upgrades retain existing config")
    install.add_argument("--product-root", type=Path, default=Path("/opt/plasma"))
    install.add_argument("--config-root", type=Path, default=Path("/etc/plasma"))
    install.add_argument("--state-root", type=Path, default=Path("/var/lib/plasma"))
    install.add_argument("--log-root", type=Path, default=Path("/var/log/plasma"))
    install.add_argument("--systemd-root", type=Path, default=Path("/etc/systemd/system"))
    args = parser.parse_args(argv)

    try:
        with tempfile.TemporaryDirectory(prefix="plasma-z2-installer-") as temporary:
            verified = verify_release(
                args.release_artifact,
                sidecar=args.sidecar,
                extract_to=Path(temporary) / "verified",
            )
            if args.command == "verify":
                print(
                    json.dumps(
                        {
                            "result": "PASS",
                            "product_version": verified.product_version,
                            "git_sha": verified.git_sha,
                            "archive_sha256": verified.archive_sha256,
                            "hardware_boundary": EXPECTED_HARDWARE_BOUNDARY,
                        },
                        indent=2,
                        sort_keys=True,
                    )
                )
                return 0

            _require_target_baseline()
            paths = InstallPaths(
                product_root=args.product_root,
                config_root=args.config_root,
                state_root=args.state_root,
                log_root=args.log_root,
                systemd_root=args.systemd_root,
            )
            python_runtime = validate_plasma_python(
                args.plasma_python,
                product_root=paths.product_root,
            )
            evidence = install_release(
                verified,
                python_runtime=python_runtime,
                gateway_host=args.gateway_host,
                paths=paths,
                ppu_id=args.ppu_id,
                facility_id=args.facility_id,
                display_name=args.display_name,
                site_count=args.site_count,
            )
            print(json.dumps(evidence, indent=2, sort_keys=True))
            return 0
    except (OSError, subprocess.SubprocessError, Z2InstallerError) as exc:
        print(f"ppu-z2-installer: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
