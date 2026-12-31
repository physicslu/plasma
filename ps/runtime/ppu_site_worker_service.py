#!/usr/bin/env python3
"""systemd entry for plasma-site-worker.service (root; AF_UNIX only).

Fail-closed wiring of the C-3 core: two sockets (control for the Runtime
group, transport for the Package group), trusted Runtime = plasma-server
MainPID, Job lease = C-1 ``execution_lease``, seals under ``/run/plasma-z2-swd05``.
Exits non-zero (systemd restarts it) if any prerequisite is missing; while it
is down the Runtime cannot open Site sessions, so Site Packages fail closed.

No versioned path lives here:

* Python = the interpreter systemd started this service with
  (``sys.executable``), i.e. the Active Python Runtime of the unit.
* OpenOCD = the engine named by the root-owned selection record
  ``ENGINE_SELECTION`` (install root + binary/admission SHA256 + driver + ABI +
  qualified adapter speed), written only by ``ppu_site_engine.py select``. It is verified at startup and pinned for
  the life of this process; a new selection takes effect only on a service
  restart (behind the deployment's Runtime quiesce). A missing / invalid /
  mismatching selection never falls back to another install: the Worker
  still serves ``status`` but every session is refused ``ENGINE_NOT_READY``.
"""
from __future__ import annotations

import grp
import hashlib
import importlib.util
import json
import os
import signal
import stat
import subprocess
import sys
import threading
from functools import partial
from pathlib import Path
from typing import Any, Mapping

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ppu_site_worker as worker  # noqa: E402
from ppu_site_engine import (  # noqa: E402,F401  (re-exported for callers)
    ENGINE_BASE, ENGINE_SCHEMA, ENGINE_SELECTION, EngineNotReady, EngineSelection, load_engine,
    native_engine,
)
from ppu_site_adapter_abi5 import Abi5OpenocdAdapter  # noqa: E402
from ppu_site_adapter_native import NativeStm32f1Adapter  # noqa: E402

RUN = Path(os.environ.get("RUNTIME_DIRECTORY", "/run/plasma-site-worker"))
#: Seals and their verifications: RAM. They outlive the Worker, not Linux: after a
#: boot Root admits no Site before the FPGA was loaded again (``_confirm_current``).
STATE = Path("/run/plasma-z2-swd05")
RUNTIME_CONTROL = Path("/run/plasma-server/control.sock")
#: Written by the Runtime, one line per verified PASS ACK; only read here.
EVIDENCE_ACKS = Path("/var/lib/plasma/evidence-acks")
EVIDENCE_INTERVAL_S = 60.0
EVIDENCE_NEXT_S = 0.02  # between two rounds: whoever needs the PPU gets it
EVIDENCE_RETRY_S = 1.0  # work waits for an idle PPU, and the pause may be short
PYTHON = Path(sys.executable)

class NotReadyAdapter:
    """Serves ``status`` only; every session is refused ENGINE_NOT_READY."""
    name = "engine-not-ready"
    supported_sites: frozenset[int] = frozenset()
    operations: frozenset[str] = frozenset()

    def __init__(self, code: str) -> None:
        self.not_ready = code

    def identity(self) -> Mapping[str, Any]:
        return {"state": "ENGINE_NOT_READY"}

    def startup_sealed_sites(self) -> set[int]:
        return set()

    def run(self, *_args: Any, **_kwargs: Any) -> Mapping[str, Any]:
        raise worker.TransportDenied("ENGINE_NOT_READY")


def default_adapter(record: Path = ENGINE_SELECTION, *, python: Path = PYTHON,
                    base: Path = ENGINE_BASE, require_root: bool = True):
    try:
        engine = load_engine(record, base=base, require_root=require_root)
    except EngineNotReady as exc:
        print(f"SITE_WORKER_ENGINE_NOT_READY:{exc.code}", file=sys.stderr)
        return NotReadyAdapter(exc.code)
    return Abi5OpenocdAdapter(openocd_root=engine.openocd_root, python=python,
                              adapter_khz=engine.adapter_khz,
                              adapter_driver=engine.adapter_driver,
                              verified_engine=engine)


def _root_owned(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    if (not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            or info.st_uid != 0 or info.st_mode & 0o022):
        raise ValueError("IIC_RELEASE_PATH_UNTRUSTED")


def verified_iic_release(product_root: Path, bootstrap: Path):
    """Reuse the installed same-commit release and full-copy integrity checks.

    Root service only: no user/Bundle-supplied code, library or Python path.
    The native binary stays in the existing immutable release, not a new
    independently versioned engine or writable runtime directory.
    """
    if os.geteuid() != 0 or not product_root.is_absolute() or not bootstrap.is_absolute():
        raise ValueError("IIC_RELEASE_ROOT_REQUIRED")
    for directory in (*reversed(product_root.parents), product_root, product_root / "releases"):
        _root_owned(directory, directory=True)
    current = product_root / "current"
    link = current.lstat()
    if not stat.S_ISLNK(link.st_mode) or link.st_uid != 0:
        raise ValueError("IIC_CURRENT_RELEASE_UNTRUSTED")
    release = current.resolve(strict=True)
    if release.parent != product_root / "releases":
        raise ValueError("IIC_CURRENT_RELEASE_UNTRUSTED")
    _root_owned(release, directory=True)
    library = release / "runtime/ppu/native/libplasma_pin_router.so"
    if not os.path.lexists(library):
        return None  # Legacy Python-only release, not IIC-enabled.
    for path in release.rglob("*"):
        _root_owned(path, directory=path.is_dir() and not path.is_symlink())
    for directory in (*reversed(bootstrap.parents), bootstrap):
        _root_owned(directory, directory=True)
    identity_path = bootstrap / "control-plane.json"
    _root_owned(identity_path)
    identity = json.loads(identity_path.read_bytes())
    release_meta = json.loads((release / "release.json").read_bytes())
    manifest_path = release / "runtime/control-plane/control-plane-manifest.json"
    manifest_raw = manifest_path.read_bytes()
    if (identity.get("schema") != "plasma.ppu.control-plane-identity.v1"
            or identity.get("release_id") != release.name
            or identity.get("release_git_sha") != release_meta.get("git_sha")
            or identity.get("site_worker_protocol") != worker.PROTOCOL
            or identity.get("control_plane_manifest_sha256") != hashlib.sha256(manifest_raw).hexdigest()):
        raise ValueError("IIC_CONTROL_PLANE_RELEASE_MISMATCH")
    files = json.loads(manifest_raw)["files"]
    # SPI source is part of the same release closure when shipped. Legacy
    # releases without this candidate remain supported; an unlisted file
    # must never acquire trusted Provider authority.
    names = ("ppu-z2-installer.py", "ppu_site_worker.py",
             "ppu_site_worker_service.py", "ppu_site_adapter_iic.py",
             "ppu_site_adapter_native.py")
    if "ppu_site_adapter_spi.py" in files:
        names += ("ppu_site_adapter_spi.py",)
    elif os.path.lexists(bootstrap / "ppu_site_adapter_spi.py"):
        raise ValueError("SPI_CONTROL_PLANE_FILE_UNBOUND")
    for name in names:
        path = bootstrap / name
        _root_owned(path)
        if hashlib.sha256(path.read_bytes()).hexdigest() != files[name]:
            raise ValueError("IIC_CONTROL_PLANE_FILE_MISMATCH")
    # Existing release verifier: exact file set, SHA256SUMS, manifest, protocol.
    spec = importlib.util.spec_from_file_location("plasma_iic_release_verifier",
                                                bootstrap / "ppu-z2-installer.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module._verify_internal_hashes(release)
    module._verify_release_manifest(release)
    runtime = module._verify_runtime(release)
    module.verify_control_plane_tree(release / "runtime", runtime)
    return release, library


def installed_iic_adapters(product_root: Path = Path("/opt/plasma"),
                           bootstrap: Path = Path(__file__).resolve().parent):
    """Register native adapters only from the verified current release."""
    adapters: list[Any] = []
    try:
        verified = verified_iic_release(product_root, bootstrap)
        if verified is None:
            return ()
        release, library = verified
        try:
            adapters.append(NativeStm32f1Adapter(engine=native_engine(product_root), python=PYTHON))
        except EngineNotReady as exc:  # its Routes are refused, nothing replaces it
            print(f"SITE_WORKER_NATIVE_SWD_NOT_READY:{exc.code}", file=sys.stderr)
        app = release / "runtime/ppu/ppu.pyz"
        # The unit stays isolated (-I -B -S). Only the verified release zipapp
        # supplies these Python modules; never use PYTHONPATH or a checkout.
        sys.path.insert(0, str(app))
        from plasma_interfaces.pin_router import load_library, validate_armv7_library
        from ppu_site_adapter_iic import IicEepromAdapter, root_iic_job_session
        validate_armv7_library(library)
        native = load_library(library)  # actual ctypes layout must agree
        def admission(protocol: str, action: str, site: int):
            if protocol not in ("iic", "spi"):
                raise worker.TransportDenied("NATIVE_ADMISSION_PROTOCOL_INVALID")
            helper = release / f"runtime/control-plane/z2/plasma_{protocol}_site_admission.py"
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-S", str(helper), action, str(site)],
                capture_output=True, text=True, timeout=30,
                env={"PATH": "/usr/bin:/bin", "LANG": "C"})
            rows = [line.split("=", 1)[1] for line in result.stdout.splitlines()
                    if line.startswith(f"PLASMA_{protocol.upper()}_SITE_ADMISSION=")]
            if result.returncode != 0 or len(rows) != 1:
                raise worker.TransportUnknown(f"{protocol.upper()}_ROOT_ADMISSION_UNPROVEN")
            return json.loads(rows[0])

        def identity():
            try:
                journal = Path("/var/lib/plasma-privileged/fpga-deployment-state.json")
                _root_owned(journal)
                raw = journal.read_bytes()
                state = json.loads(raw)
                return {"journal_sha256": hashlib.sha256(raw).hexdigest(),
                        **{key: state[key] for key in ("status", "image_id", "session_id",
                                                       "boot_id", "firmware_sha256")}}
            except (OSError, ValueError, KeyError, TypeError):
                return {"state": "UNREADABLE"}

        def owner_sites():
            records = Path("/run/plasma-z2-swd05")
            return {site for site in (1, 2) for protocol in ("swd", "iic", "spi", "uart")
                    if os.path.lexists(records / f"{protocol}-site{site}-admission")}

        adapters.append(IicEepromAdapter(
            driver_abi="plasma_iic:1",
            session_factory=partial(root_iic_job_session,
                                    admit=partial(admission, "iic", "admit"),
                                    revoke=partial(admission, "iic", "revoke"),
                                    router_library=native),
            identity=identity, startup_sealed_sites=owner_sites,
            platform={"platform": "linux-armv7", "board": "pynq-z2",
                      "fpga_part": "xc7z020clg400-1"}))
        # Legacy releases have no SPI adapter. The verifier above binds the
        # bootstrap source and helper tree to the same immutable release.
        if os.path.lexists(bootstrap / "ppu_site_adapter_spi.py"):
            try:
                _root_owned(release / "runtime/control-plane/z2/plasma_spi_site_admission.py")
                from ppu_site_adapter_spi import SpiReadVerifyAdapter, root_spi_job_session
                adapters.append(SpiReadVerifyAdapter(
                    driver_abi="plasma_spi:1",
                    session_factory=partial(root_spi_job_session,
                                            admit=partial(admission, "spi", "admit-programmable"),
                                            revoke=partial(admission, "spi", "revoke"),
                                            router_library=native),
                    identity=identity, startup_sealed_sites=owner_sites,
                    platform={"platform": "linux-armv7", "board": "pynq-z2",
                              "fpga_part": "xc7z020clg400-1"}))
            except Exception as exc:
                print(f"SITE_WORKER_SPI_NOT_READY:{type(exc).__name__}", file=sys.stderr)
        return tuple(adapters)
    except Exception as exc:
        # An unavailable IIC release cannot stop the existing SWD service or
        # silently substitute a different binary.
        print(f"SITE_WORKER_IIC_NOT_READY:{type(exc).__name__}", file=sys.stderr)
        return tuple(adapters)


def build(run_dir: Path = RUN, state_dir: Path = STATE, *, adapter=None,
          runtime_pid=None, lease_verifier=None, control_gid=None, transport_gid=None,
          provider_adapters=None):
    if os.geteuid() != 0 and adapter is None:
        raise SystemExit("SITE_WORKER_REQUIRES_ROOT")
    if provider_adapters is None:
        provider_adapters = installed_iic_adapters() if adapter is None else ()
    adapter = adapter or default_adapter()
    core = worker.SiteWorkerCore(
        adapter,
        runtime_pid=runtime_pid or worker.systemd_main_pid("plasma-server.service"),
        lease_verifier=lease_verifier or worker.runtime_lease_verifier(RUNTIME_CONTROL),
        seal_dir=state_dir / "seals", provider_adapters=tuple(provider_adapters))
    control = worker.SiteWorkerServer(
        core, run_dir / "control.sock", mode=0o660, role="control",
        group=grp.getgrnam("plasma").gr_gid if control_gid is None else control_gid)
    transport = worker.SiteWorkerServer(
        core, run_dir / "transport.sock", mode=0o660, role="transport",
        group=grp.getgrnam("plasma-package").gr_gid if transport_gid is None else transport_gid)
    return core, control, transport


def maintain_evidence(core: worker.SiteWorkerCore, stop: threading.Event) -> None:
    """Never ends the Worker: without a round everything is simply kept."""
    delay, low = EVIDENCE_INTERVAL_S, False
    while not stop.wait(delay):
        delay = EVIDENCE_INTERVAL_S
        try:
            cleaned = core.maintain_evidence(
                EVIDENCE_ACKS, partial(worker.runtime_idle_gate, RUNTIME_CONTROL))
            if cleaned is not None:
                delay = EVIDENCE_NEXT_S if cleaned else EVIDENCE_RETRY_S
            # One disk, one folder for each program; a PPU may lack either.
            stores = [adapter for adapter in getattr(core, "_adapters", (core.adapter,))
                      if hasattr(adapter, "evidence_low") and adapter.evidence_dir.is_dir()]
            if any(store.evidence_low() for store in stores) is not low and stores:
                low = not low
                kept = [store.evidence_storage() for store in stores]
                free, files, size = kept[0][0], sum(k[1] for k in kept), sum(k[2] for k in kept)
                print(f"SITE_WORKER_EVIDENCE_STORAGE_{'LOW' if low else 'RECOVERED'}:free={free}"
                      f",kept_files={files},kept_bytes={size}", file=sys.stderr, flush=True)
        except Exception as exc:
            print(f"SITE_WORKER_EVIDENCE_RETENTION_FAILED:{type(exc).__name__}", file=sys.stderr)


def main() -> int:
    core, control, transport = build()
    control.start()
    transport.start()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    threading.Thread(target=maintain_evidence, args=(core, stop), daemon=True).start()
    stop.wait()
    control.close()
    transport.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
