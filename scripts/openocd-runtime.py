#!/usr/bin/env python3
"""Build, verify, and install a Plasma-owned OpenOCD runtime artifact.

The runtime is versioned independently from the PPU application release and is
installed below /opt/plasma/programming-engines/openocd. Packaging and
installation do not enable physical programming. The artifact manifest keeps
hardware_runtime_ready false until a later Z2/adapter/target qualification
explicitly promotes that boundary.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from typing import Mapping, Sequence

ROOT_NAME = "plasma-openocd"
SCHEMA_VERSION = 1            # legacy: install_root bound to runtime_id
SCHEMA_VERSION_V2 = 2         # relocatable, content-addressed engine_id
ENGINE_ID_DIGEST_CHARS = 16
# Pre-install rejection contract (shared with plasmactl and the kit tool).
EXIT_PREINSTALL_REFUSED = 3
PREINSTALL_REFUSAL_PREFIX = "PLASMA_PREINSTALL_REFUSAL="
SUPPORTED_ARCHITECTURES = {"x86_64": 62, "armv7l": 40}
MAX_ARCHIVE_FILES = 50000
MAX_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024
VERSION_PATTERN = re.compile(r"Open On-Chip Debugger\s+([0-9]+\.[0-9]+\.[0-9]+(?:\+dev)?)")
VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:\+dev)?")


class OpenOCDRuntimeArtifactError(RuntimeError):
    code = "OPENOCD_ARTIFACT_INVALID"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class OpenOCDPreinstallRefused(OpenOCDRuntimeArtifactError):
    """Refused before the installer changed anything on the target."""


def engine_id_for(runtime_id: str, payload_sha256: str) -> str:
    """Content-addressed engine identity: the same id never names other bytes
    (the payload includes the architecture-specific binary)."""
    return f"{runtime_id}-{payload_sha256[:ENGINE_ID_DIGEST_CHARS]}"


def _canonical_sha256(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_architecture(value: str) -> str:
    normalized = value.strip().lower()
    aliases = {
        "amd64": "x86_64",
        "x86_64": "x86_64",
        "armv7": "armv7l",
        "armv7l": "armv7l",
    }
    try:
        return aliases[normalized]
    except KeyError as exc:
        raise OpenOCDRuntimeArtifactError(
            f"unsupported OpenOCD runtime architecture: {value!r}"
        ) from exc


def _probe_openocd(path: Path) -> tuple[str, str]:
    try:
        completed = subprocess.run(
            [str(path), "--version"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OpenOCDRuntimeArtifactError(f"cannot execute OpenOCD {path}: {exc}") from exc
    output = completed.stdout.strip()
    if completed.returncode != 0:
        raise OpenOCDRuntimeArtifactError(
            f"OpenOCD version probe failed for {path}: {output}"
        )
    match = VERSION_PATTERN.search(output)
    if match is None:
        raise OpenOCDRuntimeArtifactError(
            f"OpenOCD version probe returned an unexpected banner: {output!r}"
        )
    return match.group(1), output


def _ldd_dependencies(path: Path) -> list[str]:
    try:
        completed = subprocess.run(
            ["ldd", str(path)],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OpenOCDRuntimeArtifactError(f"cannot inspect OpenOCD shared libraries: {exc}") from exc
    output = completed.stdout.strip()
    if completed.returncode != 0:
        raise OpenOCDRuntimeArtifactError(
            f"OpenOCD shared-library inspection failed: {output}"
        )
    # Load addresses vary per process (ASLR); only the resolution is evidence.
    lines = [re.sub(r"\s*\(0x[0-9a-fA-F]+\)", "", line.strip())
             for line in output.splitlines() if line.strip()]
    if not lines:
        raise OpenOCDRuntimeArtifactError("OpenOCD shared-library inspection returned no data")
    missing = [line for line in lines if "not found" in line]
    if missing:
        raise OpenOCDRuntimeArtifactError(
            "OpenOCD has unresolved shared-library dependencies: " + "; ".join(missing)
        )
    return lines


def _elf_architecture(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            header = stream.read(20)
    except OSError as exc:
        raise OpenOCDRuntimeArtifactError(f"cannot read OpenOCD ELF header: {exc}") from exc
    if len(header) < 20 or header[:4] != b"\x7fELF":
        raise OpenOCDRuntimeArtifactError("OpenOCD executable is not an ELF binary")
    endian = header[5]
    if endian == 1:
        machine = struct.unpack("<H", header[18:20])[0]
    elif endian == 2:
        machine = struct.unpack(">H", header[18:20])[0]
    else:
        raise OpenOCDRuntimeArtifactError("OpenOCD ELF header has an invalid endianness")
    for architecture, expected_machine in SUPPORTED_ARCHITECTURES.items():
        if machine == expected_machine:
            return architecture
    raise OpenOCDRuntimeArtifactError(f"unsupported OpenOCD ELF machine: {machine}")


def _iter_regular_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise OpenOCDRuntimeArtifactError(
                f"OpenOCD runtime staging contains a symlink after dereference: {path}"
            )
        if path.is_file():
            files.append(path)
        elif not path.is_dir():
            raise OpenOCDRuntimeArtifactError(
                f"OpenOCD runtime staging contains an unsupported file type: {path}"
            )
    return files


def _write_internal_hashes(root: Path) -> None:
    sums = root / "SHA256SUMS"
    lines = []
    for path in _iter_regular_files(root):
        if path == sums:
            continue
        lines.append(f"{_sha256(path)}  {path.relative_to(root).as_posix()}")
    sums.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _payload_sha256(root: Path) -> str:
    """Hash staged paths, types, modes, sizes, and regular-file bytes."""

    if root.is_symlink() or not root.is_dir():
        raise OpenOCDRuntimeArtifactError(f"OpenOCD payload root is not a directory: {root}")
    digest = hashlib.sha256()
    root_mode = root.stat().st_mode & 0o777
    digest.update(b"d")
    digest.update(struct.pack(">I", 0))
    digest.update(struct.pack(">I", root_mode))
    digest.update(struct.pack(">Q", 0))
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise OpenOCDRuntimeArtifactError(
                f"OpenOCD runtime staging contains a symlink after dereference: {path}"
            )
        relative = path.relative_to(root).as_posix().encode("utf-8")
        stat = path.stat()
        mode = stat.st_mode & 0o777
        if path.is_dir():
            kind = b"d"
            size = 0
        elif path.is_file():
            kind = b"f"
            size = stat.st_size
        else:
            raise OpenOCDRuntimeArtifactError(
                f"OpenOCD runtime staging contains an unsupported file type: {path}"
            )
        digest.update(kind)
        digest.update(struct.pack(">I", len(relative)))
        digest.update(relative)
        digest.update(struct.pack(">I", mode))
        digest.update(struct.pack(">Q", size))
        if path.is_file():
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
    return digest.hexdigest()


def _write_sidecar(artifact: Path) -> Path:
    sidecar = Path(str(artifact) + ".sha256")
    sidecar.write_text(f"{_sha256(artifact)}  {artifact.name}\n", encoding="utf-8")
    return sidecar


def _normalized_tarinfo(info: tarfile.TarInfo) -> tarfile.TarInfo:
    """Remove host/time ownership metadata without changing payload permissions."""

    info.mtime = 0
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.pax_headers = {}
    if info.name.rstrip("/") == ROOT_NAME:
        info.mode = 0o755
    return info


def _write_reproducible_archive(root: Path, artifact: Path) -> None:
    """Create stable tar+gzip bytes for an identical staged payload tree."""

    with artifact.open("wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as compressed:
            with tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive:
                archive.add(
                    root,
                    arcname=ROOT_NAME,
                    recursive=True,
                    filter=_normalized_tarinfo,
                )


def _validate_source_commit(value: str) -> str:
    commit = value.strip().lower()
    if len(commit) != 40 or any(ch not in "0123456789abcdef" for ch in commit):
        raise OpenOCDRuntimeArtifactError("OpenOCD source commit must be a full 40-character SHA")
    return commit


def _validate_version(value: str) -> str:
    version = value.strip()
    if VERSION_RE.fullmatch(version) is None:
        raise OpenOCDRuntimeArtifactError(f"invalid OpenOCD version: {value!r}")
    return version


def build_artifact(
    *,
    prefix: Path,
    output_dir: Path,
    version: str,
    source_commit: str,
    architecture: str,
    build_inputs: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Package an installed prefix as a relocatable, content-addressed engine.

    ``build_inputs`` is the external provenance of the build (base image,
    toolchain, recipe, source date); it never changes the payload identity.
    """
    if not isinstance(build_inputs, Mapping) or not build_inputs:
        raise OpenOCDRuntimeArtifactError("OpenOCD build inputs are required")
    build_inputs = dict(build_inputs)
    prefix = prefix.resolve()
    output_dir = output_dir.resolve()
    version = _validate_version(version)
    source_commit = _validate_source_commit(source_commit)
    architecture = _normalize_architecture(architecture)
    host_architecture = _normalize_architecture(platform.machine())
    if host_architecture != architecture:
        raise OpenOCDRuntimeArtifactError(
            f"build host architecture mismatch: expected {architecture}, got {host_architecture}"
        )
    binary = prefix / "bin" / "openocd"
    scripts = prefix / "share" / "openocd" / "scripts"
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise OpenOCDRuntimeArtifactError(f"OpenOCD executable is missing: {binary}")
    for required in (scripts / "target", scripts / "interface"):
        if not required.is_dir():
            raise OpenOCDRuntimeArtifactError(
                f"OpenOCD installed script directory is missing: {required}"
            )
    elf_architecture = _elf_architecture(binary)
    if elf_architecture != architecture:
        raise OpenOCDRuntimeArtifactError(
            f"OpenOCD binary architecture mismatch: expected {architecture}, got {elf_architecture}"
        )
    probed_version, version_banner = _probe_openocd(binary)
    if probed_version != version:
        raise OpenOCDRuntimeArtifactError(
            f"OpenOCD version mismatch: expected {version}, got {probed_version}"
        )
    dependencies = _ldd_dependencies(binary)

    runtime_id = f"{version}-{source_commit[:12]}"
    output_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="plasma-openocd-runtime-") as temporary:
        root = Path(temporary) / ROOT_NAME
        payload = root / "payload"
        root.mkdir(parents=True)
        shutil.copytree(prefix, payload, symlinks=False)
        payload_sha256 = _payload_sha256(payload)
        engine_id = engine_id_for(runtime_id, payload_sha256)
        artifact = output_dir / f"plasma-openocd-{engine_id}-linux-{architecture}.tar.gz"
        sidecar = Path(str(artifact) + ".sha256")
        if artifact.exists() or sidecar.exists():
            raise OpenOCDRuntimeArtifactError(f"refusing to overwrite existing artifact: {artifact}")
        manifest = {
            "schema_version": SCHEMA_VERSION_V2,
            "role": "plasma-openocd-runtime",
            "platform": "linux",
            "architecture": architecture,
            "openocd_version": version,
            "source_commit": source_commit,
            "runtime_id": runtime_id,
            "engine_id": engine_id,
            "payload_sha256": payload_sha256,
            "build_inputs": build_inputs,
            "build_inputs_sha256": _canonical_sha256(build_inputs),
            "relocatable": True,
            "binary": "payload/bin/openocd",
            "scripts_root": "payload/share/openocd/scripts",
            "build_probe": {
                "version_banner": version_banner,
                "shared_library_dependencies": dependencies,
            },
            "qualification_boundary": {
                "hardware_runtime_ready": False,
                "starts_openocd_service": False,
                "qualifies_swd_jtag": False,
                "qualifies_target_power_reset": False,
                "qualifies_real_ic": False,
            },
        }
        (root / "runtime.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        _write_internal_hashes(root)
        _write_reproducible_archive(root, artifact)
    _write_sidecar(artifact)
    artifact_sha256 = _sha256(artifact)
    return {
        "result": "PASS",
        "artifact": str(artifact),
        "sidecar": str(sidecar),
        "runtime_id": runtime_id,
        "engine_id": engine_id,
        "openocd_version": version,
        "architecture": architecture,
        "source_commit": source_commit,
        "payload_sha256": payload_sha256,
        "build_inputs_sha256": manifest["build_inputs_sha256"],
        "artifact_sha256": artifact_sha256,
        "packaging_policy": "normalized-tar-gzip-v1",
        "hardware_runtime_ready": False,
    }


def _verify_sidecar(artifact: Path, sidecar: Path | None) -> str:
    sidecar = Path(str(artifact) + ".sha256") if sidecar is None else sidecar
    try:
        fields = sidecar.read_text(encoding="utf-8").strip().split()
    except OSError as exc:
        raise OpenOCDRuntimeArtifactError(f"cannot read detached SHA-256 sidecar: {exc}") from exc
    if len(fields) != 2 or fields[1].lstrip("*") != artifact.name:
        raise OpenOCDRuntimeArtifactError("detached SHA-256 sidecar does not identify the artifact")
    expected = fields[0].lower()
    if len(expected) != 64 or any(ch not in "0123456789abcdef" for ch in expected):
        raise OpenOCDRuntimeArtifactError("detached SHA-256 sidecar contains an invalid digest")
    actual = _sha256(artifact)
    if actual != expected:
        raise OpenOCDRuntimeArtifactError("OpenOCD runtime artifact SHA-256 mismatch")
    return actual


def _safe_member(name: str) -> PurePosixPath:
    canonical = name.rstrip("/")
    if not canonical or canonical.startswith("/") or "\\" in canonical:
        raise OpenOCDRuntimeArtifactError(f"unsafe archive path: {name!r}")
    pure = PurePosixPath(canonical)
    if ".." in pure.parts or not pure.parts or pure.parts[0] != ROOT_NAME:
        raise OpenOCDRuntimeArtifactError(f"archive member escapes {ROOT_NAME}: {name!r}")
    if pure.as_posix() != canonical:
        raise OpenOCDRuntimeArtifactError(f"archive member is not canonical POSIX form: {name!r}")
    return pure


def _extract_safe(artifact: Path, destination: Path) -> Path:
    destination.mkdir(parents=True, exist_ok=False)
    seen: set[str] = set()
    count = 0
    expanded = 0
    try:
        archive = tarfile.open(artifact, "r:gz")
    except (OSError, tarfile.TarError) as exc:
        raise OpenOCDRuntimeArtifactError(f"cannot open OpenOCD runtime artifact: {exc}") from exc
    with archive:
        for member in archive.getmembers():
            pure = _safe_member(member.name)
            name = pure.as_posix()
            if name in seen:
                raise OpenOCDRuntimeArtifactError(f"duplicate archive member: {name}")
            seen.add(name)
            target = destination / Path(*pure.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                target.chmod(member.mode & 0o777)
                continue
            if not member.isfile():
                raise OpenOCDRuntimeArtifactError(
                    f"non-regular archive member is forbidden: {name}"
                )
            count += 1
            expanded += int(member.size)
            if count > MAX_ARCHIVE_FILES or expanded > MAX_UNCOMPRESSED_BYTES:
                raise OpenOCDRuntimeArtifactError(
                    "OpenOCD runtime artifact exceeds extraction safety limits"
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            if source is None:
                raise OpenOCDRuntimeArtifactError(f"cannot read archive member: {name}")
            with source, target.open("wb") as output:
                shutil.copyfileobj(source, output)
            target.chmod(member.mode & 0o777)
    return destination / ROOT_NAME


def _read_json(path: Path) -> dict[str, object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OpenOCDRuntimeArtifactError(f"cannot read {path.name}: {exc}") from exc
    if not isinstance(payload, dict):
        raise OpenOCDRuntimeArtifactError(f"{path.name} must contain a JSON object")
    return payload


def _verify_hashes(root: Path) -> None:
    sums = root / "SHA256SUMS"
    try:
        lines = sums.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise OpenOCDRuntimeArtifactError(f"cannot read SHA256SUMS: {exc}") from exc
    expected: dict[str, str] = {}
    for line in lines:
        if not line.strip():
            continue
        fields = line.split(maxsplit=1)
        if len(fields) != 2:
            raise OpenOCDRuntimeArtifactError("invalid SHA256SUMS entry")
        digest, name = fields
        name = name.lstrip("*").strip()
        pure = PurePosixPath(name)
        if (
            not name
            or pure.is_absolute()
            or ".." in pure.parts
            or "\\" in name
            or pure.as_posix() != name
            or name == "SHA256SUMS"
        ):
            raise OpenOCDRuntimeArtifactError(f"unsafe SHA256SUMS path: {name!r}")
        digest = digest.lower()
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise OpenOCDRuntimeArtifactError(f"invalid SHA256SUMS digest for {name!r}")
        if name in expected:
            raise OpenOCDRuntimeArtifactError(f"duplicate SHA256SUMS entry: {name}")
        expected[name] = digest
    actual = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and path.name != "SHA256SUMS"
    }
    if actual != set(expected):
        raise OpenOCDRuntimeArtifactError(
            f"artifact file set does not match SHA256SUMS: "
            f"extra={sorted(actual-set(expected))}, missing={sorted(set(expected)-actual)}"
        )
    for name, digest in expected.items():
        if _sha256(root / name) != digest:
            raise OpenOCDRuntimeArtifactError(f"internal SHA-256 mismatch: {name}")


def _verify_installed_payload(source_root: Path, target: Path) -> None:
    expected = {
        path.relative_to(source_root).as_posix(): _sha256(path)
        for path in _iter_regular_files(source_root)
    }
    actual = {
        path.relative_to(target).as_posix(): _sha256(path)
        for path in _iter_regular_files(target)
        if path.name != "plasma-runtime.json"
    }
    if actual != expected:
        raise OpenOCDRuntimeArtifactError(
            "existing OpenOCD runtime content does not match the verified artifact",
            code="OPENOCD_INSTALLED_CONTENT_MISMATCH",
        )


def _safe_relative(value: object, *, field: str) -> PurePosixPath:
    if not isinstance(value, str) or not value:
        raise OpenOCDRuntimeArtifactError(f"runtime manifest is missing {field}")
    pure = PurePosixPath(value)
    if pure.is_absolute() or ".." in pure.parts or pure.as_posix() != value:
        raise OpenOCDRuntimeArtifactError(f"runtime manifest {field} is unsafe")
    return pure


def verify_artifact(
    artifact: Path, *, sidecar: Path | None = None, extract_to: Path
) -> dict[str, object]:
    artifact = artifact.resolve()
    if not artifact.is_file():
        raise OpenOCDRuntimeArtifactError(f"OpenOCD runtime artifact is missing: {artifact}")
    archive_sha256 = _verify_sidecar(artifact, sidecar)
    root = _extract_safe(artifact, extract_to)
    _verify_hashes(root)
    manifest = _read_json(root / "runtime.json")
    schema = manifest.get("schema_version")
    if schema == SCHEMA_VERSION_V3:
        architecture, binary_path = _verify_v3(manifest, root)
        binary = Path(binary_path)
        if not os.access(binary, os.X_OK) or _elf_architecture(binary) != architecture:
            raise OpenOCDRuntimeArtifactError("unified engine binary is not an executable "
                                              f"{architecture} ELF")
        scripts = root / _engine_relative(manifest.get("scripts_root"), field="scripts_root")
        for required_dir in (scripts / "target", scripts / "interface"):
            if not required_dir.is_dir():
                raise OpenOCDRuntimeArtifactError(
                    f"OpenOCD artifact is missing required scripts: {required_dir}")
        probe = manifest.get("build_probe")
        dependencies = probe.get("shared_library_dependencies") if isinstance(probe, dict) else None
        if (not isinstance(dependencies, list) or not dependencies
                or any(not isinstance(d, str) or "not found" in d for d in dependencies)):
            raise OpenOCDRuntimeArtifactError("unified engine dependency evidence is invalid")
        return {"result": "PASS", "archive_sha256": archive_sha256, "manifest": manifest,
                "root": str(root), "binary": str(binary)}
    if schema not in (SCHEMA_VERSION, SCHEMA_VERSION_V2):
        raise OpenOCDRuntimeArtifactError(
            f"runtime manifest mismatch for schema_version: got {schema!r}")
    required = {
        "role": "plasma-openocd-runtime",
        "platform": "linux",
    }
    for field, expected in required.items():
        if manifest.get(field) != expected:
            raise OpenOCDRuntimeArtifactError(
                f"runtime manifest mismatch for {field}: expected {expected!r}, "
                f"got {manifest.get(field)!r}"
            )
    architecture = _normalize_architecture(str(manifest.get("architecture", "")))
    version = _validate_version(str(manifest.get("openocd_version", "")))
    source_commit = _validate_source_commit(str(manifest.get("source_commit", "")))
    runtime_id = str(manifest.get("runtime_id", ""))
    if runtime_id != f"{version}-{source_commit[:12]}":
        raise OpenOCDRuntimeArtifactError("OpenOCD runtime_id does not match version/source commit")
    payload_sha256 = manifest.get("payload_sha256")
    if schema == SCHEMA_VERSION:
        # Legacy: the install directory is the runtime_id itself.
        expected_install_root = f"/opt/plasma/programming-engines/openocd/{runtime_id}"
        if manifest.get("install_root") != expected_install_root:
            raise OpenOCDRuntimeArtifactError("OpenOCD install_root is not canonical")
    else:
        # Relocatable and content-addressed: identity comes from the payload,
        # no install path is embedded, and provenance is hash-bound.
        if "install_root" in manifest or manifest.get("relocatable") is not True:
            raise OpenOCDRuntimeArtifactError("OpenOCD v2 artifact must be relocatable")
        if not isinstance(payload_sha256, str):
            raise OpenOCDRuntimeArtifactError("OpenOCD v2 artifact requires payload_sha256")
        if manifest.get("engine_id") != engine_id_for(runtime_id, payload_sha256):
            raise OpenOCDRuntimeArtifactError("OpenOCD engine_id does not match its payload")
        inputs = manifest.get("build_inputs")
        if (not isinstance(inputs, dict) or not inputs
                or manifest.get("build_inputs_sha256") != _canonical_sha256(inputs)):
            raise OpenOCDRuntimeArtifactError("OpenOCD build inputs are missing or not hash-bound")
    if payload_sha256 is not None:
        if (
            not isinstance(payload_sha256, str)
            or len(payload_sha256) != 64
            or any(ch not in "0123456789abcdef" for ch in payload_sha256)
        ):
            raise OpenOCDRuntimeArtifactError("OpenOCD payload_sha256 is invalid")
        actual_payload_sha256 = _payload_sha256(root / "payload")
        if actual_payload_sha256 != payload_sha256:
            raise OpenOCDRuntimeArtifactError("OpenOCD payload identity mismatch")
    binary_rel = _safe_relative(manifest.get("binary"), field="binary")
    scripts_rel = _safe_relative(manifest.get("scripts_root"), field="scripts_root")
    binary = root / Path(*binary_rel.parts)
    scripts = root / Path(*scripts_rel.parts)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise OpenOCDRuntimeArtifactError("OpenOCD artifact binary is missing or not executable")
    if _elf_architecture(binary) != architecture:
        raise OpenOCDRuntimeArtifactError("OpenOCD artifact ELF architecture does not match manifest")
    for required_dir in (scripts / "target", scripts / "interface"):
        if not required_dir.is_dir():
            raise OpenOCDRuntimeArtifactError(
                f"OpenOCD artifact is missing required scripts: {required_dir}"
            )
    boundary = manifest.get("qualification_boundary")
    expected_boundary = {
        "hardware_runtime_ready": False,
        "starts_openocd_service": False,
        "qualifies_swd_jtag": False,
        "qualifies_target_power_reset": False,
        "qualifies_real_ic": False,
    }
    if boundary != expected_boundary:
        raise OpenOCDRuntimeArtifactError("OpenOCD runtime qualification boundary is invalid")
    probe = manifest.get("build_probe")
    if not isinstance(probe, dict):
        raise OpenOCDRuntimeArtifactError("OpenOCD runtime build_probe is missing")
    dependencies = probe.get("shared_library_dependencies")
    if not isinstance(dependencies, list) or not dependencies or not all(
        isinstance(item, str) and item for item in dependencies
    ):
        raise OpenOCDRuntimeArtifactError(
            "OpenOCD runtime shared-library dependency evidence is invalid"
        )
    if any("not found" in item for item in dependencies):
        raise OpenOCDRuntimeArtifactError(
            "OpenOCD runtime build probe contains unresolved dependencies"
        )
    return {
        "result": "PASS",
        "archive_sha256": archive_sha256,
        "manifest": manifest,
        "root": str(root),
        "binary": str(binary),
        "hardware_runtime_ready": False,
    }


def _require_install_target(architecture: str) -> str:
    if platform.system() != "Linux":
        raise OpenOCDRuntimeArtifactError("OpenOCD runtime installer requires Linux")
    machine = _normalize_architecture(platform.machine())
    if machine != architecture:
        raise OpenOCDRuntimeArtifactError(
            f"OpenOCD runtime installer architecture mismatch: artifact={architecture}, host={machine}"
        )
    if os.geteuid() != 0:
        raise OpenOCDRuntimeArtifactError("OpenOCD runtime installation requires root privileges")
    return machine


def install_artifact(
    artifact: Path,
    *,
    sidecar: Path | None = None,
    product_root: Path = Path("/opt/plasma"),
    require_unified: bool = False,
) -> dict[str, object]:
    """Install (or reuse) one engine; a v2 engine lives in its own
    content-addressed directory, so a different build is never refused as a
    content mismatch and never overwrites an installed engine.

    Any refusal raised before the first write is an ``OpenOCDPreinstallRefused``
    (the target is unchanged); later failures stay ordinary errors.

    ``require_unified`` (PPU Install/Deploy, ADR-0011 / U2): only a v3 Unified
    PLASMA engine is accepted; a Generic (v1/v2) artifact is refused before
    any write. The retired Generic receipt is never written for v3.
    """
    product_root = product_root.resolve()
    state = {"mutated": False}

    def mutate() -> None:
        state["mutated"] = True

    try:
        with tempfile.TemporaryDirectory(prefix="plasma-openocd-verify-") as temporary:
            return _install_steps(artifact, sidecar, product_root, Path(temporary), mutate,
                                  require_unified=require_unified)
    except OpenOCDPreinstallRefused:
        raise
    except (OSError, subprocess.SubprocessError, OpenOCDRuntimeArtifactError) as exc:
        if state["mutated"]:
            raise
        code = getattr(exc, "code", "OPENOCD_PREINSTALL_ERROR")
        raise OpenOCDPreinstallRefused(str(exc), code=code) from exc


def _install_steps(artifact: Path, sidecar: Path | None, product_root: Path,
                   temporary: Path, mutate, *, require_unified: bool = False) -> dict[str, object]:
    if True:
        verified = verify_artifact(
            artifact,
            sidecar=sidecar,
            extract_to=temporary / "verified",
        )
        manifest = verified["manifest"]
        assert isinstance(manifest, dict)
        if manifest.get("schema_version") == SCHEMA_VERSION_V3:
            return _install_v3(verified, product_root, mutate)
        if require_unified:
            raise OpenOCDRuntimeArtifactError(
                "PPU deployment requires the Unified PLASMA OpenOCD engine (schema v3); "
                f"got schema_version {manifest.get('schema_version')!r}",
                code="OPENOCD_ENGINE_NOT_UNIFIED")
        architecture = _normalize_architecture(str(manifest["architecture"]))
        _require_install_target(architecture)
        runtime_id = str(manifest["runtime_id"])
        # v2: content-addressed directory; legacy v1: the runtime_id itself.
        install_id = str(manifest.get("engine_id") or runtime_id)
        source_root = Path(str(verified["root"])) / "payload"
        engines_root = product_root / "programming-engines" / "openocd"
        target = engines_root / install_id

        if target.exists():
            retained = _read_json(target / "plasma-runtime.json")
            for field in ("runtime_id", "engine_id", "openocd_version", "source_commit",
                          "architecture", "payload_sha256"):
                if retained.get(field) != manifest.get(field):
                    raise OpenOCDRuntimeArtifactError(
                        f"existing OpenOCD runtime identity mismatch for {field}",
                        code="OPENOCD_INSTALLED_IDENTITY_MISMATCH",
                    )
            _verify_installed_payload(source_root, target)
        else:
            mutate()
            engines_root.mkdir(parents=True, exist_ok=True)
            staging = engines_root / f".{install_id}.tmp-{os.getpid()}"
            if staging.exists():
                shutil.rmtree(staging)
            shutil.copytree(source_root, staging, symlinks=False)
            (staging / "plasma-runtime.json").write_text(
                json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(staging, target)

        binary = target / "bin" / "openocd"
        scripts = target / "share" / "openocd" / "scripts"
        installed_version, version_banner = _probe_openocd(binary)
        if installed_version != manifest["openocd_version"]:
            raise OpenOCDRuntimeArtifactError(
                f"installed OpenOCD version mismatch: expected {manifest['openocd_version']}, "
                f"got {installed_version}"
            )
        dependencies = _ldd_dependencies(binary)
        for required_dir in (scripts / "target", scripts / "interface"):
            if not required_dir.is_dir():
                raise OpenOCDRuntimeArtifactError(
                    f"installed OpenOCD scripts are missing: {required_dir}"
                )

        mutate()
        install_root = product_root / "install"
        install_root.mkdir(parents=True, exist_ok=True)
        evidence = {
            "schema_version": 1,
            "result": "PASS",
            "evidence_level": "openocd-runtime-local-install",
            "runtime_id": runtime_id,
            "engine_id": manifest.get("engine_id"),
            "openocd_version": manifest["openocd_version"],
            "source_commit": manifest["source_commit"],
            "payload_sha256": manifest.get("payload_sha256"),
            "build_inputs_sha256": manifest.get("build_inputs_sha256"),
            "relocatable": manifest.get("relocatable") is True,
            "architecture": architecture,
            "binary": str(binary),
            "scripts_root": str(scripts),
            "artifact": artifact.name,
            "artifact_sha256": verified["archive_sha256"],
            "version_banner": version_banner,
            "shared_library_dependencies": dependencies,
            "hardware_runtime_ready": False,
            "starts_openocd_service": False,
            "qualification_boundary": dict(manifest["qualification_boundary"]),
        }
        evidence_path = install_root / "openocd-runtime.json"
        temporary_evidence = evidence_path.with_name(f".{evidence_path.name}.tmp-{os.getpid()}")
        temporary_evidence.write_text(
            json.dumps(evidence, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary_evidence, evidence_path)
        return evidence


# --- Unified PLASMA OpenOCD Engine (schema v3, ADR-0011) -------------------------------
#
# The build has two stages. The compile stage (scripts/build-plasma-openocd.sh)
# produces the binary and the untouched upstream scripts. Its identity is
# ``build_inputs_sha256``, which can be computed before the build and therefore
# doubles as the cache key. The packaging stage adds the plasma_ extension CFG
# and the Site Admission script. ``engine_id`` is derived from the complete
# payload, so a change to Admission or CFG yields a new engine that reuses the
# same verified binary.

SCHEMA_VERSION_V3 = 3
ENGINE_ROLE_V3 = "plasma-openocd-engine"
ENGINE_INPUTS_SCHEMA = "plasma.openocd.unified-engine-inputs.v1"
COMPILE_INPUTS_SCHEMA = "plasma.openocd.compile-inputs.v1"
COMPILE_SCHEMA = "plasma.openocd.compile.v1"
ENGINE_BUILD_RECIPE = "scripts/build-plasma-openocd.sh"
ADMISSION_PAYLOAD = "libexec/plasma_swd_site_admission.py"
SCRIPTS_PAYLOAD = "share/openocd/scripts"
EXTENSION_PREFIX = "plasma_"
IMAGE_RE = re.compile(r"docker\.io/[a-z0-9./_-]+@sha256:[0-9a-f]{64}")
# 0.12 prints "1: ftdi"; 0.12.0+dev prints "ftdi           { jtag swd }".
ADAPTER_LINE = re.compile(
    r"^\s*(?:[0-9]+:\s*([A-Za-z0-9_.-]+)|([A-Za-z0-9_.-]+)\s+\{[a-z ]*\})\s*$", re.MULTILINE)
FLASH_DRIVER_SYMBOL = re.compile(r"&([a-z0-9_]+)_flash\b")
V3_BOUNDARY = {
    "starts_openocd_service": False,
    "qualifies_real_ic": False,
    "hardware_execution_requires": "root-owned site-worker-engine selection, Site admission and HIL",
}


def _engine_relative(value: object, *, field: str) -> str:
    pure = _safe_relative(value, field=field)
    return pure.as_posix()


def _load_inject_module(path: Path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("plasma_inject_native", path)
    if spec is None or spec.loader is None:
        raise OpenOCDRuntimeArtifactError(f"cannot load native integration script: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def engine_build_inputs(inputs_path: Path, *, architecture: str,
                        repo_root: Path | None = None) -> dict[str, object]:
    """Canonical *compile* inputs. Packaging inputs are deliberately left out."""
    repo_root = (repo_root or Path(__file__).resolve().parents[1]).resolve()
    architecture = _normalize_architecture(architecture)
    spec = _read_json(inputs_path)
    if spec.get("schema") != ENGINE_INPUTS_SCHEMA:
        raise OpenOCDRuntimeArtifactError("unsupported unified engine inputs schema")
    upstream = spec.get("upstream")
    native = spec.get("native_driver")
    compile_spec = spec.get("compile")
    if not all(isinstance(item, dict) for item in (upstream, native, compile_spec)):
        raise OpenOCDRuntimeArtifactError("unified engine inputs are incomplete")
    commit = _validate_source_commit(str(upstream.get("commit", "")))
    version = _validate_version(str(upstream.get("version", "")))
    submodules = upstream.get("submodules")
    if not isinstance(submodules, dict) or set(submodules) != {"jimtcl"}:
        raise OpenOCDRuntimeArtifactError("upstream submodules must pin exactly jimtcl")
    submodules = {name: _validate_source_commit(str(sha)) for name, sha in submodules.items()}
    image = (compile_spec.get("images") or {}).get(architecture)
    if not isinstance(image, str) or IMAGE_RE.fullmatch(image) is None:
        raise OpenOCDRuntimeArtifactError(f"build image for {architecture} must be digest-pinned")
    driver, abi = native.get("adapter_driver"), native.get("driver_abi")
    if driver != "plasma_swd" or type(abi) is not int:
        raise OpenOCDRuntimeArtifactError("native driver must be plasma_swd with an integer ABI")
    source_dir = repo_root / _engine_relative(native.get("source_dir"), field="source_dir")
    inject_rel = _engine_relative(native.get("inject_script"), field="inject_script")
    inject = _load_inject_module(repo_root / inject_rel)
    if getattr(inject, "OPENOCD_SHA", None) != commit:
        raise OpenOCDRuntimeArtifactError(
            "native integration script is not source-locked to the upstream commit")
    files = {name: _sha256(source_dir / name) for name in sorted(inject.COPIES)}
    inject_sha = _sha256(repo_root / inject_rel)
    source_identity = _canonical_sha256({"files": files, "inject_script_sha256": inject_sha})
    for field in ("apt_packages", "configure_flags"):
        value = compile_spec.get(field)
        if not isinstance(value, list) or not all(isinstance(x, str) and x for x in value):
            raise OpenOCDRuntimeArtifactError(f"compile.{field} must be a list of strings")
    build_inputs = {
        "schema": COMPILE_INPUTS_SCHEMA,
        "architecture": architecture,
        "upstream": {"repository": str(upstream.get("repository")), "commit": commit,
                     "version": version, "submodules": submodules},
        "native_driver": {"adapter_driver": driver, "driver_abi": abi,
                          "source_dir": source_dir.relative_to(repo_root).as_posix(),
                          "files": files, "inject_script": inject_rel,
                          "inject_script_sha256": inject_sha,
                          "source_identity": source_identity},
        "image": image,
        "apt_packages": list(compile_spec["apt_packages"]),
        "prefix": str(compile_spec.get("prefix")),
        "configure_flags": list(compile_spec["configure_flags"]),
        "cflags": str(compile_spec.get("cflags")),
        "recipe_sha256": _sha256(repo_root / ENGINE_BUILD_RECIPE),
    }
    return {"build_inputs": build_inputs, "build_inputs_sha256": _canonical_sha256(build_inputs)}


def _packaging_spec(inputs_path: Path, repo_root: Path,
                    admission: Path | None, extra_overrides: Mapping[str, Path]
                    ) -> tuple[dict[str, Path], Path]:
    spec = _read_json(inputs_path)
    packaging = spec.get("packaging")
    if not isinstance(packaging, dict) or not isinstance(packaging.get("extra_scripts"), dict):
        raise OpenOCDRuntimeArtifactError("unified engine packaging inputs are incomplete")
    extras: dict[str, Path] = {}
    for rel, source in sorted(packaging["extra_scripts"].items()):
        extras[_engine_relative(rel, field="extra_scripts")] = (
            repo_root / _engine_relative(source, field="extra_scripts"))
    for rel, source in extra_overrides.items():
        rel = _engine_relative(rel, field="extra_scripts")
        if rel not in extras:
            raise OpenOCDRuntimeArtifactError(f"override names an undeclared extension: {rel}")
        extras[rel] = source
    for rel in extras:
        if not PurePosixPath(rel).name.startswith(EXTENSION_PREFIX):
            raise OpenOCDRuntimeArtifactError(f"extension without {EXTENSION_PREFIX} prefix: {rel}")
    admission_path = admission or repo_root / _engine_relative(
        packaging.get("admission"), field="admission")
    return extras, admission_path


def _upstream_scripts_digest(scripts: Path, *, exclude: set[str]) -> tuple[int, str]:
    """Same algorithm as the compile-stage integrity check (paths + bytes)."""
    names = sorted(path.relative_to(scripts).as_posix() for path in _iter_regular_files(scripts)
                   if path.relative_to(scripts).as_posix() not in exclude)
    digest = hashlib.sha256()
    for rel in names:
        digest.update(rel.encode() + b"\0" + (scripts / rel).read_bytes())
    return len(names), digest.hexdigest()


def _parse_adapters(text: str) -> list[str]:
    return sorted({a or b for a, b in ADAPTER_LINE.findall(text)})


def _parse_target_types(text: str) -> list[str]:
    """``target types`` prints one name per line (0.12.0+dev) or one line (0.12)."""
    _, marker, rest = text.partition("PLASMA_TARGET_TYPES=")
    if not marker:
        raise OpenOCDRuntimeArtifactError("target types probe produced no list")
    names = rest.split("shutdown command invoked", 1)[0].split()
    if not names:
        raise OpenOCDRuntimeArtifactError("target types probe produced an empty list")
    return sorted(set(names))


def flash_driver_registry(drivers_c: str) -> list[str]:
    """OpenOCD's NOR flash registry is one unconditional array in drivers.c."""
    body = drivers_c.split("flash_drivers[]", 1)
    if len(body) != 2:
        raise OpenOCDRuntimeArtifactError("flash driver registry not found")
    return sorted(set(FLASH_DRIVER_SYMBOL.findall(body[1].split("};", 1)[0])))


def seal_compile(directory: Path, *, architecture: str) -> dict[str, object]:
    """Record the compile-stage identity and its host-side evidence as compile.json."""
    directory = directory.resolve()
    architecture = _normalize_architecture(architecture)
    stated = _read_json(directory / "build-inputs.json")
    build_inputs = stated.get("build_inputs")
    if (not isinstance(build_inputs, dict)
            or stated.get("build_inputs_sha256") != _canonical_sha256(build_inputs)
            or build_inputs.get("architecture") != architecture):
        raise OpenOCDRuntimeArtifactError("compile build inputs are not hash-bound")
    binary = directory / "prefix" / "bin" / "openocd"
    if _elf_architecture(binary) != architecture:
        raise OpenOCDRuntimeArtifactError("compiled binary architecture mismatch")
    banner = next((line.strip() for line in
                   (directory / "version.txt").read_text(encoding="utf-8").splitlines()
                   if "Open On-Chip Debugger" in line), "")
    match = VERSION_PATTERN.search(banner)
    upstream_version = build_inputs["upstream"]["version"]
    if match is None or match.group(1) != upstream_version:
        raise OpenOCDRuntimeArtifactError(
            f"compiled OpenOCD banner does not report {upstream_version}: {banner!r}")
    adapters = _parse_adapters((directory / "adapter-list.txt").read_text(encoding="utf-8"))
    driver = build_inputs["native_driver"]["adapter_driver"]
    if driver not in adapters:
        raise OpenOCDRuntimeArtifactError(f"compiled binary does not register {driver}")
    integrity = _read_json(directory / "upstream-integrity.json")
    dependencies = [line.strip() for line in
                    (directory / "ldd.txt").read_text(encoding="utf-8").splitlines() if line.strip()]
    if not dependencies or any("not found" in line for line in dependencies):
        raise OpenOCDRuntimeArtifactError("compiled binary shared-library evidence is invalid")
    compiled = {
        "schema": COMPILE_SCHEMA,
        "architecture": architecture,
        "build_inputs": build_inputs,
        "build_inputs_sha256": stated["build_inputs_sha256"],
        "binary_sha256": _sha256(binary),
        "version_banner": banner,
        "adapter_drivers": adapters,
        "target_types": _parse_target_types(
            (directory / "target-types.txt").read_text(encoding="utf-8")),
        "flash_drivers": flash_driver_registry(
            (directory / "flash-drivers.c").read_text(encoding="utf-8")),
        "upstream_scripts": integrity["upstream_scripts"],
        "upstream_scripts_sha256": integrity["upstream_scripts_sha256"],
        "integration_patch_sha256": _sha256(directory / "integration.patch"),
        "toolchain_sha256": _sha256(directory / "toolchain.txt"),
        "shared_library_dependencies": dependencies,
        "host_denials": {
            "unowned_init": "PS_OWNER_SITE_NOT_SELECTED",
            "site1_init": re.search(
                r"PS_OWNER_[A-Z_]+",
                (directory / "plasma-swd-site1-init.txt").read_text(encoding="utf-8")).group(0),
        },
    }
    (directory / "compile.json").write_text(
        json.dumps(compiled, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return compiled


def _normalize_payload_modes(payload: Path) -> None:
    for path in [payload, *payload.rglob("*")]:
        if path.is_symlink():
            raise OpenOCDRuntimeArtifactError(f"engine payload contains a symlink: {path}")
        executable = path.is_dir() or path == payload / "bin" / "openocd"
        path.chmod(0o755 if executable else 0o644)


def package_engine(*, compile_dir: Path, inputs_path: Path, output_dir: Path,
                   repo_root: Path | None = None, admission: Path | None = None,
                   extra_overrides: Mapping[str, Path] | None = None) -> dict[str, object]:
    """Repackage a sealed compile into an immutable, content-addressed v3 engine."""
    repo_root = (repo_root or Path(__file__).resolve().parents[1]).resolve()
    compile_dir, output_dir = compile_dir.resolve(), output_dir.resolve()
    compiled = _read_json(compile_dir / "compile.json")
    if compiled.get("schema") != COMPILE_SCHEMA:
        raise OpenOCDRuntimeArtifactError("not a sealed unified engine compile")
    architecture = _normalize_architecture(str(compiled.get("architecture")))
    expected = engine_build_inputs(inputs_path, architecture=architecture, repo_root=repo_root)
    if (compiled.get("build_inputs") != expected["build_inputs"]
            or compiled.get("build_inputs_sha256") != expected["build_inputs_sha256"]):
        raise OpenOCDRuntimeArtifactError(
            "compiled binary was built from different compile inputs (stale cache)",
            code="OPENOCD_COMPILE_INPUTS_MISMATCH")
    prefix = compile_dir / "prefix"
    binary = prefix / "bin" / "openocd"
    if _sha256(binary) != compiled.get("binary_sha256") or _elf_architecture(binary) != architecture:
        raise OpenOCDRuntimeArtifactError("compiled binary differs from its sealed identity")
    extras, admission_path = _packaging_spec(inputs_path, repo_root, admission,
                                             dict(extra_overrides or {}))
    build_inputs = expected["build_inputs"]
    upstream = build_inputs["upstream"]
    native = build_inputs["native_driver"]
    runtime_id = f"{upstream['version']}-{upstream['commit'][:12]}"
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="plasma-openocd-engine-") as temporary:
        root = Path(temporary) / ROOT_NAME
        payload = root / "payload"
        root.mkdir()
        shutil.copytree(prefix, payload, symlinks=False)
        scripts = payload / SCRIPTS_PAYLOAD
        count, upstream_digest = _upstream_scripts_digest(scripts, exclude=set())
        if (count, upstream_digest) != (compiled.get("upstream_scripts"),
                                        compiled.get("upstream_scripts_sha256")):
            raise OpenOCDRuntimeArtifactError("compiled upstream scripts changed after sealing")
        extensions: dict[str, str] = {}
        for rel, source in extras.items():
            destination = scripts / rel
            if destination.exists():
                raise OpenOCDRuntimeArtifactError(f"extension shadows upstream script: {rel}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            extensions[rel] = _sha256(destination)
        (payload / ADMISSION_PAYLOAD).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(admission_path, payload / ADMISSION_PAYLOAD)
        _normalize_payload_modes(payload)
        payload_sha256 = _payload_sha256(payload)
        engine_id = engine_id_for(runtime_id, payload_sha256)
        manifest = {
            "schema_version": SCHEMA_VERSION_V3,
            "role": ENGINE_ROLE_V3,
            "platform": "linux",
            "target_arch": architecture,
            "upstream_repository": upstream["repository"],
            "upstream_version": upstream["version"],
            "upstream_commit": upstream["commit"],
            "upstream_submodules": upstream["submodules"],
            "runtime_id": runtime_id,
            "engine_id": engine_id,
            "plasma_driver_source_identity": native["source_identity"],
            "integration_patch_sha256": compiled["integration_patch_sha256"],
            "build_inputs": build_inputs,
            "build_inputs_sha256": expected["build_inputs_sha256"],
            "toolchain_sha256": compiled["toolchain_sha256"],
            "binary": "payload/bin/openocd",
            "binary_sha256": compiled["binary_sha256"],
            "scripts_root": f"payload/{SCRIPTS_PAYLOAD}",
            "scripts_sha256": _payload_sha256(scripts),
            "upstream_scripts": count,
            "upstream_scripts_sha256": upstream_digest,
            "plasma_extensions": extensions,
            "admission": f"payload/{ADMISSION_PAYLOAD}",
            "admission_sha256": _sha256(payload / ADMISSION_PAYLOAD),
            "payload_sha256": payload_sha256,
            "adapter_driver": native["adapter_driver"],
            "driver_abi": native["driver_abi"],
            "adapter_drivers": compiled["adapter_drivers"],
            "target_types": compiled["target_types"],
            "flash_drivers": compiled["flash_drivers"],
            "relocatable": True,
            "build_probe": {"version_banner": compiled["version_banner"],
                            "shared_library_dependencies": compiled["shared_library_dependencies"],
                            "host_denials": compiled["host_denials"]},
            "qualification_boundary": dict(V3_BOUNDARY),
        }
        (root / "runtime.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        _write_internal_hashes(root)
        artifact = output_dir / f"plasma-openocd-{engine_id}-linux-{architecture}.tar.gz"
        for path in (artifact, Path(str(artifact) + ".sha256"),
                     Path(str(artifact) + ".manifest.json")):
            if path.exists():
                raise OpenOCDRuntimeArtifactError(f"refusing to overwrite existing artifact: {path}")
        _write_reproducible_archive(root, artifact)
    _write_sidecar(artifact)
    # The archive digest cannot live inside the archive: detached manifest.
    detached = {**manifest, "artifact": artifact.name, "artifact_sha256": _sha256(artifact)}
    Path(str(artifact) + ".manifest.json").write_text(
        json.dumps(detached, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"result": "PASS", "artifact": str(artifact), **_identity_v3(detached)}


def _identity_v3(manifest: Mapping[str, object]) -> dict[str, object]:
    keys = ("engine_id", "target_arch", "upstream_version", "upstream_commit",
            "plasma_driver_source_identity", "build_inputs_sha256", "binary_sha256",
            "scripts_sha256", "admission_sha256", "payload_sha256", "artifact_sha256",
            "adapter_driver", "driver_abi")
    return {key: manifest.get(key) for key in keys if key in manifest}


def _verify_v3(manifest: Mapping[str, object], root: Path) -> tuple[str, str]:
    if manifest.get("role") != ENGINE_ROLE_V3 or manifest.get("platform") != "linux":
        raise OpenOCDRuntimeArtifactError("unified engine manifest role/platform mismatch")
    if "install_root" in manifest or manifest.get("relocatable") is not True:
        raise OpenOCDRuntimeArtifactError("unified engine must be relocatable")
    architecture = _normalize_architecture(str(manifest.get("target_arch", "")))
    version = _validate_version(str(manifest.get("upstream_version", "")))
    commit = _validate_source_commit(str(manifest.get("upstream_commit", "")))
    runtime_id = f"{version}-{commit[:12]}"
    payload_sha256 = str(manifest.get("payload_sha256"))
    if (manifest.get("runtime_id") != runtime_id
            or manifest.get("engine_id") != engine_id_for(runtime_id, payload_sha256)):
        raise OpenOCDRuntimeArtifactError("engine_id does not match upstream identity and payload")
    inputs = manifest.get("build_inputs")
    if (not isinstance(inputs, dict) or manifest.get("build_inputs_sha256") != _canonical_sha256(inputs)
            or inputs.get("architecture") != architecture
            or inputs.get("upstream", {}).get("commit") != commit
            or inputs.get("native_driver", {}).get("source_identity")
            != manifest.get("plasma_driver_source_identity")):
        raise OpenOCDRuntimeArtifactError("unified engine build inputs are not hash-bound")
    payload = root / "payload"
    if _payload_sha256(payload) != payload_sha256:
        raise OpenOCDRuntimeArtifactError("OpenOCD payload identity mismatch")
    binary = root / _engine_relative(manifest.get("binary"), field="binary")
    scripts = root / _engine_relative(manifest.get("scripts_root"), field="scripts_root")
    admission = root / _engine_relative(manifest.get("admission"), field="admission")
    if (_sha256(binary) != manifest.get("binary_sha256")
            or _payload_sha256(scripts) != manifest.get("scripts_sha256")
            or _sha256(admission) != manifest.get("admission_sha256")):
        raise OpenOCDRuntimeArtifactError("unified engine component digest mismatch")
    extensions = manifest.get("plasma_extensions")
    if not isinstance(extensions, dict):
        raise OpenOCDRuntimeArtifactError("plasma_extensions must be an object")
    for rel, digest in extensions.items():
        rel = _engine_relative(rel, field="plasma_extensions")
        if not PurePosixPath(rel).name.startswith(EXTENSION_PREFIX) or _sha256(scripts / rel) != digest:
            raise OpenOCDRuntimeArtifactError(f"PLASMA extension invalid: {rel}")
    if _upstream_scripts_digest(scripts, exclude=set(extensions)) != (
            manifest.get("upstream_scripts"), manifest.get("upstream_scripts_sha256")):
        raise OpenOCDRuntimeArtifactError("official OpenOCD scripts were modified, added or removed")
    drivers = manifest.get("adapter_drivers")
    if (not isinstance(drivers, list) or manifest.get("adapter_driver") not in drivers
            or manifest.get("adapter_driver") != inputs["native_driver"]["adapter_driver"]
            or manifest.get("driver_abi") != inputs["native_driver"]["driver_abi"]):
        raise OpenOCDRuntimeArtifactError("unified engine driver/ABI evidence is invalid")
    if manifest.get("qualification_boundary") != V3_BOUNDARY:
        raise OpenOCDRuntimeArtifactError("unified engine qualification boundary is invalid")
    return architecture, str(binary)


def _run_openocd(binary: Path, scripts: Path, *commands: str) -> tuple[int, str]:
    argv = [str(binary)] + ([] if scripts == Path(".") else ["-s", str(scripts)])
    for command in commands:
        argv += ["-c", command]
    completed = subprocess.run(argv, check=False, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, timeout=60)
    return completed.returncode, completed.stdout


def qualify_engine(artifact: Path, *, sidecar: Path | None, inputs_path: Path,
                   product_root: Path, generic_binary: Path | None = None,
                   generic_scripts: Path | None = None,
                   generic_flash_drivers_c: Path | None = None) -> dict[str, object]:
    """Host-only acceptance of one installed v3 engine (dummy/noinit; never a Site).

    It installs the engine (relocated below ``product_root``) and checks that a
    reinstall reuses it. It then compares the adapter, target and flash
    registries against the Generic engine, minus the reviewed upstream removals,
    checks that plasma_swd refuses to initialize, and validates the STM32F103 C8
    geometry and the XL extension's two banks.
    """
    spec = _read_json(inputs_path).get("qualification")
    if not isinstance(spec, dict):
        raise OpenOCDRuntimeArtifactError("unified engine qualification inputs are missing")
    removals = spec.get("reviewed_upstream_removals") or {}
    checks: dict[str, object] = {}
    first = install_artifact(artifact, sidecar=sidecar, product_root=product_root)
    again = install_artifact(artifact, sidecar=sidecar, product_root=product_root)
    if first.get("reused") is not False or again.get("reused") is not True:
        raise OpenOCDRuntimeArtifactError("engine install/reuse contract failed")
    root = Path(str(first["engine_root"]))
    binary, scripts = root / "bin" / "openocd", root / SCRIPTS_PAYLOAD
    checks["install_reuse"] = "PASS"
    other = install_artifact(artifact, sidecar=sidecar, product_root=product_root / "relocated")
    for engine_root in (root, Path(str(other["engine_root"]))):
        # Relocatable: without -s, the binary finds the scripts of its own install.
        rc, out = _run_openocd(engine_root / "bin" / "openocd", Path("."),
                               "puts [find target/plasma_stm32f103xl.cfg]", "shutdown")
        found = [Path(line.strip()).resolve() for line in out.splitlines()
                 if line.strip().endswith("plasma_stm32f103xl.cfg")]
        if rc != 0 or found != [(engine_root / SCRIPTS_PAYLOAD / "target"
                                 / "plasma_stm32f103xl.cfg").resolve()]:
            raise OpenOCDRuntimeArtifactError(f"engine is not relocatable: {out[-300:]}")
    checks["relocatable_install"] = "PASS"

    def need(name: str, ok: bool, detail: object = None) -> None:
        checks[name] = "PASS" if ok else {"result": "FAIL", "detail": detail}

    rc, out = _run_openocd(binary, scripts, "adapter list", "shutdown")
    adapters = set(_parse_adapters(out))
    required = set(spec.get("required_adapter_drivers") or [])
    need("required_adapter_drivers", rc == 0 and required <= adapters, sorted(required - adapters))
    rc, out = _run_openocd(binary, scripts, 'echo "PLASMA_TARGET_TYPES=[target types]"', "shutdown")
    targets = set(_parse_target_types(out))
    manifest = _read_json(root / "plasma-runtime.json")
    flash = set(manifest.get("flash_drivers") or [])
    registry: dict[str, object] = {"adapter_drivers": sorted(adapters),
                                   "target_types": sorted(targets), "flash_drivers": sorted(flash)}
    if generic_binary is not None and generic_scripts is not None:
        rc, out = _run_openocd(generic_binary, generic_scripts, "adapter list", "shutdown")
        g_adapters = set(_parse_adapters(out))
        rc2, out2 = _run_openocd(generic_binary, generic_scripts,
                                 'echo "PLASMA_TARGET_TYPES=[target types]"', "shutdown")
        g_targets = set(_parse_target_types(out2))
        lost_adapters = g_adapters - adapters - set(removals.get("adapter_drivers") or {})
        lost_targets = g_targets - targets - set(removals.get("target_types") or {})
        need("generic_adapter_registry_superset", rc == 0 and not lost_adapters, sorted(lost_adapters))
        need("generic_target_types_superset", rc2 == 0 and not lost_targets, sorted(lost_targets))
        registry["generic_adapter_drivers"] = sorted(g_adapters)
        registry["added_adapter_drivers"] = sorted(adapters - g_adapters)
        registry["added_target_types"] = sorted(targets - g_targets)
    if generic_flash_drivers_c is not None:
        g_flash = set(flash_driver_registry(generic_flash_drivers_c.read_text(encoding="utf-8")))
        renamed = {name for name in removals.get("flash_drivers") or {}}
        lost_flash = {name for name in g_flash - flash if name not in renamed}
        need("generic_flash_registry_superset", not lost_flash, sorted(lost_flash))
        registry["added_flash_drivers"] = sorted(flash - g_flash)
    rc, out = _run_openocd(binary, scripts, "adapter driver dummy", "shutdown")
    need("dummy_adapter", rc == 0, out[-300:])
    rc, out = _run_openocd(binary, scripts, "adapter driver plasma_swd", "transport select swd",
                           "init", "shutdown")
    need("plasma_swd_unowned_init_denied", rc != 0 and "PS_OWNER_SITE_NOT_SELECTED" in out, out[-300:])
    rc, out = _run_openocd(binary, scripts, "adapter driver plasma_swd", "plasma_swd site 1",
                           "transport select swd", "init", "shutdown")
    need("plasma_swd_site1_init_denied",
         rc != 0 and re.search(r"PS_OWNER_(SITE_LOCK_UNAVAILABLE|PL_IMAGE_NOT_LOADED|ROOT_REQUIRED|"
                               r"DEVMEM_OPEN_FAILED)", out) is not None, out[-300:])
    rc, out = _run_openocd(
        binary, scripts, "noinit", "adapter driver dummy", "transport select jtag",
        "set FLASH_SIZE 0x10000", "source [find target/stm32f1x.cfg]",
        "set __b [lindex [flash list] 0]", "array set __p $__b",
        'echo "PLASMA_C8=$__p(driver):$__p(base):$__p(size)"', "shutdown")
    c8 = re.search(r"PLASMA_C8=(\w+):(\w+):(\w+)", out)
    need("stm32f103c8_geometry", rc == 0 and c8 is not None and c8.group(1) == "stm32f1x"
         and (int(c8.group(2), 0), int(c8.group(3), 0)) == (0x08000000, 0x10000), out[-300:])
    rc, out = _run_openocd(
        binary, scripts, "noinit", "adapter driver dummy", "transport select jtag",
        "source [find target/stm32f1x.cfg]", "source [find target/plasma_stm32f103xl.cfg]",
        "flash banks", "shutdown")
    lock = _read_json(inputs_path.resolve().parents[1] / _engine_relative(
        spec.get("xl_target_source_lock"), field="xl_target_source_lock"))

    def git_blob(path: Path) -> str:
        data = path.read_bytes()
        return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()

    need("stm32f103xl_source_lock",
         git_blob(scripts / "target/stm32f1x.cfg") == lock["base_target_config"]["git_blob_sha1"]
         and _sha256(scripts / "target/plasma_stm32f103xl.cfg") == lock["extension"]["sha256"]
         and manifest.get("upstream_commit") == lock["source_commit"],
         lock.get("source_lock_id"))
    need("stm32f103xl_extension_two_banks",
         rc == 0 and re.search(r"#0 .*0x08000000", out) is not None
         and re.search(r"#1 .*0x08080000", out) is not None, out[-400:])
    if _normalize_architecture(platform.machine()) == "armv7l":
        allowed = tuple(spec.get("armv7l_shared_library_allowlist") or ())
        deps = _ldd_dependencies(binary)
        unexpected = [d for d in deps
                      if not any(re.search(rf"(^|/|\s){re.escape(a)}(\.so|\b)", d) for a in allowed)]
        need("armv7l_shared_library_allowlist", not unexpected, unexpected)
    failed = {k: v for k, v in checks.items() if v != "PASS"}
    return {"result": "FAIL" if failed else "PASS", "engine_id": manifest.get("engine_id"),
            "target_arch": manifest.get("target_arch"), "checks": checks, "registry": registry,
            "qualification_scope": "Host-only software acceptance; no Site, FPGA, DUT or IC "
                                   "qualification; existing L2/L3 evidence is not transferred"}


def _install_v3(verified: Mapping[str, object], product_root: Path, mutate) -> dict[str, object]:
    """Immutable, relocatable install of one unified engine (engine_id directory).

    Deliberately writes no ``install/openocd-runtime.json``: that receipt is the
    Generic deployment contract, and Engine selection is the root-owned
    ``site-worker-engine.json`` (U2). This only installs; it never selects.
    """
    manifest = verified["manifest"]
    assert isinstance(manifest, dict)
    _require_install_target(_normalize_architecture(str(manifest["target_arch"])))
    engine_id = str(manifest["engine_id"])
    source_root = Path(str(verified["root"])) / "payload"
    engines_root = product_root / "programming-engines" / "openocd"
    target = engines_root / engine_id
    reused = target.exists()
    if reused:
        retained = _read_json(target / "plasma-runtime.json")
        for field in ("engine_id", "payload_sha256", "binary_sha256", "admission_sha256",
                      "scripts_sha256", "build_inputs_sha256"):
            if retained.get(field) != manifest.get(field):
                raise OpenOCDRuntimeArtifactError(
                    f"existing OpenOCD engine identity mismatch for {field}",
                    code="OPENOCD_INSTALLED_IDENTITY_MISMATCH")
        _verify_installed_payload(source_root, target)
    else:
        mutate()
        engines_root.mkdir(parents=True, exist_ok=True)
        staging = engines_root / f".{engine_id}.tmp-{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging)
        shutil.copytree(source_root, staging, symlinks=False)
        (staging / "plasma-runtime.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(staging, target)
    installed_version, banner = _probe_openocd(target / "bin" / "openocd")
    if installed_version != manifest["upstream_version"]:
        raise OpenOCDRuntimeArtifactError(
            f"installed OpenOCD version mismatch: expected {manifest['upstream_version']}, "
            f"got {installed_version}")
    return {"result": "PASS", "engine_root": str(target), "reused": reused,
            "version_banner": banner, "shared_library_dependencies": _ldd_dependencies(
                target / "bin" / "openocd"),
            **_identity_v3({**manifest, "artifact_sha256": verified["archive_sha256"]})}


def check_pin(artifact: Path, *, sidecar: Path | None, pins_path: Path) -> dict[str, object]:
    """The built (or cached) artifact must be exactly the pinned immutable one."""
    pins = _read_json(pins_path)
    with tempfile.TemporaryDirectory(prefix="plasma-openocd-pin-") as temporary:
        verified = verify_artifact(artifact, sidecar=sidecar, extract_to=Path(temporary) / "v")
    manifest = verified["manifest"]
    assert isinstance(manifest, dict)
    actual = {
        "engine_id": manifest.get("engine_id"),
        "payload_sha256": manifest.get("payload_sha256"),
        "build_inputs_sha256": manifest.get("build_inputs_sha256"),
        "artifact_sha256": verified["archive_sha256"],
    }
    if manifest.get("schema_version") == SCHEMA_VERSION_V3:
        actual["binary_sha256"] = manifest.get("binary_sha256")
        architecture = str(manifest["target_arch"])
    else:
        architecture = str(manifest["architecture"])
    pinned = (pins.get("artifacts") or {}).get(architecture)
    if not isinstance(pinned, dict):
        raise OpenOCDRuntimeArtifactError(
            f"OpenOCD artifact for {architecture} is not pinned; built identity: "
            + json.dumps(actual, sort_keys=True), code="OPENOCD_ARTIFACT_UNPINNED")
    drift = {key: {"pinned": pinned.get(key), "actual": value}
             for key, value in actual.items() if pinned.get(key) != value}
    if drift:
        raise OpenOCDRuntimeArtifactError(
            "OpenOCD artifact differs from the pinned identity (engine build inputs "
            "changed or the build is not reproducible): " + json.dumps(drift, sort_keys=True),
            code="OPENOCD_ARTIFACT_PIN_MISMATCH")
    return {"result": "PASS", "architecture": architecture, **actual}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build, verify, or install a Plasma-owned OpenOCD runtime"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser("build")
    build.add_argument("--prefix", required=True, type=Path)
    build.add_argument("--output-dir", required=True, type=Path)
    build.add_argument("--version", required=True)
    build.add_argument("--source-commit", required=True)
    build.add_argument("--architecture", required=True)
    build.add_argument("--build-inputs", required=True, type=Path,
                       help="JSON provenance of the build (image, toolchain, recipe)")

    verify = sub.add_parser("verify")
    verify.add_argument("artifact", type=Path)
    verify.add_argument("--sidecar", type=Path)

    pin = sub.add_parser("check-pin")
    pin.add_argument("artifact", type=Path)
    pin.add_argument("--sidecar", type=Path)
    pin.add_argument("--pins", type=Path, required=True)

    inputs = sub.add_parser("engine-inputs", help="unified engine compile inputs + cache key")
    inputs.add_argument("--inputs", type=Path, required=True)
    inputs.add_argument("--architecture", required=True)
    inputs.add_argument("--output", type=Path)

    seal = sub.add_parser("seal-compile")
    seal.add_argument("--directory", type=Path, required=True)
    seal.add_argument("--architecture", required=True)

    package = sub.add_parser("package-engine")
    package.add_argument("--compile", type=Path, required=True, dest="compile_dir")
    package.add_argument("--inputs", type=Path, required=True)
    package.add_argument("--output-dir", type=Path, required=True)
    package.add_argument("--admission", type=Path,
                         help="override Admission source (repack acceptance only)")
    package.add_argument("--extra-script", action="append", default=[], metavar="REL=PATH",
                         help="override a declared extension source (repack acceptance only)")

    qualify = sub.add_parser("qualify")
    qualify.add_argument("artifact", type=Path)
    qualify.add_argument("--sidecar", type=Path)
    qualify.add_argument("--inputs", type=Path, required=True)
    qualify.add_argument("--product-root", type=Path, required=True)
    qualify.add_argument("--generic-openocd", type=Path)
    qualify.add_argument("--generic-scripts", type=Path)
    qualify.add_argument("--generic-flash-drivers-c", type=Path)
    qualify.add_argument("--output", type=Path)

    install = sub.add_parser("install")
    install.add_argument("artifact", type=Path)
    install.add_argument("--sidecar", type=Path)
    install.add_argument("--product-root", type=Path, default=Path("/opt/plasma"))
    install.add_argument("--require-unified", action="store_true",
                         help="refuse (exit 3, no write) anything but a v3 Unified engine")

    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            result = build_artifact(
                prefix=args.prefix,
                output_dir=args.output_dir,
                version=args.version,
                source_commit=args.source_commit,
                architecture=args.architecture,
                build_inputs=_read_json(args.build_inputs),
            )
        elif args.command == "verify":
            with tempfile.TemporaryDirectory(prefix="plasma-openocd-verify-") as temporary:
                result = verify_artifact(
                    args.artifact,
                    sidecar=args.sidecar,
                    extract_to=Path(temporary) / "verified",
                )
                manifest = result["manifest"]
                assert isinstance(manifest, dict)
                if manifest.get("schema_version") == SCHEMA_VERSION_V3:
                    print(json.dumps({"result": "PASS", **_identity_v3(
                        {**manifest, "artifact_sha256": result["archive_sha256"]})},
                        indent=2, sort_keys=True))
                    return 0
                result = {
                    "result": "PASS",
                    "archive_sha256": result["archive_sha256"],
                    "runtime_id": manifest["runtime_id"],
                    "engine_id": manifest.get("engine_id"),
                    "openocd_version": manifest["openocd_version"],
                    "architecture": manifest["architecture"],
                    "source_commit": manifest["source_commit"],
                    "payload_sha256": manifest.get("payload_sha256"),
                    "build_inputs_sha256": manifest.get("build_inputs_sha256"),
                    "hardware_runtime_ready": False,
                }
        elif args.command == "check-pin":
            result = check_pin(args.artifact, sidecar=args.sidecar, pins_path=args.pins)
        elif args.command == "engine-inputs":
            result = engine_build_inputs(args.inputs, architecture=args.architecture)
            if args.output is not None:
                args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n",
                                       encoding="utf-8")
        elif args.command == "seal-compile":
            compiled = seal_compile(args.directory, architecture=args.architecture)
            result = {"result": "PASS", **{k: compiled[k] for k in (
                "architecture", "build_inputs_sha256", "binary_sha256", "version_banner")}}
        elif args.command == "package-engine":
            overrides = {}
            for item in args.extra_script:
                rel, sep, path = item.partition("=")
                if not sep:
                    raise OpenOCDRuntimeArtifactError("--extra-script expects REL=PATH")
                overrides[rel] = Path(path)
            result = package_engine(compile_dir=args.compile_dir, inputs_path=args.inputs,
                                    output_dir=args.output_dir, admission=args.admission,
                                    extra_overrides=overrides)
        elif args.command == "qualify":
            result = qualify_engine(
                args.artifact, sidecar=args.sidecar, inputs_path=args.inputs,
                product_root=args.product_root, generic_binary=args.generic_openocd,
                generic_scripts=args.generic_scripts,
                generic_flash_drivers_c=args.generic_flash_drivers_c)
            if args.output is not None:
                args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n",
                                       encoding="utf-8")
            if result["result"] != "PASS":
                print(json.dumps(result, indent=2, sort_keys=True))
                return 1
        else:
            result = install_artifact(
                args.artifact,
                sidecar=args.sidecar,
                product_root=args.product_root,
                require_unified=args.require_unified,
            )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except OpenOCDPreinstallRefused as exc:
        # Exit 3 is reserved for a refusal proven to precede any target write.
        print(f"openocd-runtime: {exc}", file=sys.stderr)
        print(PREINSTALL_REFUSAL_PREFIX + json.dumps(
            {"component": "openocd-runtime", "code": exc.code, "mutation": False,
             "message": str(exc)[:300]}, sort_keys=True), file=sys.stderr)
        return EXIT_PREINSTALL_REFUSED
    except (OSError, subprocess.SubprocessError, OpenOCDRuntimeArtifactError) as exc:
        print(f"openocd-runtime: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
