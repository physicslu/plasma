"""Host-only fixtures: real v3 Unified engines installed by openocd-runtime.py.

The engines come from the real ``package_engine`` + ``install_artifact`` code
(fake ELF binary; version/ldd/arch probes faked), so selection and deployment
tests exercise exactly the installed layout a PPU gets. A pre-Unified Native
engine and a Generic engine (schema 2) are hand-made: they exist only as
historical directories on a PPU and are never selectable by current code. A
pre-Unified selection record (what a rollback restores) is written raw.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from .test_plasma_openocd_engine_v3 import INPUTS, MODULE as RUNTIME, ROOT, _compile_dir

ADMISSION = ROOT / "scripts/z2/plasma_swd_site_admission.py"


@pytest.fixture
def fake_engine_host(monkeypatch):
    monkeypatch.setattr(RUNTIME.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(RUNTIME, "_probe_openocd", lambda _p: (
        "0.12.0+dev", "Open On-Chip Debugger 0.12.0+dev-g5088db4c9-dirty (2026-10-21-21:26)"))
    monkeypatch.setattr(RUNTIME, "_ldd_dependencies", lambda _p: ["libc.so.6 => /lib/libc.so.6"])
    monkeypatch.setattr(RUNTIME, "_require_install_target", lambda arch: arch)


def build_unified(tmp_path: Path, name: str, *, admission_suffix: str = "") -> dict:
    """One packaged v3 artifact; a distinct ``admission_suffix`` = a new engine_id."""
    work = tmp_path / f"build-{name}"
    work.mkdir(parents=True, exist_ok=True)
    compile_dir = work / "compile"
    if not compile_dir.exists():
        compile_dir = _compile_dir(work)
    admission = work / "admission.py"
    admission.write_bytes(ADMISSION.read_bytes() + admission_suffix.encode())
    return RUNTIME.package_engine(compile_dir=compile_dir, inputs_path=INPUTS,
                                  output_dir=work / "out", repo_root=ROOT, admission=admission)


def install_unified(tmp_path: Path, product: Path, name: str, *,
                    admission_suffix: str = "") -> dict:
    built = build_unified(tmp_path, name, admission_suffix=admission_suffix)
    result = RUNTIME.install_artifact(Path(built["artifact"]), product_root=product)
    return {**built, **result}


def install_legacy_native(base: Path, name: str = "0.12.0-5088db4c9154-plasma-swd-aaaa-bbbb",
                          *, adapter_khz: int = 2000) -> dict:
    """A pre-U2 hand-installed Native engine directory (rollback target)."""
    root = base / name
    (root / "bin").mkdir(parents=True)
    (root / "libexec").mkdir()
    (root / "share/openocd/scripts/target").mkdir(parents=True)
    binary = b"\x7fELF-legacy-native"
    admission = b"# legacy admission\n"
    (root / "bin/openocd").write_bytes(binary)
    (root / "bin/openocd").chmod(0o755)
    (root / "libexec/plasma_swd_site_admission.py").write_bytes(admission)
    manifest = {"schema": "plasma.ppu.openocd-engine.v1", "runtime_id": name,
                "openocd_version": "0.12.0",
                "openocd_source_sha": "5088db4c9154ca833c6d558381074b33672e127a",
                "openocd_sha256": hashlib.sha256(binary).hexdigest(),
                "admission_sha256": hashlib.sha256(admission).hexdigest(),
                "adapter_driver": "plasma_swd", "driver_abi": 5, "adapter_khz": adapter_khz}
    (root / "plasma-engine.json").write_text(json.dumps(manifest))
    for path in (root / "libexec/plasma_swd_site_admission.py", root / "plasma-engine.json"):
        path.chmod(0o644)
    return {"engine_id": name, "root": root, **manifest}


def write_legacy_selection(record: Path, legacy: dict, schema: str) -> bytes:
    """The raw pre-Unified selection record a PPU (or a rollback) may carry."""
    data = json.dumps({"schema": schema, "openocd_root": str(legacy["root"]),
                       "openocd_sha256": legacy["openocd_sha256"],
                       "admission_sha256": legacy["admission_sha256"],
                       "adapter_driver": "plasma_swd", "driver_abi": 5,
                       "adapter_khz": legacy["adapter_khz"]}, sort_keys=True).encode() + b"\n"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_bytes(data)
    record.chmod(0o644)
    return data


def install_generic(base: Path, name: str = "0.12.0-9ea7f3d647c8-e4cc0a7af3680a7d") -> Path:
    """A retired Generic (schema 2) engine directory; never Site-selectable."""
    root = base / name
    (root / "bin").mkdir(parents=True)
    (root / "share/openocd/scripts/target").mkdir(parents=True)
    (root / "bin/openocd").write_bytes(b"\x7fELF-generic")
    (root / "plasma-runtime.json").write_text(json.dumps({
        "schema_version": 2, "runtime_id": "0.12.0-9ea7f3d647c8", "engine_id": name}))
    return root
