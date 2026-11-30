"""Identity of one installed Unified PLASMA OpenOCD Engine (ADR-0011, Manifest v3).

Host-only software validators execute the formal, pinned Unified engine. They
take their OpenOCD identity from the engine's own installed ``plasma-runtime.json``
and from ``release/plasma-openocd-engine-artifacts.json``, never from a
hard-coded version, commit or install path.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
PINS = ROOT / "release/plasma-openocd-engine-artifacts.json"
MANIFEST = "plasma-runtime.json"
ROLE = "plasma-openocd-engine"
_ELF_MACHINE = {40: "armv7l", 62: "x86_64"}


class UnifiedEngineError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
            return digest.hexdigest()
    except OSError as exc:
        raise UnifiedEngineError(f"unreadable file: {path}") from exc


def git_blob_sha1(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def elf_architecture(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            header = stream.read(20)
    except OSError as exc:
        raise UnifiedEngineError(f"OpenOCD binary is not readable: {path}") from exc
    if len(header) != 20 or header[:4] != b"\x7fELF" or header[5] not in (1, 2):
        raise UnifiedEngineError("OpenOCD binary is not an ELF executable")
    machine = struct.unpack("<H" if header[5] == 1 else ">H", header[18:20])[0]
    if machine not in _ELF_MACHINE:
        raise UnifiedEngineError("unexpected OpenOCD binary architecture")
    return _ELF_MACHINE[machine]


def load_installed_engine(engine_root: Path, *, pins: Path = PINS) -> dict[str, Any]:
    """Bind an installed engine directory to the pinned Unified engine identity."""
    engine_root = Path(engine_root)
    if not engine_root.is_absolute() or not engine_root.is_dir():
        raise UnifiedEngineError("engine root must be an existing absolute directory")
    try:
        manifest = json.loads((engine_root / MANIFEST).read_text(encoding="utf-8"))
        pinned_all = json.loads(pins.read_text(encoding="utf-8"))["artifacts"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise UnifiedEngineError(f"unified engine manifest or pins unreadable: {exc}") from exc
    if (not isinstance(manifest, dict) or manifest.get("schema_version") != 3
            or manifest.get("role") != ROLE):
        raise UnifiedEngineError("not a Unified PLASMA OpenOCD Engine (Manifest v3)")
    engine_id = manifest.get("engine_id")
    if engine_id != engine_root.name:
        raise UnifiedEngineError("engine_id does not name its install directory")
    version = str(manifest.get("upstream_version", ""))
    commit = str(manifest.get("upstream_commit", ""))
    if (not re.fullmatch(r"\d+\.\d+\.\d+(\+dev)?", version)
            or not re.fullmatch(r"[0-9a-f]{40}", commit)):
        raise UnifiedEngineError("unified engine upstream identity is malformed")
    binary = engine_root / str(manifest.get("binary", "")).removeprefix("payload/")
    scripts = engine_root / str(manifest.get("scripts_root", "")).removeprefix("payload/")
    if not binary.is_file() or not scripts.is_dir():
        raise UnifiedEngineError("unified engine binary or scripts root is missing")
    architecture = elf_architecture(binary)
    binary_sha256 = sha256_file(binary)
    if manifest.get("target_arch") != architecture or binary_sha256 != manifest.get("binary_sha256"):
        raise UnifiedEngineError("installed OpenOCD binary differs from its manifest")
    pinned = pinned_all.get(architecture) if isinstance(pinned_all, dict) else None
    if (not isinstance(pinned, dict) or pinned.get("engine_id") != engine_id
            or pinned.get("binary_sha256") != binary_sha256
            or pinned.get("payload_sha256") != manifest.get("payload_sha256")):
        raise UnifiedEngineError(
            "installed engine is not the pinned formal Unified engine for " + architecture)
    return {
        "engine_id": engine_id,
        "target_arch": architecture,
        "upstream_version": version,
        "upstream_commit": commit,
        "binary_sha256": binary_sha256,
        "payload_sha256": pinned["payload_sha256"],
        "artifact_sha256": pinned.get("artifact_sha256"),
        "build_inputs_sha256": manifest.get("build_inputs_sha256"),
        "binary": binary,
        "scripts_root": scripts,
    }


def require_version_banner(banner: str, engine: dict[str, Any]) -> str:
    """The binary must report the manifest's upstream version and commit."""
    version = re.escape(engine["upstream_version"])
    commit = engine["upstream_commit"][:7]
    pattern = rf"Open On-Chip Debugger\s+{version}(?:-g{commit}[0-9a-f]*)(?:-dirty)?(?:\s|$)"
    if "+dev" not in engine["upstream_version"]:
        pattern = rf"Open On-Chip Debugger\s+{version}(?:-g{commit}[0-9a-f]*)?(?:-dirty)?(?:\s|$)"
    match = re.search(pattern, banner)
    if match is None:
        raise UnifiedEngineError("OpenOCD version banner differs from the engine manifest")
    return match.group(0).strip()


def public_identity(engine: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in engine.items() if key not in ("binary", "scripts_root")}
