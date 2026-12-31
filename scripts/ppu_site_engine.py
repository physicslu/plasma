#!/usr/bin/env python3
"""C-3 OpenOCD engine: select and verify (root on Z2; no hardware).

The Site Worker never names an OpenOCD version. It runs the engine recorded
in the root-owned selection record ``/etc/plasma/site-worker-engine.json``
(schema ``plasma.ppu.site-worker-engine.v1``). This module is the ONE owner
of that record. Installing an engine is NOT done here (ADR-0011 / U2): the
single installer is ``openocd-runtime.py install``, which writes the
immutable, content-addressed ``<engine_id>/`` directory with its v3
``plasma-runtime.json`` manifest. The Install/Deploy transaction then selects
the engine its Kit pins (``selection_for_engine`` + the coordinator journal).

``select ENGINE_ID [--adapter-khz N] [--restart]``
    Re-verify that installed engine and atomically write the selection
    record (SWCLK = ``--adapter-khz``, else the current selection's, else the
    driver default). ``--restart`` restarts ``plasma-site-worker.service``
    while holding the Runtime's Job-admission gate (no active Job); without
    it the new selection takes effect on the next Worker start.
``status``
    Selected engine identity (engine_id, version, binary digest, driver ABI).
``list``
    Installed engines (with/without manifest) and the current selection.

Only the Unified engine (ADR-0011, Manifest v3) is selectable. A rollback to a
pre-Unified Runtime restores the previous selection record bytes and that
Runtime's own control plane; nothing here reads or guesses retired engines.
No path, version or build ID of any engine is written in source here.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

ENGINE_SELECTION = Path("/etc/plasma/site-worker-engine.json")
ENGINE_BASE = Path("/opt/plasma/programming-engines/openocd")
ENGINE_SCHEMA = "plasma.ppu.site-worker-engine.v1"
# Unified engine (openocd-runtime.py install, manifest schema_version 3).
UNIFIED_MANIFEST_NAME = "plasma-runtime.json"
UNIFIED_ROLE = "plasma-openocd-engine"
SUPPORTED_DRIVER_ABI = {"plasma_swd": frozenset({5})}
ADMISSION_NAME = "plasma_swd_site_admission.py"
RUNTIME_ID = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,127}\Z")
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
# SWCLK for a first selection (no previous record): the HIL-qualified default.
DEFAULT_ADAPTER_KHZ = 2000
NATIVE_PROGRAM = "plasma-stm32f1"
WORKER_UNIT = "plasma-site-worker.service"


class EngineNotReady(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class EngineSelection:
    openocd_root: Path
    openocd_sha256: str
    admission_sha256: str
    adapter_driver: str
    driver_abi: int
    adapter_khz: int
    record_sha256: str


@dataclass(frozen=True)
class NativeEngine:
    """The native Programmer of the installed PPU release (no OpenOCD file)."""
    program: Path
    admission: Path
    adapter_driver: str
    driver_abi: int
    adapter_khz: int
    record_sha256: str  # of the program itself: it has no selection record


def native_engine(product_root: Path = Path("/opt/plasma"), *,
                  require_root: bool = True) -> NativeEngine:
    """Part of the release, so it is installed, verified and rolled back with it."""
    try:
        runtime = (Path(product_root) / "current").resolve(strict=True) / "runtime"
    except (OSError, RuntimeError):
        raise EngineNotReady("NATIVE_PROGRAM_NOT_INSTALLED") from None
    program = runtime / "ppu" / "native" / NATIVE_PROGRAM
    admission = runtime / "control-plane" / "z2" / ADMISSION_NAME
    _trusted_file(admission, require_root=require_root)
    _need(_trusted_file(program, require_root=require_root).st_mode & 0o100 != 0,
          "NATIVE_PROGRAM_NOT_EXECUTABLE")
    return NativeEngine(program, admission, "plasma_swd", 5, DEFAULT_ADAPTER_KHZ, _sha256(program))


def _need(ok: bool, code: str) -> None:
    if not ok:
        raise EngineNotReady(code)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _trusted_file(path: Path, *, require_root: bool) -> os.stat_result:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise EngineNotReady("MISSING:" + path.name) from None
    except OSError:
        raise EngineNotReady("UNREADABLE:" + path.name) from None
    _need(stat.S_ISREG(info.st_mode), "NOT_REGULAR_FILE:" + path.name)
    _need(info.st_mode & 0o022 == 0, "WRITABLE_BY_OTHERS:" + path.name)
    if require_root:
        _need(info.st_uid == 0, "NOT_ROOT_OWNED:" + path.name)
    return info


def _engine_fields(data: Any, code: str) -> tuple[str, int, int]:
    _need(isinstance(data, dict), code)
    driver, abi, khz = data.get("adapter_driver"), data.get("driver_abi"), data.get("adapter_khz")
    _need(type(driver) is str and driver in SUPPORTED_DRIVER_ABI
          and type(abi) is int and abi in SUPPORTED_DRIVER_ABI[driver],
          "DRIVER_ABI_UNSUPPORTED")
    _need(type(khz) is int and 0 < khz <= 100_000, "ADAPTER_KHZ_INVALID")
    return driver, abi, khz


def verify_installed(root: Path, *, openocd_sha256: str, admission_sha256: str,
                     require_root: bool = True) -> None:
    binary = root / "bin" / "openocd"
    admission = root / "libexec" / ADMISSION_NAME
    _trusted_file(binary, require_root=require_root)
    _trusted_file(admission, require_root=require_root)
    _need(_sha256(binary) == openocd_sha256, "OPENOCD_SHA256_MISMATCH")
    _need(_sha256(admission) == admission_sha256, "ADMISSION_SHA256_MISMATCH")
    _need((root / "share" / "openocd" / "scripts").is_dir(), "SCRIPTS_ROOT_MISSING")


def load_engine(record: Path = ENGINE_SELECTION, *, base: Path = ENGINE_BASE,
                require_root: bool = True) -> EngineSelection:
    """Resolve and verify the selected OpenOCD engine (raises EngineNotReady;
    never guesses an install from directory names, never falls back)."""
    _trusted_file(record, require_root=require_root)
    try:
        raw = record.read_bytes()
        data: Any = json.loads(raw)
    except (OSError, ValueError):
        raise EngineNotReady("SELECTION_UNREADABLE") from None
    _need(isinstance(data, dict) and set(data) == {
        "schema", "openocd_root", "openocd_sha256", "admission_sha256",
        "adapter_driver", "driver_abi", "adapter_khz"}, "SELECTION_FIELDS_INVALID")
    _need(data["schema"] == ENGINE_SCHEMA, "SELECTION_SCHEMA_UNSUPPORTED")
    root_raw = data["openocd_root"]
    _need(type(root_raw) is str and Path(root_raw).is_absolute()
          and ".." not in Path(root_raw).parts, "SELECTION_ROOT_INVALID")
    root = Path(root_raw)
    _need(root.parent == base and not root.is_symlink() and root.is_dir(),
          "SELECTION_ROOT_NOT_INSTALLED")
    for field in ("openocd_sha256", "admission_sha256"):
        _need(type(data[field]) is str and re.fullmatch(r"[0-9a-f]{64}", data[field]) is not None,
              "SELECTION_DIGEST_INVALID")
    try:
        driver, abi, khz = _engine_fields(data, "SELECTION_FIELDS_INVALID")
    except EngineNotReady as exc:
        raise EngineNotReady("SELECTION_" + exc.code) from None
    verify_installed(root, openocd_sha256=data["openocd_sha256"],
                     admission_sha256=data["admission_sha256"], require_root=require_root)
    return EngineSelection(root, data["openocd_sha256"], data["admission_sha256"], driver,
                           abi, khz, hashlib.sha256(raw).hexdigest())


# --- manifest / selection --------------------------------------------------------------

def _write_atomic(path: Path, text: str, *, mode: int = 0o644) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _read_object(path: Path, missing: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise EngineNotReady(missing) from None
    except (OSError, ValueError):
        raise EngineNotReady("ENGINE_MANIFEST_UNREADABLE") from None
    _need(isinstance(data, dict), "ENGINE_MANIFEST_INVALID")
    return data


def _manifest(root: Path) -> dict[str, Any]:
    """Normalized engine manifest of an installed engine directory.

    Only a Unified engine (the v3 ``plasma-runtime.json`` written by
    ``openocd-runtime.py install``) is selectable. Any other directory (a
    retired Generic or pre-Unified Native engine) is not.
    """
    unified = root / UNIFIED_MANIFEST_NAME
    _need(not unified.is_symlink(), "ENGINE_MANIFEST_INVALID")
    data = _read_object(unified, "ENGINE_NOT_INSTALLED_BY_TOOL")
    _need(data.get("schema_version") == 3, "ENGINE_NOT_SITE_CAPABLE")
    _need(data.get("role") == UNIFIED_ROLE and data.get("engine_id") == root.name,
          "ENGINE_MANIFEST_INVALID")
    for field in ("binary_sha256", "admission_sha256", "payload_sha256"):
        _need(type(data.get(field)) is str and HEX64.fullmatch(data[field]) is not None,
              "ENGINE_MANIFEST_INVALID")
    return {"manifest_schema": 3, "engine_id": root.name,
            "openocd_version": data.get("upstream_version"),
            "upstream_commit": data.get("upstream_commit"),
            "openocd_sha256": data["binary_sha256"],
            "admission_sha256": data["admission_sha256"],
            "payload_sha256": data["payload_sha256"],
            "build_inputs_sha256": data.get("build_inputs_sha256"),
            "adapter_driver": data.get("adapter_driver"),
            "driver_abi": data.get("driver_abi")}


def _driver_fields(data: Mapping[str, Any]) -> tuple[str, int]:
    driver, abi = data.get("adapter_driver"), data.get("driver_abi")
    _need(type(driver) is str and driver in SUPPORTED_DRIVER_ABI
          and type(abi) is int and abi in SUPPORTED_DRIVER_ABI[driver],
          "DRIVER_ABI_UNSUPPORTED")
    return driver, abi


def _verified_engine(engine_id: str, *, base: Path, require_root: bool) -> tuple[Path, dict]:
    _need(type(engine_id) is str and RUNTIME_ID.fullmatch(engine_id) is not None,
          "RUNTIME_ID_INVALID")
    root = base / engine_id
    _need(root.is_dir() and not root.is_symlink(), "ENGINE_NOT_INSTALLED")
    manifest = _manifest(root)
    try:
        _driver_fields(manifest)
    except EngineNotReady:
        raise EngineNotReady("ENGINE_MANIFEST_INVALID:DRIVER_ABI_UNSUPPORTED") from None
    verify_installed(root, openocd_sha256=str(manifest.get("openocd_sha256")),
                     admission_sha256=str(manifest.get("admission_sha256")),
                     require_root=require_root)
    return root, manifest


def selection_record(root: Path, manifest: Mapping[str, Any],
                     adapter_khz: int | None = None) -> dict[str, Any]:
    """``adapter_khz``: the Runtime's chosen SWCLK (default ``DEFAULT_ADAPTER_KHZ``)."""
    khz = adapter_khz if adapter_khz is not None else DEFAULT_ADAPTER_KHZ
    _need(type(khz) is int and 0 < khz <= 100_000, "ADAPTER_KHZ_INVALID")
    return {"schema": ENGINE_SCHEMA, "openocd_root": str(root),
            "openocd_sha256": manifest["openocd_sha256"],
            "admission_sha256": manifest["admission_sha256"],
            "adapter_driver": manifest["adapter_driver"], "driver_abi": manifest["driver_abi"],
            "adapter_khz": khz}


def _current_adapter_khz(record: Path) -> int | None:
    """The SWCLK the current selection carries (kept across an engine switch)."""
    with contextlib.suppress(OSError, ValueError, AttributeError):
        if record.is_file() and not record.is_symlink():
            khz = json.loads(record.read_text(encoding="utf-8")).get("adapter_khz")
            if type(khz) is int and 0 < khz <= 100_000:
                return khz
    return None


def selection_for_engine(engine_id: str, *, record: Path = ENGINE_SELECTION,
                         base: Path = ENGINE_BASE, require_root: bool = True) -> dict[str, Any]:
    """Verified selection record for one explicitly named installed engine.

    Used by the Install/Deploy transaction for the Kit-pinned ``engine_id``
    (never a directory guess, never a fallback). The current SWCLK is kept.
    """
    root, manifest = _verified_engine(engine_id, base=base, require_root=require_root)
    return selection_record(root, manifest, _current_adapter_khz(record))


def select(runtime_id: str, *, record: Path = ENGINE_SELECTION, base: Path = ENGINE_BASE,
           restart: bool = False, require_root: bool = True, adapter_khz: int | None = None,
           hold_gate: Callable[[], Any] | None = None,
           run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> dict[str, Any]:
    if require_root:
        _need(os.geteuid() == 0, "ROOT_REQUIRED")
    root, manifest = _verified_engine(runtime_id, base=base, require_root=require_root)
    if adapter_khz is not None:
        _need(type(adapter_khz) is int and 0 < adapter_khz <= 100_000, "ADAPTER_KHZ_INVALID")
    new = selection_record(root, manifest,
                           adapter_khz if adapter_khz is not None else _current_adapter_khz(record))
    previous = None
    if record.exists():
        with contextlib.suppress(OSError, ValueError, AttributeError):
            previous = json.loads(record.read_text(encoding="utf-8")).get("openocd_root")

    def apply() -> None:
        record.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(record, json.dumps(new, indent=2, sort_keys=True) + "\n")
        load_engine(record, base=base, require_root=require_root)  # the Worker's own check
        if restart:
            r = run(["systemctl", "restart", WORKER_UNIT], capture_output=True, text=True,
                    timeout=120)
            _need(r.returncode == 0, "WORKER_RESTART_FAILED")

    if restart:
        gate = hold_gate or _runtime_gate
        with gate():  # no Runtime Job may run while the Worker restarts
            apply()
    else:
        apply()
    return {"result": "SELECTED", "runtime_id": runtime_id, "previous_root": previous,
            "record": str(record), "worker_restarted": restart, **new}


def _runtime_gate():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from ppu_asset_set import held_runtime_asset_lease  # noqa: PLC0415
    return held_runtime_asset_lease()


def selected_identity(*, record: Path = ENGINE_SELECTION, base: Path = ENGINE_BASE,
                      require_root: bool = True) -> dict[str, Any]:
    """Verified identity of the engine the Site Worker would run (status/verify)."""
    try:
        selected = load_engine(record, base=base, require_root=require_root)
        manifest = _manifest(selected.openocd_root)
        _need(manifest.get("openocd_sha256") == selected.openocd_sha256
              and manifest.get("admission_sha256") == selected.admission_sha256,
              "SELECTION_MANIFEST_MISMATCH")
    except EngineNotReady as exc:
        return {"selection": "NOT_READY", "code": exc.code, "record": str(record)}
    return {"selection": "READY", "record": str(record),
            "record_sha256": selected.record_sha256,
            "engine_id": manifest["engine_id"], "engine_root": str(selected.openocd_root),
            "manifest_schema": manifest["manifest_schema"],
            "openocd_version": manifest.get("openocd_version"),
            "upstream_commit": manifest.get("upstream_commit"),
            "binary_sha256": selected.openocd_sha256,
            "admission_sha256": selected.admission_sha256,
            "payload_sha256": manifest.get("payload_sha256"),
            "adapter_driver": selected.adapter_driver, "driver_abi": selected.driver_abi,
            "adapter_khz": selected.adapter_khz}


def programmer_reports(engine: Mapping[str, Any], product_root: Path = Path("/opt/plasma"), *,
                       require_root: bool = True) -> dict[str, dict[str, Any]]:
    """What each installed Programmer really is, hashed now from its own files.

    ``engine``: the answer of ``selected_identity``, which has just done that.
    ``not_proved`` names what no hash covers here. A digest that was only written
    down at install time is reported, and is in that list too.
    """
    found: dict[str, dict[str, Any]] = {}
    found["openocd-engine"] = (
        {"code": engine.get("code")} if engine.get("selection") != "READY" else {"programmer": {
            "version": engine["engine_id"], "executable_sha256": engine["binary_sha256"],
            "admission_sha256": engine["admission_sha256"],
            "package_sha256": engine["payload_sha256"],
            "driver_abi": f"{engine['adapter_driver']}:{engine['driver_abi']}",
            "not_proved": ["package_sha256", "scripts", "shared_libraries"]}})
    try:
        native = native_engine(product_root, require_root=require_root)
        found["native-programmer"] = {"programmer": {
            "version": native.program.parents[3].name,  # of the PPU release it is part of
            "executable_sha256": native.record_sha256,
            "admission_sha256": _sha256(native.admission), "package_sha256": None,
            "driver_abi": f"{native.adapter_driver}:{native.driver_abi}",
            "not_proved": ["package_sha256"]}}
    except EngineNotReady as exc:
        found["native-programmer"] = {"code": exc.code}
    return found


def list_engines(*, record: Path = ENGINE_SELECTION, base: Path = ENGINE_BASE,
                 require_root: bool = True) -> dict[str, Any]:
    selected = None
    try:
        selected = str(load_engine(record, base=base, require_root=require_root).openocd_root)
        state = "READY"
    except EngineNotReady as exc:
        state = "NOT_READY:" + exc.code
    engines = []
    if base.is_dir():
        for root in sorted(p for p in base.iterdir() if p.is_dir() and not p.name.startswith(".")):
            try:
                manifest = _manifest(root)
                info = {k: manifest.get(k) for k in ("manifest_schema", "openocd_version",
                                                    "adapter_driver", "driver_abi",
                                                    "openocd_sha256")}
            except EngineNotReady as exc:
                info = {"manifest": exc.code}
            engines.append({"runtime_id": root.name, "selected": str(root) == selected, **info})
    return {"selection": state, "selected_root": selected, "engines": engines}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("select")
    s.add_argument("runtime_id", metavar="ENGINE_ID")
    s.add_argument("--restart", action="store_true")
    s.add_argument("--adapter-khz", type=int,
                   help="Runtime SWCLK in kHz (default: keep the current selection's)")
    st = sub.add_parser("status")
    st.add_argument("--record", type=Path, default=ENGINE_SELECTION)
    st.add_argument("--base", type=Path, default=ENGINE_BASE)
    sub.add_parser("list")
    args = parser.parse_args(argv)
    try:
        if args.command == "select":
            out = select(args.runtime_id, restart=args.restart, adapter_khz=args.adapter_khz)
        elif args.command == "status":
            out = selected_identity(record=args.record, base=args.base)
            print(json.dumps(out, indent=2, sort_keys=True))
            return 0 if out["selection"] == "READY" else 1
        else:
            out = list_engines()
    except EngineNotReady as exc:
        print(json.dumps({"result": "REFUSED", "code": exc.code}), file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
