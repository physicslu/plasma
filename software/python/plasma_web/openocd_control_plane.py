from __future__ import annotations

import hashlib
import json
import platform
import re
import time
from pathlib import Path
from typing import Any

from plasma_core.errors import ErrorCode, PlasmaError
from plasma_interfaces.openocd_worker import OpenOCDWorker


# The Site Worker's root-owned engine selection (ppu_site_engine.py owns it).
ENGINE_SELECTION = Path("/etc/plasma/site-worker-engine.json")
ENGINE_BASE = Path("/opt/plasma/programming-engines/openocd")
ENGINE_SELECTION_SCHEMA = "plasma.ppu.site-worker-engine.v1"
UNIFIED_MANIFEST_NAME = "plasma-runtime.json"
MIN_TIMEOUT_MS = 100
MAX_TIMEOUT_MS = 30_000
EXECUTION_CAPABILITY = "openocd-control-plane-only"


def _request(body: dict[str, Any]) -> tuple[int, int]:
    allowed = {"site_id", "timeout_ms"}
    unknown = sorted(set(body) - allowed)
    missing = sorted(allowed - set(body))
    if unknown:
        raise PlasmaError(
            ErrorCode.INVALID_ARGUMENT,
            f"OpenOCD control-plane request contains unexpected fields: {', '.join(unknown)}",
        )
    if missing:
        raise PlasmaError(
            ErrorCode.INVALID_ARGUMENT,
            f"OpenOCD control-plane request is missing required fields: {', '.join(missing)}",
        )

    site_id = body["site_id"]
    timeout_ms = body["timeout_ms"]
    if isinstance(site_id, bool) or not isinstance(site_id, int) or site_id < 1:
        raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "site_id must be a one-based positive integer")
    if (
        isinstance(timeout_ms, bool)
        or not isinstance(timeout_ms, int)
        or timeout_ms < MIN_TIMEOUT_MS
        or timeout_ms > MAX_TIMEOUT_MS
    ):
        raise PlasmaError(
            ErrorCode.INVALID_ARGUMENT,
            f"timeout_ms must be between {MIN_TIMEOUT_MS} and {MAX_TIMEOUT_MS}",
        )
    return site_id, timeout_ms


def _validate_site(snapshot: dict[str, Any], site_id: int) -> None:
    sites = snapshot.get("sites")
    if not isinstance(sites, list):
        raise PlasmaError(
            ErrorCode.CONFIG_INVALID,
            "canonical PPU status is missing Site topology",
        )
    known = {
        item.get("site_id")
        for item in sites
        if isinstance(item, dict)
        and isinstance(item.get("site_id"), int)
        and not isinstance(item.get("site_id"), bool)
    }
    if site_id not in known:
        raise PlasmaError(
            ErrorCode.SITE_INVALID,
            f"Site {site_id} is not present in canonical PPU topology",
            context={"site_id": site_id, "known_site_ids": sorted(known)},
        )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _not_configured(message: str, **context: Any) -> PlasmaError:
    return PlasmaError(ErrorCode.INTERFACE_NOT_CONFIGURED, message, recoverable=True,
                       context={k: str(v) for k, v in context.items()})


def _selected_engine(record: Path, base: Path) -> dict[str, Any]:
    """The engine the Site Worker runs (ADR-0011 / U2): the root-owned
    selection record, its binary digest re-checked. No receipt, no guess."""
    try:
        selection = json.loads(record.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise _not_configured("no OpenOCD engine is selected on this PPU", record=record) from exc
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PlasmaError(ErrorCode.CONFIG_INVALID, "OpenOCD engine selection is unreadable",
                          original_exception=exc, context={"record": str(record)}) from exc
    if not isinstance(selection, dict) or selection.get("schema") != ENGINE_SELECTION_SCHEMA:
        raise PlasmaError(ErrorCode.CONFIG_INVALID, "OpenOCD engine selection schema is unsupported")
    root_raw, digest = selection.get("openocd_root"), selection.get("openocd_sha256")
    root = Path(root_raw) if isinstance(root_raw, str) else None
    if (root is None or not root.is_absolute() or ".." in root.parts or root.parent != base
            or root.is_symlink() or not root.is_dir()
            or not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None):
        raise PlasmaError(ErrorCode.CONFIG_INVALID, "OpenOCD engine selection is invalid",
                          context={"record": str(record)})
    binary = root / "bin" / "openocd"
    scripts_root = root / "share" / "openocd" / "scripts"
    if not binary.is_file() or binary.is_symlink():
        raise _not_configured("selected OpenOCD binary is missing", binary=binary)
    if not scripts_root.is_dir():
        raise _not_configured("selected OpenOCD scripts root is missing", scripts_root=scripts_root)
    if _sha256(binary) != digest:
        raise PlasmaError(ErrorCode.CONFIG_INVALID,
                          "selected OpenOCD binary does not match its selection digest",
                          context={"binary": str(binary)})
    version, architecture = None, None
    try:
        manifest = json.loads((root / UNIFIED_MANIFEST_NAME).read_text(encoding="utf-8"))
        if isinstance(manifest, dict) and manifest.get("schema_version") == 3:
            version, architecture = manifest.get("upstream_version"), manifest.get("target_arch")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        pass
    return {"engine_id": root.name, "binary": str(binary), "scripts_root": str(scripts_root),
            "binary_sha256": digest, "openocd_version": version, "architecture": architecture,
            "adapter_driver": selection.get("adapter_driver"),
            "driver_abi": selection.get("driver_abi")}


async def execute_openocd_control_plane(
    body: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    selection_path: Path = ENGINE_SELECTION,
    engine_base: Path = ENGINE_BASE,
) -> dict[str, Any]:
    """Run one safe, ephemeral OpenOCD control-plane probe on the PPU PS.

    The Browser cannot select a Tcl command. The diagnostic runs the engine
    selected for the Site Worker, always with the worker's fixed dummy-adapter
    (`noinit`) startup and the safe Tcl `version` probe.
    This proves process/RPC/routing behavior only; it never touches SWD/JTAG,
    PL, target power/reset, target detection, or flash.
    """

    site_id, timeout_ms = _request(body)
    _validate_site(snapshot, site_id)
    runtime = _selected_engine(selection_path, engine_base)

    timeout_s = timeout_ms / 1000.0
    worker = OpenOCDWorker(
        site_id=site_id,
        executable=runtime["binary"],
        scripts_root=runtime["scripts_root"],
        startup_timeout_s=min(timeout_s, 5.0),
        command_timeout_s=timeout_s,
        stop_timeout_s=min(timeout_s, 2.0),
    )

    started_at = time.monotonic()
    generation = 0
    version = ""
    stopped = False
    try:
        status = await worker.start()
        generation = status.generation
        version = (await worker.command("version", timeout_s=timeout_s)).strip()
        if not version:
            raise PlasmaError(
                ErrorCode.INTERFACE_FAILURE,
                "OpenOCD Tcl RPC version probe returned an empty response",
                recoverable=True,
            )
    finally:
        await worker.stop()
        stopped = not worker.status().running

    latency_ms = round((time.monotonic() - started_at) * 1000, 3)
    if not stopped:
        raise PlasmaError(
            ErrorCode.INTERFACE_FAILURE,
            "OpenOCD diagnostic worker did not stop cleanly",
            recoverable=True,
            context={"site_id": site_id},
        )

    return {
        "ok": True,
        "result": "PASS",
        "site_id": site_id,
        "openocd_version": runtime["openocd_version"],
        "openocd_version_banner": version,
        "engine_id": runtime["engine_id"],
        "binary_sha256": runtime["binary_sha256"],
        "adapter_driver": runtime["adapter_driver"],
        "driver_abi": runtime["driver_abi"],
        "process_state": "stopped",
        "probe_process_state": "running",
        "tcl_rpc_state": "pass",
        "rpc_scope": "loopback",
        "architecture": runtime["architecture"],
        "host_architecture": platform.machine().lower(),
        "worker_generation": generation,
        "latency_ms": latency_ms,
        "execution_capability": EXECUTION_CAPABILITY,
        "hardware_runtime_ready": False,
        "not_claimed": [
            "SWD/JTAG",
            "FPGA PL",
            "target power/reset",
            "target detection",
            "flash programming",
            "real IC",
        ],
    }
