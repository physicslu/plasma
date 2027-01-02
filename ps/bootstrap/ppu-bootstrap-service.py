#!/usr/bin/env python3
"""Authenticated PPU Bootstrap service for Console-managed runtime deployment.

The service is intentionally independent from Plasma Server/Gateway. Read-only
health/status remain available when the product runtime is absent or broken.
All mutation endpoints require mutual request authentication
(``ppu_bootstrap_request_auth.py``) under the CURRENT controller credential of
``ppu_controller.py`` (LOM-P2A-2 local enrollment: PS-GPIO button, Engineering
CLI or SD rescue ticket); the credential itself never crosses the wire. The
same process serves the Gateway controller admission socket (G13). Release transport is chunked and bounded so the Manager
never needs a single multi-hundred-megabyte request.

Request/response MACs give integrity and mutual credential proof but NOT
confidentiality; plain HTTP remains acceptable only on the explicitly
controlled lab/private commissioning link. Production transport
confidentiality and publisher authenticity are not claimed by this service. Durable deployment API
state fails closed after a service restart so an interrupted deployment cannot
be silently overwritten by a later request.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import errno
import functools
import hashlib
import hmac
import http.client
import importlib.util
import ipaddress
import json
import marshal
import math
import os
import re
import socketserver
import stat
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import CodeType, ModuleType
from typing import Any, Callable, Mapping, Sequence

if sys.platform == "win32":
    from plasma_core import windows_state as fcntl
    _open = fcntl.open_private
    _replace = fcntl.replace
else:
    import fcntl
    def _open(*args, **kwargs):
        return os.open(*args, **kwargs)

    def _replace(*args, **kwargs):
        return os.replace(*args, **kwargs)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)

from urllib.parse import urlparse

API_VERSION = "1"
# D01-1: explicit interface contract versions a Manager checks on /v1/status
# (release decoupling: compatibility is a contract version, never a git SHA).
INTERFACE_CONTRACTS = {
    "bootstrap_api": int(API_VERSION),
    "job_fpga_resolution": 1,
    "runtime_deploy_authorization": 1,
    "upload_reuse": 1,
}
DEFAULT_PORT = 18081
# Package target platform of the built-in Mock PPU (plasma_server.mock_ppu).
MOCK_PLATFORM = "mock"
MAX_JSON_BODY = 2 * 1024 * 1024
MAX_CHUNK_BYTES = 1024 * 1024
MAX_UPLOAD_BYTES = 512 * 1024 * 1024
UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{32}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
DEPLOYMENT_API_IN_FLIGHT_STATES = {"queued", "running"}
# ``reconciled``: a ``coordinator_result_unreconciled`` Runtime transaction closed by
# the explicit P0 reconciliation; the original error stays in the record.
# ``fpga_planned``: an ADR-0004 Job FPGA ``switch`` plan awaiting its owner
# ``bundle.activate-fpga-load`` authorization (like B2 ``admitted`` for B3).
DEPLOYMENT_API_TERMINAL_STATES = {"succeeded", "admitted", "failed", "recovery_required",
                                  "reconciled", "fpga_planned"}
# Bound of the wait for a worker that already published its terminal record.
DEPLOYMENT_FINISH_WAIT_S = 2.0
COORDINATOR_SAFE_RESTART_STATES = {
    "runtime_active", "package_active",
    "bundle_installed", "asset_set_active", "rolled_back", "verify_failed",
    "fpga_loaded", "fpga_load_denied", "fpga_identity_failed",
}
# Coordinator B3 terminal states that are a *known* failure, not uncertainty.
B3_KNOWN_FAILURE_STATES = {"verify_failed", "fpga_load_denied", "fpga_identity_failed"}
MAX_COORDINATOR_JOURNAL_BYTES = 1024 * 1024
# A B2 admission is a short-lived, device-clock transaction. B3 must name the
# CURRENT admission and start within this window; otherwise re-run B2.
B2_ADMISSION_TTL_S = 3600
FPGA_RESOLVE_KIND = "fpga-resolve"
FPGA_PLAN_TIMEOUT_S = 120  # as the ``resolve-fpga`` plan subprocess below
FPGA_RESOLVE_OPERATIONS = ("erase", "program", "verify", "read")
# Coordinator ``fpga-resolve`` terminal states that are a *known* failure.
FPGA_RESOLVE_KNOWN_FAILURE_STATES = {"fpga_load_denied", "fpga_identity_failed"}


class DeploymentNotExecuted(RuntimeError):
    """The kit tool refused the kit during verification (exit 3).

    Only a claim: the worker accepts it as ``failed`` after it re-proves the
    Coordinator journal and the current release are byte/target identical.
    """

    storage: dict[str, Any] | None = None  # when the disk was the reason


KIT_PREINSTALL_REFUSED_EXIT = 3
KIT_PREINSTALL_REFUSED_CODE = "kit_preinstall_refused"
B3_NOT_STARTED_CODE = "b3_install_not_started"


class BootstrapServiceError(RuntimeError):
    detail: Mapping[str, Any] = {}


class StorageRefused(BootstrapServiceError):
    """Too little, unreadable or failing storage; ``detail`` goes into the answer."""

    def __init__(self, refusal: Mapping[str, Any]) -> None:
        super().__init__(_storage_policy().storage_message(refusal))
        self.detail = dict(refusal)


# The Runtime's fixed control socket; the B3 Deployment Engine defaults to it.
RUNTIME_CONTROL_SOCKET = Path("/run/plasma-server/control.sock")


@dataclass(frozen=True)
class ServicePaths:
    product_root: Path = Path("/opt/plasma")
    state_root: Path = Path("/var/lib/plasma-bootstrap")
    machine_id_path: Path = Path("/etc/machine-id")
    bootstrap_script: Path = Path("/opt/plasma/bootstrap/ppu-bootstrap.py")
    kit_tool: Path = Path("/opt/plasma/bootstrap/ppu-bootstrap-kit.py")
    package_target_file: Path = Path("/etc/plasma/ppu-package-target.json")
    # Root-provisioned lab installation capability, independent of any
    # Bundle name, file SHA or test fixture; NEVER writable via HTTP.
    bundle_install_policy: Path = Path("/opt/plasma/bootstrap/ppu-bundle-install-policy.json")
    deployment_engine_script: Path = Path("/opt/plasma/bootstrap/ppu-bootstrap-deployment.py")
    z2_installer_script: Path = Path("/opt/plasma/bootstrap/ppu-z2-installer.py")
    # LOM-P2A-2 controller authority and its read-only safety observation.
    button_profile: Path = Path("/etc/plasma/ppu-enrollment-button.json")
    admission_socket: Path = Path("/run/plasma-bootstrap/controller-admission.sock")
    seal_dir: Path = Path("/run/plasma-z2-swd05/seals")
    runtime_control_socket: Path = RUNTIME_CONTROL_SOCKET
    mock_windows_instance: str | None = None
    reload_fence: Path = Path("/run/lock/plasma-mmio.lock")
    site_recovery_script: Path = Path("/opt/plasma/bootstrap/ppu_site_recovery.py")
    # The Runtime Gateway port observed by the P0 reconciliation (read-only).
    gateway_port: int = 18080

    @property
    def uploads_root(self) -> Path:
        return self.state_root / "uploads"

    @property
    def deployment_record(self) -> Path:
        return self.state_root / "deployment-api.json"

    @property
    def coordinator_journal(self) -> Path:
        return self.state_root / "deployment.json"

    @property
    def coordinator_lock(self) -> Path:
        # The SAME flock the Coordinator holds for every transaction.
        return self.state_root / "deployment.lock"

    @property
    def reconciliation_root(self) -> Path:
        return self.state_root / "deployment-reconciliations"

    # Bootstrap restart after a Runtime deployment (Gate 1 #1582); the same
    # names as DeploymentPaths in ppu-bootstrap-deployment.py.
    @property
    def restart_fence(self) -> Path:
        return self.state_root / "bootstrap-restart.lock"

    @property
    def restart_receipt(self) -> Path:
        return self.state_root / "bootstrap-restart-receipt.json"

    @property
    def operation_state(self) -> Path:
        return _operation_module().operation_state_path(self.state_root)


@dataclass(frozen=True)
class UploadPaths:
    meta: Path
    partial: Path
    committed: Path
    sidecar: Path


class BootstrapRestartInProgress(Exception):
    """The restart guard holds the fence: no new Bootstrap mutation is admitted."""


def _restart_fence_shared(paths: ServicePaths) -> int | None:
    """Hold the restart fence shared (non-blocking) for one mutation or worker.

    The restart guard takes it exclusive before restarting this service, so
    no request or deployment worker can be admitted between its check and
    the restart. Returns the fd to release, or None when the fence cannot be
    opened at all (the guard then cannot take it either).
    """
    try:
        paths.state_root.mkdir(parents=True, exist_ok=True)
        fd = _open(paths.restart_fence, os.O_RDWR | os.O_CREAT | _CLOEXEC, 0o600)
    except OSError as exc:
        sys.stderr.write(f"plasma-bootstrap restart fence unavailable: {exc}\n")
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise BootstrapRestartInProgress() from None
    return fd


def _release_restart_fence(fd: int | None) -> None:
    if fd is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _restart_receipt(paths: ServicePaths) -> dict[str, Any] | None:
    try:
        receipt = json.loads(paths.restart_receipt.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"state": "failed", "reason": "RECEIPT_UNREADABLE"}
    return receipt if isinstance(receipt, dict) else {"state": "failed",
                                                       "reason": "RECEIPT_UNREADABLE"}


def _record_running_code(paths: ServicePaths) -> None:
    """Evidence of the code this process loaded; never blocks startup."""
    try:
        engine = _load_script(Path(__file__).with_name("ppu-bootstrap-deployment.py"),
                              "plasma_ppu_running_code_engine")
        engine.write_running_code(paths.state_root, Path(__file__).resolve().parent,
                                  pid=os.getpid())
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"plasma-bootstrap running-code evidence unavailable: {exc}\n")


# A shared Mock Bootstrap hosts several distinct device instances. Dynamic
# script imports must not expose a partially initialized module to peers.
_SCRIPT_LOAD_LOCK = threading.RLock()


def _load_script(path: Path, module_name: str) -> ModuleType:
    with _SCRIPT_LOAD_LOCK:
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise BootstrapServiceError(f"cannot load bootstrap module: {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        if path.name == ENGINE_SCRIPT_NAME:
            exec(_engine_code(path)[1], module.__dict__)  # never a bytecode file
        else:
            spec.loader.exec_module(module)
        return module


ENGINE_SCRIPT_NAME = "ppu-bootstrap-deployment.py"
_ENGINE_CODE: dict[str, tuple[str, CodeType, str]] = {}


def _engine_code(script: Path) -> tuple[str, CodeType, str]:
    """(source SHA-256, code, the same code as text for a new process).

    Compiled in this process from the source read now, and kept in memory only:
    there is no file whose owner, mode or content would have to be trusted.
    Takes no lock, so a hanging plan can never hold up an Engine start.
    """
    source = script.read_bytes()
    digest = hashlib.sha256(source).hexdigest()
    known = _ENGINE_CODE.get(str(script))
    if known is None or known[0] != digest:
        code = compile(source, str(script), "exec", dont_inherit=True)
        known = (digest, code, base64.b64encode(marshal.dumps(code)).decode("ascii"))
        _ENGINE_CODE[str(script)] = known
    return known


def _atomic_json(path: Path, payload: Mapping[str, Any], mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".new")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(payload, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.chmod(mode)
    _replace(temporary, path)
    if sys.platform == "win32":
        return  # the native replacement is write-through
    try:
        directory_fd = _open(path.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BootstrapServiceError(f"cannot read bootstrap state {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise BootstrapServiceError(f"bootstrap state must be a JSON object: {path}")
    return payload


def _read_private_json(path: Path) -> dict[str, Any]:
    if sys.platform == "win32":
        # Use the very handle whose DACL/reparse status was checked. Reopening
        # the path via Path.read_text loses that binding and uses CRT sharing
        # rather than the native reader's explicit FILE_SHARE_DELETE policy.
        try:
            fd = _open(path, os.O_RDONLY | _NOFOLLOW | _CLOEXEC)
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                if not _private_regular_file(stream.fileno()):
                    raise BootstrapServiceError("bootstrap state is not a private regular file")
                payload = json.load(stream)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BootstrapServiceError(f"cannot read bootstrap state {path}: {exc}") from exc
        if not isinstance(payload, dict):
            raise BootstrapServiceError(f"bootstrap state must be a JSON object: {path}")
        return payload
    try:
        metadata = path.stat()
    except OSError as exc:
        raise BootstrapServiceError(f"cannot stat bootstrap state {path}: {exc}") from exc
    if metadata.st_mode & 0o077:
        raise BootstrapServiceError(f"bootstrap state permissions are too broad: {path}")
    return _read_json(path)


def _private_regular_file(fd: int) -> bool:
    """Only for descriptors from _open; it already validates the Windows DACL."""
    mode = os.fstat(fd).st_mode
    return stat.S_ISREG(mode) and (sys.platform == "win32" or not mode & 0o077)


def _deployment_api_record(paths: ServicePaths) -> dict[str, Any] | None:
    if not paths.deployment_record.exists():
        return None
    record = _read_private_json(paths.deployment_record)
    if record.get("schema_version") != 1:
        raise BootstrapServiceError("deployment API state schema is unsupported")
    transaction_id = record.get("transaction_id")
    upload_id = record.get("upload_id")
    state = record.get("state")
    if not isinstance(transaction_id, str) or not transaction_id:
        raise BootstrapServiceError("deployment API transaction_id is invalid")
    if (upload_id is not None if record.get("kind") == FPGA_RESOLVE_KIND
            else not isinstance(upload_id, str) or not UPLOAD_ID_RE.fullmatch(upload_id)):
        raise BootstrapServiceError("deployment API upload_id is invalid")
    if state not in DEPLOYMENT_API_IN_FLIGHT_STATES | DEPLOYMENT_API_TERMINAL_STATES:
        raise BootstrapServiceError(f"deployment API state is invalid: {state!r}")
    return record


def _runtime_deployment_state(paths: ServicePaths, runtime: Mapping[str, Any],
                              api_record: dict[str, Any] | None) -> dict[str, Any] | None:
    """Read the latest Runtime completion from existing durable evidence.

    The API record is retained verbatim as transaction history. A later local
    Coordinator transaction may supersede its *completion view*, never an
    unresolved API transaction or a recovery condition.
    """
    if api_record is not None and api_record["state"] in DEPLOYMENT_API_IN_FLIGHT_STATES | {"recovery_required"}:
        return {"schema": "plasma.ppu.runtime-deployment-state.v1",
                "state": api_record["state"], "source": "api",
                "api_transaction_id": api_record["transaction_id"]}
    journal = _read_coordinator_journal(paths)
    if journal is None or (journal.get("kind") != "ppu-runtime"
                           and journal.get("state") in COORDINATOR_SAFE_RESTART_STATES):
        # The built-in Mock PPU starts an Engineering runtime directly; it has
        # no physical Runtime deployment transaction to certify. Its Bundle
        # activation can write a Coordinator journal, but that is a separate
        # admission contract. Preserve unresolved API transactions above.
        try:
            if _trusted_package_target(paths).get("platform") == MOCK_PLATFORM:
                return None
        except (BootstrapServiceError, OSError, ValueError):
            pass
    if runtime.get("state") != "runtime_absent":
        try:
            fd = _open(paths.coordinator_lock, os.O_RDONLY | _NOFOLLOW | _CLOEXEC)
        except OSError:
            return {"schema": "plasma.ppu.runtime-deployment-state.v1",
                    "state": "outcome_unknown", "source": "unverified"}
        try:
            if not _private_regular_file(fd):
                return {"schema": "plasma.ppu.runtime-deployment-state.v1",
                        "state": "outcome_unknown", "source": "unverified"}
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"schema": "plasma.ppu.runtime-deployment-state.v1",
                        "state": "running", "source": "coordinator"}
            # A non-blocking observation only; the Coordinator and
            # Programming admission retain their own ownership locks.
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    if journal is not None and journal.get("kind") not in {
            "ppu-runtime", "bundle", "fpga-resolve", "asset-set", "host-only-package"}:
        return {"schema": "plasma.ppu.runtime-deployment-state.v1",
                "state": "outcome_unknown", "source": "unverified"}
    if journal is None and runtime.get("state") != "runtime_absent":
        return {"schema": "plasma.ppu.runtime-deployment-state.v1",
                "state": "outcome_unknown", "source": "unverified"}
    if journal is not None and journal.get("state") not in COORDINATOR_SAFE_RESTART_STATES:
        return {"schema": "plasma.ppu.runtime-deployment-state.v1",
                "state": "recovery_required" if journal.get("state") == "recovery_required" else "running",
                "source": "coordinator", "coordinator_transaction_id": journal["transaction_id"]}
    if runtime.get("state") == "runtime_absent" and (journal is None or (
            isinstance(api_record, dict) and api_record.get("state") == "failed"
            and _coordinator_safe_failure(paths, api_record["transaction_id"], None) is not None)):
        return None
    view: dict[str, Any] = {"schema": "plasma.ppu.runtime-deployment-state.v1",
                            "state": "outcome_unknown", "source": "unverified"}
    try:
        product = paths.product_root
        release_id = runtime.get("release_id")
        if runtime.get("state") != "runtime_active" or not isinstance(release_id, str):
            return view
        release = (product / "current").resolve(strict=True)
        if release.name != release_id or not release.is_dir():
            return view
        install = _read_json(product / "install/last-install.json")
        identity = _read_json(product / "bootstrap/control-plane.json")
        receipt = _restart_receipt(paths)
        if not all(isinstance(item, dict) for item in (install, identity, receipt)):
            return view
        tx = identity.get("transaction_id")
        artifact = identity.get("release_archive_sha256")
        manifest_sha = identity.get("control_plane_manifest_sha256")
        if (identity.get("schema") != "plasma.ppu.control-plane-identity.v1"
                or not isinstance(tx, str) or not tx
                or not isinstance(artifact, str) or re.fullmatch(r"[0-9a-f]{64}", artifact) is None
                or not isinstance(manifest_sha, str) or re.fullmatch(r"[0-9a-f]{64}", manifest_sha) is None
                or identity.get("release_id") != release_id
                or identity.get("release_git_sha") != runtime.get("git_sha")
                or install.get("result") != "PASS" or install.get("release_id") != release_id
                or install.get("archive_sha256") != artifact
                or install.get("release_root") != str(release)):
            return view
        manifest_path = release / "runtime/control-plane/control-plane-manifest.json"
        if manifest_path.is_symlink() or _sha256(manifest_path) != manifest_sha:
            return view
        manifest = _read_json(manifest_path)
        files = manifest.get("files") if isinstance(manifest, dict) else None
        engine = _cached_script(Path(__file__).with_name("ppu-bootstrap-deployment.py"),
                                "plasma_ppu_completion_identity")
        installed = engine.resident_code_identity(product / "bootstrap")
        if (not isinstance(files, dict) or not files
                or any(not isinstance(name, str) or name.startswith("/") or ".." in Path(name).parts
                       or not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                       or (product / "bootstrap" / name).is_symlink()
                       or (installed[name] if name in installed
                           else _sha256(product / "bootstrap" / name)) != digest
                       for name, digest in files.items())):
            return view
        if (receipt.get("coordinator_transaction_id") != tx
                or receipt.get("release_id") != release_id
                or receipt.get("control_plane_manifest_sha256") != manifest_sha):
            return view
        api_tx = receipt.get("api_transaction_id")
        # The failed candidate must not erase the installed Runtime's proof.
        # Retain one pre-submission completion snapshot in the API journal,
        # and verify the current install, manifest and resident code again.
        prior = api_record.get("previous_runtime") if isinstance(api_record, dict) else None
        previous_verified = (isinstance(prior, dict) and api_record.get("state") == "failed"
            and prior.get("schema") == view["schema"] and prior.get("state") == "succeeded"
            and prior.get("source") == ("api" if api_tx is not None else "local")
            and prior.get("api_transaction_id") == api_tx
            and prior.get("coordinator_transaction_id") == tx
            and prior.get("release_id") == release_id and prior.get("artifact_sha256") == artifact
            and prior.get("bootstrap_restart") == receipt)
        terminal = (_coordinator_safe_failure(paths, api_record["transaction_id"], tx)
                    if previous_verified else None)
        failed_result = api_record.get("result") if isinstance(api_record, dict) else None
        bound_failure = (terminal is not None and isinstance(journal, dict)
            and journal.get("transaction_id") == terminal["coordinator_transaction_id"]
            and isinstance(failed_result, dict) and failed_result.get("coordinator_receipt") == terminal)
        unchanged_refusal = (previous_verified and api_record.get("error_code") == KIT_PREINSTALL_REFUSED_CODE
            and isinstance(api_record.get("previous_coordinator_sha256"), str)
            and _file_sha256(paths.coordinator_journal) == api_record["previous_coordinator_sha256"])
        retained_runtime = bound_failure or unchanged_refusal
        if journal is not None and journal.get("kind") == "ppu-runtime" and not retained_runtime and (
                journal.get("transaction_id") != tx or journal.get("state") != "runtime_active"
                or journal.get("release_id") != release_id
                or journal.get("artifact_sha256") != artifact):
            return view
        if api_tx is not None:
            if (not isinstance(api_tx, str) or not UPLOAD_ID_RE.fullmatch(api_tx)
                    or receipt.get("mode") != "http"
                    or (journal.get("kind") == "ppu-runtime" and not retained_runtime
                        and journal.get("api_transaction_id") != api_tx)
                    or not isinstance(api_record, dict)):
                return view
            result = api_record.get("result")
            if api_record.get("transaction_id") == api_tx:
                if api_record.get("state") == "reconciled":
                    # Recovery has its own durable, exact-transaction proof.
                    # It never fabricates a successful runner result.
                    if not _runtime_reconciliation_verified(
                            paths, api_record, api_tx, tx, release_id, artifact):
                        return view
                else:
                    coordinator_receipt = result.get("coordinator_receipt") if isinstance(result, dict) else None
                    install_result = result.get("install_evidence") if isinstance(result, dict) else None
                    if (api_record.get("state") != "succeeded"
                            or not isinstance(coordinator_receipt, dict)
                            or coordinator_receipt.get("api_transaction_id") != api_tx
                            or coordinator_receipt.get("coordinator_transaction_id") != tx
                            or result.get("result") != "PASS" or result.get("kit_release_id") != release_id
                            or not isinstance(install_result, dict)
                            or install_result.get("archive_sha256") != artifact):
                        return view
            elif not (retained_runtime or
                # The API slot is shared with B2/B3 and FPGA resolution. A
                # different, explicitly identified non-Runtime transaction
                # does not invalidate the installed Runtime's own proof.
                (api_record.get("state") == "admitted" and isinstance(result, dict)
                 and result.get("stage") == "package_admission_only")
                or (api_record.get("mode") in ("stage_only", "activate")
                    and type(api_record.get("fpga_load")) is bool
                    and api_record.get("state") in {"succeeded", "failed"})
                or (api_record.get("kind") == FPGA_RESOLVE_KIND
                    and api_record.get("state") in {"fpga_planned", "succeeded", "failed"})
            ):
                return view
        elif receipt.get("mode") != "local":
            return view
        if receipt.get("state") not in {"not_required", "restarted"}:
            view["state"] = ("running" if receipt.get("state") == "scheduled"
                             else "recovery_required")
            return view
        running = _read_json(paths.state_root / "bootstrap-running-code.json")
        if (not isinstance(running, dict) or running.get("pid") != os.getpid()
                or running.get("resident") != installed):
            return view
        return {"schema": "plasma.ppu.runtime-deployment-state.v1", "state": "succeeded",
                "source": "api" if api_tx is not None else "local",
                "api_transaction_id": api_tx, "coordinator_transaction_id": tx,
                "release_id": release_id, "artifact_sha256": artifact,
                "bootstrap_restart": receipt}
    except (OSError, ValueError, BootstrapServiceError, KeyError, TypeError):
        return view


def _runtime_reconciliation_verified(paths: ServicePaths, record: Mapping[str, Any],
                                     api_tx: str, tx: str, release_id: str,
                                     artifact: str) -> bool:
    """Consume the existing sealed reconciliation proof, not a new receipt."""
    reconciliation = record.get("reconciliation")
    if not isinstance(reconciliation, dict):
        return False
    evidence_path = paths.reconciliation_root / f"{api_tx}.json"
    if (reconciliation.get("schema") != RECONCILE_SCHEMA
            or reconciliation.get("decision") != "CONFIRMED_EXECUTED_VERIFIED"
            or reconciliation.get("coordinator_transaction_id") != tx
            or reconciliation.get("release_id") != release_id
            or reconciliation.get("evidence_record") != f"{paths.reconciliation_root.name}/{api_tx}.json"
            or evidence_path.is_symlink()
            or not isinstance(reconciliation.get("evidence_record_sha256"), str)
            or _file_sha256(evidence_path) != reconciliation["evidence_record_sha256"]):
        return False
    evidence = _read_private_json(evidence_path)
    coordinator = evidence.get("coordinator")
    original = evidence.get("original_api_record")
    return (
        evidence.get("schema") == RECONCILE_SCHEMA
        and evidence.get("decision") == "CONFIRMED_EXECUTED_VERIFIED"
        and evidence.get("api_transaction_id") == api_tx
        and isinstance(original, dict)
        and original.get("transaction_id") == api_tx
        and original.get("state") == "recovery_required"
        and original.get("error_code") == RECONCILE_ERROR_CODE
        and isinstance(coordinator, dict)
        and coordinator.get("api_transaction_id") == api_tx
        and coordinator.get("transaction_id") == tx
        and coordinator.get("kind") == "ppu-runtime"
        and coordinator.get("state") == "runtime_active"
        and coordinator.get("release_id") == release_id
        and coordinator.get("artifact_sha256") == artifact
    )


def _read_coordinator_journal(paths: ServicePaths) -> dict[str, Any] | None:
    """Bounded, non-following read of the existing Coordinator's private journal."""
    path = paths.coordinator_journal
    try:
        fd = _open(path, os.O_RDONLY | _NOFOLLOW | _CLOEXEC)
    except FileNotFoundError:
        return None  # First deployment: the Coordinator has no journal yet.
    except OSError as exc:
        raise BootstrapServiceError("deployment Coordinator journal is unavailable") from exc
    try:
        with os.fdopen(fd, "rb") as stream:
            if not _private_regular_file(stream.fileno()):
                raise BootstrapServiceError("deployment Coordinator journal is not a private regular file")
            try:
                raw = stream.read(MAX_COORDINATOR_JOURNAL_BYTES + 1)
                if len(raw) > MAX_COORDINATOR_JOURNAL_BYTES:
                    raise BootstrapServiceError("deployment Coordinator journal is oversized")
                record = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise BootstrapServiceError("deployment Coordinator journal is unreadable") from exc
    except OSError as exc:
        raise BootstrapServiceError("deployment Coordinator journal is unreadable") from exc
    if (
        not isinstance(record, dict)
        or type(record.get("schema_version")) is not int
        or record["schema_version"] != 1
        or not isinstance(record.get("transaction_id"), str)
        or not record["transaction_id"]
        or type(record.get("sequence")) is not int
        or record["sequence"] < 1
    ):
        raise BootstrapServiceError("deployment Coordinator journal identity is invalid")
    return record


def _admit_coordinator_journal(paths: ServicePaths) -> dict[str, Any] | None:
    """Fail closed before queueing when the *shared* Coordinator is unsafe.

    This is a read-only early rejection, not an API/Coordinator transaction-ID
    reconciliation or a replacement for the Coordinator's exclusive flock.
    The Coordinator independently rechecks the journal under its own lock.
    """
    record = _read_coordinator_journal(paths)
    if record is None:
        return None
    if (
        not isinstance(record.get("state"), str)
        or record["state"] not in COORDINATOR_SAFE_RESTART_STATES
    ):
        raise BootstrapServiceError(
            "previous Coordinator deployment is active, unknown or requires recovery"
        )
    return record


def _reconcile_runtime_result(
    paths: ServicePaths,
    *,
    api_transaction_id: str,
    previous_coordinator_id: str | None,
    runner_result: Mapping[str, Any],
) -> dict[str, str]:
    """Bind an API result to the exact Coordinator transaction under its journal.

    The API ID is written by the existing Coordinator while holding its flock.
    It is only a correlation field, never a Master/Root authorization token.
    """
    if not isinstance(api_transaction_id, str) or not UPLOAD_ID_RE.fullmatch(api_transaction_id):
        raise BootstrapServiceError("deployment API transaction identity is invalid")
    if not isinstance(runner_result, Mapping) or runner_result.get("result") != "PASS":
        raise BootstrapServiceError("deployment runner did not prove success")
    expected_release = runner_result.get("kit_release_id")
    if not isinstance(expected_release, str) or not expected_release:
        raise BootstrapServiceError("deployment runner release identity is missing")
    journal = _read_coordinator_journal(paths)
    if journal is None:
        raise BootstrapServiceError("deployment Coordinator receipt is missing")
    if (
        journal.get("state") != "runtime_active"
        or journal.get("kind") != "ppu-runtime"
        or journal.get("api_transaction_id") != api_transaction_id
        or not isinstance(journal.get("release_id"), str)
        or journal["release_id"] != expected_release
        or journal["transaction_id"] == previous_coordinator_id
    ):
        raise BootstrapServiceError("deployment API and Coordinator result are not reconciled")
    return {
        "api_transaction_id": api_transaction_id,
        "coordinator_transaction_id": journal["transaction_id"],
        "coordinator_release_id": journal["release_id"],
        "coordinator_state": journal["state"],
    }


_SCRIPT_CACHE: dict[str, tuple[tuple[int, int, int], ModuleType]] = {}


def _cached_script(path: Path, module_name: str) -> ModuleType:
    """Reuse a loaded read-only helper until its file changes (inventory polls)."""
    info = path.stat()
    key = (info.st_ino, info.st_size, info.st_mtime_ns)
    cached = _SCRIPT_CACHE.get(module_name)
    if cached is None or cached[0] != key:
        cached = (key, _load_script(path, module_name))
        _SCRIPT_CACHE[module_name] = cached
    return cached[1]


def _read_only_coordinator(paths: ServicePaths) -> Any:
    """The one Coordinator in this process, for read-only questions only."""
    deployment = _cached_script(paths.deployment_engine_script
                                if paths.deployment_engine_script.is_file()
                                else Path(__file__).with_name("ppu-bootstrap-deployment.py"),
                                "plasma_ppu_inventory_engine")
    return deployment.DeploymentCoordinator(
        paths=deployment.DeploymentPaths(
            product_root=paths.product_root, bootstrap_state_root=paths.state_root,
            config_root=paths.package_target_file.parent),
        installer=_cached_script(
            paths.z2_installer_script if paths.z2_installer_script.is_file()
            else Path(__file__).with_name("ppu-z2-installer.py"), "plasma_ppu_inventory_installer"),
    )


def _platform_inventory(paths: ServicePaths, target: Mapping[str, Any] | None,
                        hardware_revision: str | None) -> dict[str, Any]:
    """Read-only inventory from the one Coordinator; never a second registry."""
    try:
        return _read_only_coordinator(paths).platform_inventory(
            target=target, hardware_revision=hardware_revision)
    except Exception as exc:  # inventory is observation; status itself stays served
        return {"schema": "plasma.ppu.platform-inventory.v1", "state": "UNAVAILABLE",
                "detail": f"{type(exc).__name__}: {str(exc)[:200]}"}


COORDINATOR_SAFE_FAILURE_STATES = frozenset({"verify_failed", "rolled_back"})


def _coordinator_safe_failure(
    paths: ServicePaths, api_transaction_id: str, previous_coordinator_id: str | None,
) -> dict[str, str] | None:
    """A failed runner is a terminal failure only when the Coordinator journal,
    written under its flock, binds this API transaction to a terminal state that
    left the previous Runtime consistent. Anything else stays unreconciled."""
    try:
        journal = _read_coordinator_journal(paths)
    except BootstrapServiceError:
        return None
    if (
        journal is None
        or journal.get("kind") != "ppu-runtime"
        or journal.get("module") == "os-provisioning"
        or journal.get("api_transaction_id") != api_transaction_id
        or journal.get("transaction_id") == previous_coordinator_id
        or journal.get("state") not in COORDINATOR_SAFE_FAILURE_STATES
        or not isinstance(journal.get("error_code"), str)
    ):
        return None
    return {
        "api_transaction_id": api_transaction_id,
        "coordinator_transaction_id": journal["transaction_id"],
        "coordinator_state": journal["state"],
        "error_code": journal["error_code"],
    }


def _settle_activated_bundle(paths: ServicePaths, record: dict[str, Any] | None,
                             refused: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Publish the API record a pointer-only Bundle activation never got to write.

    The Coordinator commits ``asset_set_active`` before this record becomes
    terminal; losing the Bootstrap in between left a successful activation
    unresolved for good. Nothing is executed again: under the Coordinator lock
    its journal must name this very API transaction and the Active Set must
    verify as the owner-authorized archive. An FPGA load is never settled here.
    The caller has no live deployment worker. ``refused`` is the monitor's
    memory between retries: one line per reason, and a Set whose content was
    refused is not hashed again until one of its files changes.
    """
    refused = {} if refused is None else refused
    if (record is None or record["state"] not in DEPLOYMENT_API_IN_FLIGHT_STATES | {"recovery_required"}
            or _record_kind(record) != "bundle" or record.get("mode") != "activate"
            or record.get("fpga_load") is not False):
        return None
    try:
        digest = record["owner_authorization"]["subject_sha256"]
        fd = _open(paths.coordinator_lock, os.O_RDWR | os.O_CREAT | _NOFOLLOW | _CLOEXEC, 0o600)
        with os.fdopen(fd, "rb") as lock_stream:
            if not _private_regular_file(lock_stream.fileno()):
                return None
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            journal = _read_coordinator_journal(paths)
            if journal is None or journal.get("asset_activation_fpga") is not False:
                return None
            evidence = {"result": "PASS", "mode": "activate", "stage": "bundle_install_and_activate",
                        "ready": False, "archive_sha256": digest,
                        "active_asset_set": {"asset_set_sha256": digest},
                        "transaction": {"transaction_id": journal["transaction_id"]}}
            # The journal is a small read; the Set is hashed only if it matches.
            receipt = _reconcile_b3_install_result(
                paths, api_transaction_id=record["transaction_id"], previous_coordinator_id=None,
                runner_result=evidence, fpga_load=False, mode="activate")
            assets = _load_script(Path(__file__).with_name("ppu_asset_set.py"),
                                  "plasma_ppu_settle_asset_set")
            content = (digest, assets._inventory_fingerprint(paths.product_root / "assets"))
            if refused.get("content") == content:
                return None
            try:
                active = assets.read_active(paths.product_root)
                if active["asset_set_sha256"] != digest:
                    raise assets.AssetSetError("ASSET_SET_NOT_THE_AUTHORIZED_ARCHIVE")
            except assets.AssetSetError as exc:
                if not isinstance(exc.__cause__, OSError):   # a read error may pass next time
                    refused["content"] = content
                raise
            evidence["active_asset_set"] = active
            settled = {**record, "state": "succeeded", "updated_at_epoch_s": time.time(),
                       "error_code": None, "error": None,
                       "result": {**evidence, "coordinator_receipt": receipt, "settled_from": {
                           "source": "coordinator_journal", "state": record["state"],
                           "error_code": record.get("error_code"), "error": record.get("error")}}}
            _atomic_json(paths.deployment_record, settled)
            return settled
    except Exception as exc:  # noqa: BLE001 - unproven: the recovery fence stays
        reason = f"{type(exc).__name__}: {str(exc)[:200]}"
        if refused.get("reason") != reason:
            refused["reason"] = reason
            sys.stderr.write(f"plasma-bootstrap activated Bundle not settled: {reason}\n")
        return None


def _settle_load_cut_by_reboot(paths: ServicePaths, record: dict[str, Any] | None,
                               boot_id: str | None) -> dict[str, Any] | None:
    """End a Job-driven FPGA load that another boot started, as failed.

    Its process ended with that Linux and it never changes the Active Set. This
    says nothing about the PL: the next load is admitted by Root only after a
    Golden load of the running boot. A Bundle's own load stays fenced."""
    if (boot_id is None or record is None or _record_kind(record) != FPGA_RESOLVE_KIND
            or record["state"] not in DEPLOYMENT_API_IN_FLIGHT_STATES | {"recovery_required"}
            or type(record.get("boot_id")) is not str or record["boot_id"] == boot_id):
        return None
    ended = {"updated_at_epoch_s": time.time(), "error_code": "fpga_load_cut_by_reboot"}
    try:
        fd = _open(paths.coordinator_lock, os.O_RDWR | os.O_CREAT | _NOFOLLOW | _CLOEXEC, 0o600)
        with os.fdopen(fd, "rb") as lock_stream:
            if not _private_regular_file(lock_stream.fileno()):
                return None
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            journal = _read_coordinator_journal(paths)
            if journal is not None and journal.get("state") not in COORDINATOR_SAFE_RESTART_STATES:
                if (journal.get("kind") != FPGA_RESOLVE_KIND
                        or journal.get("api_transaction_id") != record["transaction_id"]):
                    return None
                _atomic_json(paths.coordinator_journal, {
                    **journal, **ended, "state": "verify_failed", "sequence": journal["sequence"] + 1})
            record.update(ended, state="failed", result=None,
                          error="Linux restarted during the FPGA load; nothing was sent again")
            _atomic_json(paths.deployment_record, record)
            return record
    except (OSError, BootstrapServiceError):
        return None  # not observed under the lock: keep the fence


def _recover_interrupted_api_deployment(paths: ServicePaths,
                                        boot_id: str | None = None) -> dict[str, Any] | None:
    record = _deployment_api_record(paths)
    settled = (_settle_activated_bundle(paths, record)
               or _settle_load_cut_by_reboot(paths, record, boot_id))
    if settled is not None:
        return settled
    if record is not None and record.get("state") in DEPLOYMENT_API_IN_FLIGHT_STATES | {"recovery_required"}:
        journal = _read_coordinator_journal(paths)
        # Recover only an exact, durable Coordinator failure, never a stale
        # or still-owned attempt. The caller has no live deployment worker.
        if record["state"] == "queued" or (isinstance(journal, dict) and journal.get("kind") == "ppu-runtime"):
            try:
                fd = _open(paths.coordinator_lock, os.O_RDWR | os.O_CREAT | _NOFOLLOW | _CLOEXEC, 0o600)
                with os.fdopen(fd, "rb") as lock_stream:
                    if _private_regular_file(lock_stream.fileno()):
                        fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        if (record["state"] == "queued"
                                and "previous_coordinator_sha256" in record
                                and "previous_current_target" in record
                                and _file_sha256(paths.coordinator_journal) == record["previous_coordinator_sha256"]
                                and _current_release_target(paths) == record["previous_current_target"]):
                            _admit_coordinator_journal(paths)
                            record.update(state="failed", updated_at_epoch_s=time.time(),
                                          error_code=KIT_PREINSTALL_REFUSED_CODE,
                                          error="Interrupted before deployment worker started", result=None)
                            _atomic_json(paths.deployment_record, record)
                            return record
                        terminal = _coordinator_safe_failure(paths, record["transaction_id"], None)
                        if terminal is not None:
                            record.update(state="failed", updated_at_epoch_s=time.time(),
                                          error_code=terminal["error_code"],
                                          error=record.get("error") or "Coordinator confirmed terminal failure",
                                          result={"coordinator_receipt": terminal})
                            _atomic_json(paths.deployment_record, record)
                            return record
            except (OSError, BootstrapServiceError):
                pass  # No reliable locked observation: preserve the recovery fence.
        if (journal is not None and journal.get("kind") == "bundle"
                and journal.get("api_transaction_id") == record.get("transaction_id")
                and journal.get("asset_activation_previous") is not None
                and journal.get("asset_activation_fpga") is False
                and journal.get("state") in {"activating", "recovery_required", "rolled_back"}):
            # Resume only the already authorized pointer-only transaction.
            # The sole Coordinator rechecks under its lock and Runtime lease;
            # failed or unavailable recovery leaves the API fenced.
            engine = _load_script(Path(__file__).with_name("ppu-bootstrap-deployment.py"),
                                  "plasma_ppu_api_recovery_engine")
            coordinator = engine.DeploymentCoordinator(
                paths=engine.DeploymentPaths(product_root=paths.product_root,
                                             bootstrap_state_root=paths.state_root),
                installer=object(),
            )
            try:
                with coordinator._deployment_lock(recover_assets=True):
                    recovered = coordinator.journal.read()
                    if recovered.state != "rolled_back":
                        raise BootstrapServiceError("ASSET_SET_RECOVERY_NOT_CONFIRMED")
            except Exception:
                pass  # Existing interrupted-service reconciliation below fences it.
            else:
                record.update(state="failed", updated_at_epoch_s=time.time(),
                              error_code="asset_activation_rolled_back",
                              error="Previous Asset Set restored; activation did not succeed",
                              result=None)
                _atomic_json(paths.deployment_record, record)
                return record
    if record is None or record["state"] not in DEPLOYMENT_API_IN_FLIGHT_STATES:
        return record
    interrupted_state = record["state"]
    record["state"] = "recovery_required"
    record["updated_at_epoch_s"] = time.time()
    record["error_code"] = "interrupted_service_restart"
    record["error"] = (
        "PPU Bootstrap restarted while deployment API transaction was "
        f"{interrupted_state}; explicit recovery is required before another deployment"
    )
    record["result"] = None
    _atomic_json(paths.deployment_record, record)
    return record


def _controller_module() -> ModuleType:
    return _load_script(Path(__file__).with_name("ppu_controller.py"), "plasma_ppu_controller")


def _operation_module() -> ModuleType:
    """The PPU Operation State gate lives in the one Coordinator module, so the
    Bootstrap API and the device-local Coordinator share one implementation."""
    return _cached_script(Path(__file__).with_name("ppu-bootstrap-deployment.py"),
                          "plasma_ppu_operation_state")


def _readiness_module() -> ModuleType:
    """Existing read-only Gateway/G13 readiness (installed beside the Bootstrap;
    ``ps/utilities/install`` in a source checkout)."""
    here = Path(__file__).resolve()
    for path in (here.with_name("ppu_runtime_local_readiness.py"),
                 here.parents[1] / "utilities/install/ppu_runtime_local_readiness.py"):
        if path.is_file():
            return _cached_script(path, "plasma_ppu_runtime_local_readiness")
    raise BootstrapServiceError("runtime local readiness check is not installed")


# DPS-01 Operation State timing. Upload ownership without a running worker
# expires (no PPU-wide permanent DEPLOYMENT); RECOVERY retries POST.
OPERATION_MONITOR_INTERVAL_S = 2.0
DEPLOYMENT_IDLE_EXPIRY_S = 120.0
DEPLOYMENT_MAX_EXPIRY_S = 1800.0
RECOVERY_POST_RETRY_S = 30.0
# BOOTING waits this long for services that are still starting (POST TIMEOUT
# -> RECOVERY); a definite POST failure goes to RECOVERY at once.
BOOTING_TIMEOUT_S = 180.0
POST_STARTING_CHECKS = frozenset({"service_readiness", "runtime_admission"})
POST_SCHEMA = "plasma.ppu.post.v1"


def _post_checker(checks: list[dict[str, Any]]) -> Callable[..., None]:
    def check(name: str, result: str, detail: Any = None, *, required: bool = True) -> None:
        checks.append({"check": name, "result": result, "required": required, "detail": detail})
    return check


def _post_blockers(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [item for item in checks if item["required"] and item["result"] != "PASS"]


class OperationStateRefused(BootstrapServiceError):
    """The PPU Operation State refused the request; nothing was changed."""

    def __init__(self, code: str, detail: Any = None) -> None:
        super().__init__(code)
        self.code, self.detail = code, detail


def _record_kind(record: Mapping[str, Any]) -> str:
    if record.get("kind") == FPGA_RESOLVE_KIND:
        return FPGA_RESOLVE_KIND
    if "mode" in record or "admission_transaction_id" in record:
        return "bundle"
    return "ppu-runtime"


def _supersede_api_record(paths: ServicePaths, record: Mapping[str, Any]) -> dict[str, Any]:
    """Force over an unresolved Runtime API record: the exact record is kept
    verbatim as evidence; it is never cleared, edited or replayed."""
    root = paths.state_root / "deployment-superseded"
    root.mkdir(mode=0o777 if sys.platform == "win32" else 0o700, parents=True, exist_ok=True)
    target = root / f"api-{record['transaction_id']}.json"
    if not target.exists():
        _atomic_json(target, record)
    return {"transaction_id": record["transaction_id"], "state": record["state"],
            "error_code": record.get("error_code"), "evidence": str(target)}


def current_controller_credential(paths: ServicePaths) -> str:
    """The current controller credential (root-private record), or fail closed.

    Used for the Owner Operation Authorization key; request authentication goes
    through ``EnrollmentEngine`` so mode/generation/rollback are enforced.
    """
    controller = _controller_module()
    store = controller.ControllerStore(paths.state_root)
    try:
        record = store.controller()
        high_water = store.ledger()["high_water"]
    except controller.ControllerError as exc:
        raise BootstrapServiceError(exc.code) from exc
    if record is None:
        raise BootstrapServiceError("CONTROLLER_NOT_ENROLLED")
    if record["generation"] < high_water:
        raise BootstrapServiceError("CONTROLLER_STATE_ROLLBACK")
    return record["credential"]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _upload_paths(paths: ServicePaths, upload_id: str) -> UploadPaths:
    if not UPLOAD_ID_RE.fullmatch(upload_id):
        raise BootstrapServiceError("upload_id is invalid")
    root = paths.uploads_root
    committed = root / f"{upload_id}.tar.gz"
    return UploadPaths(
        meta=root / f"{upload_id}.json",
        partial=root / f"{upload_id}.part",
        committed=committed,
        sidecar=Path(str(committed) + ".sha256"),
    )


def _storage_policy() -> ModuleType:
    return _load_script(Path(__file__).with_name("ppu-bootstrap.py"), "plasma_ppu_storage_policy")


def require_upload_storage(paths: ServicePaths, size: int, *, kept: bool = False) -> None:
    """Refuse before the first byte what the disk cannot hold until it is
    installed. The bytes of a ``kept`` upload are already there."""
    policy = _storage_policy()
    space = policy.UPLOAD_SPACE
    refusal = policy.storage_refusal(
        "UPLOAD", {paths.uploads_root: 0 if kept else size * space["compressed"],
                   paths.product_root: size * space["installed"]},
        temporary=size * space["temporary"])
    if refusal is not None:
        raise StorageRefused(refusal)


def _write_failed(paths: ServicePaths, upload_id: str | None, exc: OSError) -> StorageRefused:
    """The disk failed while an upload was written. That upload cannot go on, so
    its incomplete file makes room again."""
    if upload_id is not None:
        with contextlib.suppress(OSError):
            _upload_paths(paths, upload_id).partial.unlink(missing_ok=True)
    return StorageRefused({"code": "UPLOAD_STORAGE_WRITE_FAILED", "free_bytes": None, "required_bytes": None,
                           "errno": errno.errorcode.get(exc.errno or 0, type(exc).__name__)})


def create_upload(paths: ServicePaths, *, size: object, sha256: object) -> dict[str, Any]:
    if isinstance(size, bool) or not isinstance(size, int) or not 0 < size <= MAX_UPLOAD_BYTES:
        raise BootstrapServiceError(f"size must be an integer in range 1..{MAX_UPLOAD_BYTES}")
    if not isinstance(sha256, str) or not HEX64_RE.fullmatch(sha256.lower()):
        raise BootstrapServiceError("sha256 must be a 64-character hexadecimal digest")
    require_upload_storage(paths, size)
    upload_id = uuid.uuid4().hex
    upload = _upload_paths(paths, upload_id)
    paths.uploads_root.mkdir(parents=True, exist_ok=True)
    fd = _open(upload.partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    payload = {
        "schema_version": 1,
        "upload_id": upload_id,
        "state": "receiving",
        "size": size,
        "sha256": sha256.lower(),
        "received_bytes": 0,
    }
    _atomic_json(upload.meta, payload)
    return payload


def find_committed_upload(paths: ServicePaths, *, size: object, sha256: object) -> dict[str, Any] | None:
    """A committed upload that still holds exactly these bytes, hashed again now.

    Anything else (absent, pruned, damaged, not a plain file) is None and the
    caller uploads. Every admission and install check still follows.
    """
    for meta_path in sorted(paths.uploads_root.glob("*.json")):
        try:
            meta = _read_json(meta_path)
            if (meta.get("state"), meta.get("size"), meta.get("sha256"), meta.get("upload_id")) != (
                    "committed", size, sha256, meta_path.stem):
                continue
            archive = _upload_paths(paths, meta_path.stem).committed
            info = archive.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_size == size and _sha256(archive) == sha256:
                return meta
        except (OSError, BootstrapServiceError):
            continue
    return None


def append_chunk(
    paths: ServicePaths,
    upload_id: str,
    *,
    offset: object,
    data_base64: object,
    sha256: object,
) -> dict[str, Any]:
    upload = _upload_paths(paths, upload_id)
    meta = _read_json(upload.meta)
    if meta.get("state") != "receiving":
        raise BootstrapServiceError("upload is not accepting chunks")
    received = meta.get("received_bytes")
    total = meta.get("size")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset != received:
        if _exact_last_chunk_replay(meta, offset, data_base64, sha256):
            return {**meta, "replayed": True}  # same durable bytes; no write or progress lease
        raise BootstrapServiceError(f"chunk offset must equal current received_bytes={received}")
    if not isinstance(data_base64, str):
        raise BootstrapServiceError("data_base64 must be a string")
    try:
        data = base64.b64decode(data_base64.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error) as exc:
        raise BootstrapServiceError("chunk data_base64 is invalid") from exc
    if not data or len(data) > MAX_CHUNK_BYTES:
        raise BootstrapServiceError(f"decoded chunk size must be 1..{MAX_CHUNK_BYTES} bytes")
    if not isinstance(sha256, str) or not HEX64_RE.fullmatch(sha256.lower()):
        raise BootstrapServiceError("chunk sha256 is invalid")
    actual = hashlib.sha256(data).hexdigest()
    if not hmac.compare_digest(actual, sha256.lower()):
        raise BootstrapServiceError("chunk SHA-256 mismatch")
    if not isinstance(total, int) or not isinstance(received, int) or received + len(data) > total:
        raise BootstrapServiceError("chunk exceeds declared upload size")
    with upload.partial.open("ab") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    meta["received_bytes"] = received + len(data)
    meta["last_chunk_offset"] = received
    meta["last_chunk_sha256"] = actual
    _atomic_json(upload.meta, meta)
    return meta


def _exact_last_chunk_replay(meta: Mapping[str, Any], offset: object, data_base64: object,
                             sha256: object) -> bool:
    """True only for a byte-identical resend of the last accepted chunk."""
    last_sha256 = meta.get("last_chunk_sha256")
    if (isinstance(offset, bool) or not isinstance(offset, int)
            or offset != meta.get("last_chunk_offset")
            or not isinstance(last_sha256, str) or not HEX64_RE.fullmatch(last_sha256)
            or not isinstance(sha256, str) or not HEX64_RE.fullmatch(sha256.lower())
            or not isinstance(data_base64, str)):
        return False
    try:
        data = base64.b64decode(data_base64.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error):
        return False
    if not data or len(data) > MAX_CHUNK_BYTES:
        return False
    actual = hashlib.sha256(data).hexdigest()
    return (hmac.compare_digest(actual, sha256.lower()) and hmac.compare_digest(actual, last_sha256)
            and meta.get("received_bytes") == offset + len(data))


def commit_upload(paths: ServicePaths, upload_id: str) -> dict[str, Any]:
    upload = _upload_paths(paths, upload_id)
    meta = _read_json(upload.meta)
    if meta.get("state") != "receiving":
        raise BootstrapServiceError("upload is not in receiving state")
    if meta.get("received_bytes") != meta.get("size"):
        raise BootstrapServiceError("upload is incomplete")
    expected = meta.get("sha256")
    actual = _sha256(upload.partial)
    if not isinstance(expected, str) or not hmac.compare_digest(actual, expected):
        raise BootstrapServiceError("complete upload SHA-256 mismatch")
    _replace(upload.partial, upload.committed)
    upload.committed.chmod(0o400)
    upload.sidecar.write_text(f"{actual}  {upload.committed.name}\n", encoding="utf-8")
    upload.sidecar.chmod(0o400)
    meta["state"] = "committed"
    meta["artifact"] = str(upload.committed)
    _atomic_json(upload.meta, meta)
    return meta


UPLOAD_FILE_RE = re.compile(r"^([0-9a-f]{32})(\.json|\.part|\.tar\.gz|\.tar\.gz\.sha256)$")
# Upload retention (Gate 1 #1581): an in-flight upload keeps 24 h of chunk
# inactivity; a committed one keeps the B2 admission window so a client can
# still submit it. Anything older and unreferenced is never read again.
UPLOAD_RECEIVING_RETENTION_S = 24 * 3600
UPLOAD_COMMITTED_GRACE_S = B2_ADMISSION_TTL_S


def _referenced_upload_ids(paths: ServicePaths) -> set[str]:
    """Uploads the Bootstrap records still name. Raises when a record is unreadable."""
    referenced: set[str] = set()
    record = _deployment_api_record(paths)
    if record is not None and record["upload_id"] is not None:
        referenced.add(record["upload_id"])
    journal = _read_coordinator_journal(paths)
    artifact = journal.get("release_artifact") if journal is not None else None
    if isinstance(artifact, str):
        candidate = Path(artifact)
        match = UPLOAD_FILE_RE.fullmatch(candidate.name)
        if candidate.parent == paths.uploads_root and match and match.group(2) == ".tar.gz":
            referenced.add(match.group(1))
    return referenced


def prune_uploads(paths: ServicePaths, *, now: float | None = None) -> list[str]:
    """Delete uploads that no record names and whose retention expired.

    Fail-safe: an unreadable deployment record or journal deletes nothing.
    Only regular files named like an upload are touched; a group containing
    anything else (symlink, directory) is kept whole.
    """
    root = paths.uploads_root
    if not root.is_dir() or root.is_symlink():
        return []
    referenced = _referenced_upload_ids(paths)
    now = time.time() if now is None else now
    groups: dict[str, dict[str, os.stat_result | None]] = {}
    for entry in os.scandir(root):
        match = UPLOAD_FILE_RE.fullmatch(entry.name)
        if not match:
            continue
        info = entry.stat(follow_symlinks=False)
        regular = stat.S_ISREG(info.st_mode)
        groups.setdefault(match.group(1), {})[match.group(2)] = info if regular else None
    pruned: list[str] = []
    for upload_id, files in sorted(groups.items()):
        if upload_id in referenced or any(info is None for info in files.values()):
            continue
        meta_info = files.get(".json")
        state = None
        if meta_info is not None:
            try:
                state = _read_json(root / f"{upload_id}.json").get("state")
            except BootstrapServiceError:
                state = None
        newest = max(info.st_mtime for info in files.values() if info is not None)
        age = now - (meta_info.st_mtime if state == "committed" else newest)
        keep_for = UPLOAD_COMMITTED_GRACE_S if state == "committed" else UPLOAD_RECEIVING_RETENTION_S
        if age < keep_for:
            continue
        sha256 = "-"
        try:
            sha256 = _read_json(root / f"{upload_id}.json").get("sha256") or "-"
        except BootstrapServiceError:
            pass
        size = sum(info.st_size for info in files.values() if info is not None)
        # Payload first, metadata last: an interrupted prune leaves an
        # unreferenced group that the next prune removes.
        for suffix in (".part", ".tar.gz", ".tar.gz.sha256", ".json"):
            if suffix in files:
                (root / f"{upload_id}{suffix}").unlink(missing_ok=True)
        sys.stderr.write(
            f"plasma-bootstrap upload pruned: upload_id={upload_id} state={state} "
            f"bytes={size} sha256={sha256}\n")
        pruned.append(upload_id)
    return pruned


def _kit_storage_refusal(output: str) -> dict[str, Any] | None:
    prefix = "PLASMA_PREINSTALL_REFUSAL="
    for line in reversed(output.splitlines()):
        if line.startswith(prefix):
            return _storage_detail(line[len(prefix):])
    return None


def _storage_detail(text: object) -> dict[str, Any] | None:
    """A ``storage_refusal`` that the Kit tool or the Coordinator wrote down."""
    try:
        value = json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return None
    if not isinstance(value, dict) or not str(value.get("code")).startswith("INSTALL_STORAGE_"):
        return None
    return {key: value.get(key) for key in ("code", "free_bytes", "required_bytes", "path")}


def run_deployment_subprocess(
    paths: ServicePaths,
    upload_id: str,
    request: Mapping[str, Any],
) -> dict[str, Any]:
    api_transaction_id = request.get("api_transaction_id")
    if not isinstance(api_transaction_id, str) or not UPLOAD_ID_RE.fullmatch(api_transaction_id):
        raise BootstrapServiceError("internal Bootstrap API transaction identity is missing")
    upload = _upload_paths(paths, upload_id)
    meta = _read_json(upload.meta)
    if meta.get("state") != "committed" or not upload.committed.is_file() or not upload.sidecar.is_file():
        raise BootstrapServiceError("deployment upload is not committed")
    if not paths.kit_tool.is_file():
        raise BootstrapServiceError("PPU bootstrap kit deployment tool is unavailable")
    argv = [
        sys.executable,
        str(paths.kit_tool),
        "deploy",
        str(upload.committed),
        "--sidecar",
        str(upload.sidecar),
        "--gateway-host",
        str(request["gateway_host"]),
        "--product-root",
        str(paths.product_root),
    ]
    for field, flag in (("ppu_id", "--ppu-id"), ("facility_id", "--facility-id"),
                        ("display_name", "--display-name")):
        if field in request:
            argv.extend([flag, str(request[field])])
    argv.extend(["--api-transaction-id", api_transaction_id])
    completed = subprocess.run(
        argv,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=1200,
    )
    if completed.returncode == KIT_PREINSTALL_REFUSED_EXIT:
        tail = completed.stdout[-8000:] if completed.stdout else ""
        refused = DeploymentNotExecuted(f"deployment kit refused before install: {tail}")
        refused.storage = _kit_storage_refusal(tail)
        raise refused
    if completed.returncode != 0:
        tail = completed.stdout[-8000:] if completed.stdout else ""
        raise BootstrapServiceError(f"deployment engine failed with exit {completed.returncode}: {tail}")
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise BootstrapServiceError("deployment engine returned invalid JSON") from exc
    if not isinstance(payload, dict) or payload.get("result") != "PASS":
        raise BootstrapServiceError("deployment engine did not return PASS evidence")
    return payload


def _deployment_request(body: Mapping[str, Any]) -> dict[str, str]:
    # Unified API is PS-only until the exact engineering-module adapter is
    # qualified against Bootstrap's single deployment lock/journal, and FPGA
    # Image + Manifest installation is implemented. The current Bootstrap
    # must not feed either type to the PS-only installer.
    kind = body.get("kind", "ppu-runtime")
    if kind == "engineering-module":
        raise BootstrapServiceError("ENGINEERING_INSTALL_NOT_QUALIFIED")
    if kind == "fpga-image":
        raise BootstrapServiceError("FPGA_IMAGE_INSTALL_NOT_QUALIFIED")
    if kind != "ppu-runtime":
        raise BootstrapServiceError("UNKNOWN_DEPLOYMENT_KIND")
    allowed = {"kind", "upload_id", "gateway_host", "ppu_id", "facility_id", "display_name"}
    unexpected = set(body) - allowed
    if unexpected:
        raise BootstrapServiceError(f"unsupported deployment fields: {', '.join(sorted(unexpected))}")
    upload_id = body.get("upload_id")
    if not isinstance(upload_id, str) or not UPLOAD_ID_RE.fullmatch(upload_id):
        raise BootstrapServiceError("deployment upload_id is invalid")
    normalized: dict[str, str] = {"upload_id": upload_id}
    for field in ("gateway_host",):
        value = body.get(field)
        if not isinstance(value, str) or not value or "\n" in value or "\r" in value:
            raise BootstrapServiceError(f"deployment {field} must be a non-empty single-line string")
        normalized[field] = value
    for field in ("ppu_id", "facility_id", "display_name"):
        if field in body:
            value = body[field]
            if not isinstance(value, str) or not value or "\n" in value or "\r" in value:
                raise BootstrapServiceError(f"first-install {field} must be a non-empty single-line string")
            normalized[field] = value
    return normalized



def _owner_operation(
    paths: ServicePaths, authorization: object, *, action: str,
    subject_sha256: str, transaction_id: str,
) -> dict[str, Any]:
    """Verify ONE explicit owner operation against device-derived facts.

    The paired credential, device identity, archive SHA256 and transaction
    are all read from this PPU, never from the request carrying the
    authorization. There is no per-Bundle allowlist.
    """
    module = _load_script(
        Path(__file__).with_name("ppu_owner_authorization.py"),
        "plasma_ppu_owner_authorization",
    )
    identity = _load_script(
        Path(__file__).with_name("ppu-bootstrap.py"),
        "plasma_ppu_bootstrap_device_identity",
    )
    try:
        device_id = identity._machine_device_id(paths.machine_id_path)
    except Exception as exc:
        raise BootstrapServiceError("OWNER_AUTHORIZATION_DEVICE_IDENTITY_UNAVAILABLE") from exc
    credential = current_controller_credential(paths)
    try:
        return module.verify(
            authorization, credential=credential, action=action,
            device_id=device_id, subject_sha256=subject_sha256,
            transaction_id=transaction_id,
        )
    except module.OwnerAuthorizationDenied as exc:
        raise BootstrapServiceError(str(exc)) from exc


def _trusted_package_target(paths: ServicePaths) -> dict[str, str]:
    """Local PPU target identity, not data accepted from the uploaded manifest."""
    path = paths.package_target_file
    if path.is_symlink():
        raise BootstrapServiceError("PACKAGE_TARGET_PROFILE_UNTRUSTED")
    try:
        info = path.stat()
    except OSError as exc:
        raise BootstrapServiceError("PACKAGE_TARGET_PROFILE_UNAVAILABLE") from exc
    if sys.platform == "win32":
        fcntl.validate_path(path)
    if (not stat.S_ISREG(info.st_mode) or (sys.platform != "win32"
            and (info.st_mode & 0o077 or info.st_uid != os.geteuid()))):
        raise BootstrapServiceError("PACKAGE_TARGET_PROFILE_UNTRUSTED")
    profile = _read_private_json(path)
    if (set(profile) != {"platform", "board", "fpga_part"}
            or any(type(value) is not str for value in profile.values())):
        raise BootstrapServiceError("PACKAGE_TARGET_PROFILE_INVALID")
    if sys.platform == "win32" and profile.get("platform") != MOCK_PLATFORM:
        raise BootstrapServiceError("NATIVE_WINDOWS_REQUIRES_MOCK_PLATFORM")
    return profile



def _trusted_b3_install_policy(paths: ServicePaths) -> dict[str, Any]:
    """Device-local generic B3 enablement, not publisher authentication.

    Generic, Bundle-independent device capability (no per-Bundle SHA list).
    Each B3 additionally needs a fresh mode-specific owner ``bundle.install`` /
    ``bundle.activate`` / ``bundle.activate-fpga-load`` authorization for
    the exact admitted Bundle. B3 never permits Package execution or DUT
    operation; FPGA load still passes the protected Root Entry.
    """
    path = paths.bundle_install_policy
    if path.is_symlink():
        raise BootstrapServiceError("B3_INSTALL_POLICY_UNTRUSTED")
    try:
        info = path.stat()
    except OSError as exc:
        raise BootstrapServiceError("B3_INSTALL_POLICY_NOT_INSTALLED") from exc
    if sys.platform == "win32":
        fcntl.validate_path(path)
    if (not stat.S_ISREG(info.st_mode) or (sys.platform != "win32"
            and (info.st_mode & 0o077 or info.st_uid != os.geteuid()))):
        raise BootstrapServiceError("B3_INSTALL_POLICY_UNTRUSTED")
    policy = _read_private_json(path)
    if (set(policy) != {"schema", "mode", "modes", "actions"}
            or policy.get("schema") != "plasma.ppu.b3-install-policy.v2"
            or policy.get("mode") != "development"
            or policy.get("modes") != ["activate", "stage_only"]
            or policy.get("actions") != ["install", "verify"]):
        raise BootstrapServiceError("B3_INSTALL_POLICY_INVALID")
    return policy


class B3NotStarted(BootstrapServiceError):
    """The Coordinator itself stated that it refused this exact transaction
    before any mutation."""


def _b3_not_started(output: str, api_transaction_id: str) -> bool:
    """Exactly one refusal line, for this transaction. A missing journal record
    is never the proof: a process that disappeared leaves none either."""
    prefix = "PLASMA_PREINSTALL_REFUSAL="
    lines = [line for line in output.splitlines() if line.startswith(prefix)]
    try:
        return len(lines) == 1 and json.loads(lines[0][len(prefix):]) == {
            "component": "deployment-coordinator", "code": "DEPLOYMENT_LOCK_BUSY",
            "mutation": False, "api_transaction_id": api_transaction_id}
    except ValueError:
        return False


def run_bundle_install_subprocess(
    paths: ServicePaths,
    upload_id: str,
    request: Mapping[str, Any],
) -> dict[str, Any]:
    """Same existing Deployment Engine CLI, no second writer or daemon."""
    identity = request.get("api_transaction_id")
    if type(identity) is not str or not UPLOAD_ID_RE.fullmatch(identity):
        raise BootstrapServiceError("B3_CORRELATION_ID_INVALID")
    upload = _upload_paths(paths, upload_id)
    for script in (paths.deployment_engine_script, paths.z2_installer_script):
        if script.is_symlink() or not script.is_file():
            raise BootstrapServiceError("B3_INSTALLED_ENGINE_NOT_QUALIFIED")
    _trusted_b3_install_policy(paths)
    if (set(request) != {"api_transaction_id", "archive_sha256",
                         "target", "mode", "fpga_load"}
            or request.get("mode") not in ("activate", "stage_only")
            or type(request.get("mode")) is not str
            or (request["mode"] == "stage_only" and request["fpga_load"])
            or type(request.get("fpga_load")) is not bool
            or type(request.get("archive_sha256")) is not str
            or not HEX64_RE.fullmatch(request["archive_sha256"])
            or type(request.get("target")) is not dict
            or request["target"] != _trusted_package_target(paths)):
        raise BootstrapServiceError("B3_INTERNAL_ADMISSION_IDENTITY_DENIED")
    command, engine = _engine_command(paths.deployment_engine_script)
    argv = [
        *command,
        "--installer", str(paths.z2_installer_script),
        "--bootstrap-state-root", str(paths.state_root),
        "--product-root", str(paths.product_root),
    ]
    # U10 D2: the Engine borrows the Runtime Job-admission lease from the
    # socket this service is configured with. Service configuration only; the
    # request body above is an exact key set and can never name a socket. The
    # production argv is unchanged because the Engine defaults to that socket.
    if paths.mock_windows_instance is not None:
        argv += ["--mock-windows-instance", paths.mock_windows_instance]
    elif paths.runtime_control_socket != RUNTIME_CONTROL_SOCKET:
        argv += ["--runtime-control-socket", str(paths.runtime_control_socket)]
    argv += [
        "install-bundle", "--release-artifact", str(upload.committed),
        "--artifact-sha256", request["archive_sha256"],
        "--platform", request["target"]["platform"],
        "--board", request["target"]["board"],
        "--fpga-part", request["target"]["fpga_part"],
        "--api-transaction-id", identity,
        "--mode", request["mode"],
    ]
    if request["fpga_load"]:
        argv.append("--fpga-load")
    completed = subprocess.run(
        argv, check=False, capture_output=True, text=True, input=engine,
        # Root bundle-load has its own bounded timeout inside the Coordinator.
        timeout=900 if request["fpga_load"] else 120,
    )
    if completed.returncode == KIT_PREINSTALL_REFUSED_EXIT and _b3_not_started(completed.stdout, identity):
        raise B3NotStarted("DEPLOYMENT_LOCK_BUSY")
    if completed.returncode != 0:
        # Do not include external process output or raw secrets in API errors.
        raise BootstrapServiceError("B3_DEVICE_INSTALL_SUBPROCESS_FAILED")
    try:
        result = json.loads(completed.stdout)
    except (ValueError, TypeError) as exc:
        raise BootstrapServiceError("B3_DEVICE_INSTALL_RECEIPT_INVALID") from exc
    stage = ("bundle_staged_only" if request["mode"] == "stage_only"
             else "bundle_install_and_fpga_load" if request["fpga_load"]
             else "bundle_install_and_activate")
    active = result.get("active_asset_set") if isinstance(result, dict) else None
    if (type(result) is not dict or result.get("result") != "PASS"
            or result.get("schema") != "plasma.ppu.b3-deployment-receipt.v2"
            or result.get("mode") != request["mode"]
            or result.get("stage") != stage
            or result.get("ready") is not False
            or (active is not None if request["mode"] == "stage_only"
                else not isinstance(active, dict) or active.get("asset_set_sha256") != request["archive_sha256"])
            or result.get("archive_sha256") != request["archive_sha256"]):
        raise BootstrapServiceError("B3_DEVICE_INSTALL_RECEIPT_INVALID")
    return result


def _reconcile_b3_install_result(
    paths: ServicePaths,
    *,
    api_transaction_id: str,
    previous_coordinator_id: str | None,
    runner_result: Mapping[str, Any],
    fpga_load: bool,
    mode: str,
) -> dict[str, str]:
    if (type(api_transaction_id) is not str
            or not UPLOAD_ID_RE.fullmatch(api_transaction_id)
            or mode not in {"activate", "stage_only"}
            or runner_result.get("result") != "PASS"):
        raise BootstrapServiceError("B3_API_CORRELATION_INVALID")
    expected_stage = ("bundle_staged_only" if mode == "stage_only"
                      else "bundle_install_and_fpga_load" if fpga_load
                      else "bundle_install_and_activate")
    active = runner_result.get("active_asset_set")
    if (runner_result.get("mode") != mode
            or runner_result.get("stage") != expected_stage
            or runner_result.get("ready") is not False
            or (active is not None if mode == "stage_only"
                else not isinstance(active, Mapping)
                or active.get("asset_set_sha256") != runner_result.get("archive_sha256"))):
        raise BootstrapServiceError("B3_API_RECEIPT_MODE_MISMATCH")
    record = _read_coordinator_journal(paths)
    digest = runner_result.get("archive_sha256")
    if (record is None
            or record.get("state") != ("bundle_installed" if mode == "stage_only" else
                                       "fpga_loaded" if fpga_load else "asset_set_active")
            or record.get("kind") != "bundle"
            or record.get("artifact_sha256") != digest
            or record.get("api_transaction_id") != api_transaction_id
            or record.get("transaction_id") == previous_coordinator_id
            or record.get("transaction_id") != runner_result.get("transaction", {}).get("transaction_id")):
        raise BootstrapServiceError("B3_COORDINATOR_RECEIPT_UNRECONCILED")
    return {
        "api_transaction_id": api_transaction_id,
        "coordinator_transaction_id": record["transaction_id"],
        "coordinator_release_id": record["release_id"],
        "coordinator_state": record["state"],
    }


def _b3_known_failure(
    paths: ServicePaths, *, api_transaction_id: str,
    previous_coordinator_id: str | None,
    kind: str = "bundle", states: frozenset[str] | set[str] = B3_KNOWN_FAILURE_STATES,
) -> dict[str, str] | None:
    """A B3 (or ``fpga-resolve``) failure the Coordinator journal proves was a
    known terminal state.

    fpga_load_denied: PL and Active Set unchanged. fpga_identity_failed: the
    Image stays loaded (no automatic Golden Restore). Anything else remains
    recovery_required.
    """
    try:
        record = _read_coordinator_journal(paths)
    except BootstrapServiceError:
        return None
    if (record is None
            or record.get("kind") != kind
            or record.get("api_transaction_id") != api_transaction_id
            or record.get("transaction_id") == previous_coordinator_id
            or record.get("state") not in states):
        return None
    code = record.get("error_code")
    return {
        "coordinator_transaction_id": record["transaction_id"],
        "coordinator_state": record["state"],
        "error_code": code if isinstance(code, str) and code else record["state"],
        **({"storage": storage} if (storage := _storage_detail(record.get("error_message"))) else {}),
    }


def _fpga_requirement(value: object) -> dict[str, list]:
    """Exact ADR-0004 Job requirement: Site IDs and E/P/V/read operations."""
    if (type(value) is not dict or set(value) != {"site_ids", "operations"}
            or type(value["site_ids"]) is not list or not value["site_ids"]
            or any(type(site) is not int or not 1 <= site <= 64 for site in value["site_ids"])
            or len(set(value["site_ids"])) != len(value["site_ids"])
            or type(value["operations"]) is not list or not value["operations"]
            or any(type(op) is not str or op not in FPGA_RESOLVE_OPERATIONS
                   for op in value["operations"])
            or len(set(value["operations"])) != len(value["operations"])):
        raise BootstrapServiceError("FPGA_RESOLVE_REQUIREMENT_INVALID")
    return {"site_ids": list(value["site_ids"]), "operations": list(value["operations"])}


# ``python <engine>`` compiles the whole Engine at every start (0.6 s on a Z2).
# This runs the code that ``_engine_code`` compiled, read from standard input.
_ENGINE_LAUNCH = ("import binascii,marshal,os,sys;del sys.argv[0];__file__=sys.argv[0];"
                  "sys.path[0]=os.path.dirname(__file__);"
                  "exec(marshal.loads(binascii.a2b_base64(sys.stdin.read())))")


def _engine_command(script: Path) -> tuple[list[str], str]:
    """How to start the installed Engine, and its standard input. An Engine that
    cannot be compiled here is started from its source, as before."""
    try:
        return [sys.executable, "-c", _ENGINE_LAUNCH, str(script)], _engine_code(script)[2]
    except (OSError, SyntaxError, ValueError):
        return [sys.executable, str(script)], ""


def _fpga_resolve_request(paths: ServicePaths, request: Mapping[str, Any]) -> dict[str, list]:
    for script in (paths.deployment_engine_script, paths.z2_installer_script):
        if script.is_symlink() or not script.is_file():
            raise BootstrapServiceError("FPGA_RESOLVE_ENGINE_NOT_QUALIFIED")
    switch_to = request.get("switch_to")
    if (set(request) - {"requirement", "target", "switch_to", "api_transaction_id"}
            or request.get("target") != _trusted_package_target(paths)
            or (switch_to is not None and (
                type(switch_to) is not str or not HEX64_RE.fullmatch(switch_to)
                or type(request.get("api_transaction_id")) is not str
                or not UPLOAD_ID_RE.fullmatch(request["api_transaction_id"])))):
        raise BootstrapServiceError("FPGA_RESOLVE_INTERNAL_REQUEST_DENIED")
    return _fpga_requirement(request.get("requirement"))


def run_fpga_resolve_subprocess(paths: ServicePaths, request: Mapping[str, Any]) -> dict[str, Any]:
    """The existing Deployment Engine ``resolve-fpga`` CLI (plan, or the
    authorized switch), the same kit-local subprocess as B3."""
    requirement = _fpga_resolve_request(paths, request)
    switch_to = request.get("switch_to")
    command, engine = _engine_command(paths.deployment_engine_script)
    argv = [
        *command,
        "--installer", str(paths.z2_installer_script),
        "--bootstrap-state-root", str(paths.state_root),
        "--product-root", str(paths.product_root),
    ]
    if paths.mock_windows_instance is not None:
        argv += ["--mock-windows-instance", paths.mock_windows_instance]
    elif paths.runtime_control_socket != RUNTIME_CONTROL_SOCKET:
        argv += ["--runtime-control-socket", str(paths.runtime_control_socket)]
    argv.append("resolve-fpga")
    for site in requirement["site_ids"]:
        argv += ["--site", str(site)]
    for operation in requirement["operations"]:
        argv += ["--operation", operation]
    argv += ["--board", request["target"]["board"],
             "--fpga-part", request["target"]["fpga_part"]]
    if switch_to is not None:
        argv += ["--switch-to", switch_to, "--api-transaction-id", request["api_transaction_id"]]
    completed = subprocess.run(argv, check=False, capture_output=True, text=True, input=engine,
                               timeout=120 if switch_to is None else 900)
    if completed.returncode != 0:
        # Do not include external process output in API errors.
        raise BootstrapServiceError("FPGA_RESOLVE_SUBPROCESS_FAILED")
    try:
        result = json.loads(completed.stdout)
    except (ValueError, TypeError) as exc:
        raise BootstrapServiceError("FPGA_RESOLVE_RECEIPT_INVALID") from exc
    if type(result) is not dict:
        raise BootstrapServiceError("FPGA_RESOLVE_RECEIPT_INVALID")
    return result


def _control_plane_digest(paths: ServicePaths) -> str | None:
    """Manifest digest of the installed control plane, or None without proof.

    Proof is the installed identity, the current release's manifest it names,
    and every installed file with exactly the content that manifest pins.
    """
    installed = paths.deployment_engine_script.parent
    try:
        identity = json.loads((installed / "control-plane.json").read_bytes())
        raw = (paths.product_root / "current/runtime/control-plane/control-plane-manifest.json").read_bytes()
        digest, files = identity["control_plane_manifest_sha256"], json.loads(raw)["files"]
        if (identity["schema"] != "plasma.ppu.control-plane-identity.v1"
                or type(digest) is not str or not HEX64_RE.fullmatch(digest)
                or hashlib.sha256(raw).hexdigest() != digest
                or paths.z2_installer_script.parent != installed
                or not {paths.deployment_engine_script.name, paths.z2_installer_script.name} <= set(files)
                or any((installed / name).is_symlink() or _sha256(installed / name) != expected
                       for name, expected in files.items())):
            return None
        return digest
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _fpga_plan(result: Mapping[str, Any], requirement: Mapping[str, Any]) -> dict[str, Any]:
    decision, code = result.get("decision"), result.get("code")
    sha, image_id = result.get("asset_set_sha256"), result.get("image_id")
    if (decision not in {"reuse", "switch", "refuse"} or type(code) is not str or not code
            or (decision == "switch" and (type(sha) is not str or not HEX64_RE.fullmatch(sha)
                                          or type(image_id) is not str or not image_id))):
        raise BootstrapServiceError("FPGA_RESOLVE_PLAN_INVALID")
    return {"decision": decision, "code": code, "asset_set_sha256": sha,
            "image_id": image_id, "requirement": dict(requirement)}


def _reconcile_fpga_resolve_result(
    paths: ServicePaths, *, api_transaction_id: str, previous_coordinator_id: str | None,
    runner_result: Mapping[str, Any], asset_set_sha256: str,
) -> dict[str, Any] | None:
    """Bind a switch receipt to this API transaction under the Coordinator journal.

    ``reuse`` (a concurrent switch already made the PL compatible) is the
    Coordinator's own re-plan under its lock: no journal transaction exists.
    """
    if runner_result.get("result") != "PASS":
        raise BootstrapServiceError("FPGA_RESOLVE_RECEIPT_INVALID")
    if runner_result.get("decision") == "reuse":
        if runner_result.get("runtime_site_readmission") != "NOT_REQUIRED":
            raise BootstrapServiceError("FPGA_RESOLVE_RECEIPT_INVALID")
        return None
    load = runner_result.get("fpga_load")
    transaction = runner_result.get("transaction")
    if (runner_result.get("decision") != "switch"
            or runner_result.get("runtime_site_readmission") != "REQUIRED"
            or type(load) is not dict or load.get("result") != "fpga_loaded"
            or load.get("identity") != "IDENTITY_PASS"
            or type(transaction) is not dict):
        raise BootstrapServiceError("FPGA_RESOLVE_RECEIPT_INVALID")
    record = _read_coordinator_journal(paths)
    if (record is None
            or record.get("kind") != FPGA_RESOLVE_KIND
            or record.get("state") != "fpga_loaded"
            or record.get("artifact_sha256") != asset_set_sha256
            or record.get("api_transaction_id") != api_transaction_id
            or record.get("transaction_id") == previous_coordinator_id
            or record.get("transaction_id") != transaction.get("transaction_id")):
        raise BootstrapServiceError("FPGA_RESOLVE_COORDINATOR_RECEIPT_UNRECONCILED")
    return {
        "api_transaction_id": api_transaction_id,
        "coordinator_transaction_id": record["transaction_id"],
        "coordinator_state": record["state"],
    }


class BootstrapHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    if sys.platform == "darwin":
        # HTTPServer looks up the host name, which nothing uses and which
        # takes 35 s per server on a Mac without a matching name.
        server_bind = socketserver.TCPServer.server_bind
        # As the Gateway (PAL-01): with the stdlib 5, macOS makes a burst of
        # Manager connections wait 1 s and more of the Manager's 2 s limit.
        request_queue_size = 64

    def __init__(
        self,
        address: tuple[str, int],
        *,
        paths: ServicePaths,
        base_module: ModuleType,
        deployment_runner: Callable[[ServicePaths, str, Mapping[str, Any]], Mapping[str, Any]] = run_deployment_subprocess,
        boot_id: str | None = None,
    ) -> None:
        self.bootstrap_paths = paths
        self.base_module = base_module
        self.deployment_runner = deployment_runner
        self.mutation_lock = threading.RLock()
        self.deployment_thread: threading.Thread | None = None
        self.fpga_plan_thread: threading.Thread | None = None
        self.control_plane_digest = _control_plane_digest(paths)
        self.controller_module = _controller_module()
        if boot_id is None:
            boot_id = paths.mock_windows_instance or self.controller_module.boot_id()
        self.recovered_deployment = _recover_interrupted_api_deployment(paths, boot_id)
        self.request_auth = self.controller_module.request_auth
        store = self.controller_module.ControllerStore(paths.state_root)
        store.migrate_legacy_token()      # P2A-1 control-token -> generation 1 (once)
        self.engine = self.controller_module.EnrollmentEngine(
            store, self._safety_probe(), device_id=self._local_device_id(),
            boot_id=boot_id,
            log=lambda line: sys.stderr.write(line + "\n"))
        self.nonces = self.engine.request_nonces
        self.button_watcher = None
        self.admission_server = None
        self.reconcile_crash_at: str | None = None   # Host-test crash injection only
        super().__init__(address, BootstrapHandler)

    # DPS-01: the single PPU Operation State authority. Resolved lazily from
    # the bound paths so every construction of this server shares one gate.
    post_runner: Callable[[], dict[str, Any]] | None = None
    last_post: dict[str, Any] | None = None
    last_runtime: dict[str, Any] | None = None
    _last_recovery_post = -RECOVERY_POST_RETRY_S  # monotonic: a clock step never delays it
    _recovery_basis: tuple[Any, list[dict[str, Any]]] | None = None

    @functools.cached_property
    def operations(self) -> ModuleType:
        return _operation_module()

    @functools.cached_property
    def operation_gate(self) -> Any:
        paths = self.bootstrap_paths
        return self.operations.OperationGate(
            paths.operation_state, mock_windows_instance=paths.mock_windows_instance)

    def _runtime_admission(self) -> dict[str, Any]:
        paths = self.bootstrap_paths
        if paths.mock_windows_instance is not None:
            return self.operations.runtime_admission(paths.runtime_control_socket,
                                                     mock_windows_instance=paths.mock_windows_instance)
        return self.operations.runtime_admission(paths.runtime_control_socket)

    @functools.cached_property
    def post_lock(self) -> threading.Lock:
        return threading.Lock()

    @functools.cached_property
    def _settle_refused(self) -> dict[str, Any]:
        return {}

    @functools.cached_property
    def monitor_stop(self) -> threading.Event:
        return threading.Event()

    def _reconcile_point(self, name: str) -> None:
        if name not in RECONCILE_CRASH_POINTS:
            raise ValueError(name)
        if self.reconcile_crash_at == name:
            raise RuntimeError("injected crash at " + name)

    # -- LOM-P2A-2 safety observation (read-only; never modifies records)
    def _safety_probe(self) -> Any:
        paths = self.bootstrap_paths
        module = getattr(self, "controller_module", None) or _controller_module()
        return module.PPUSafetyProbe(
            seal_dir=paths.seal_dir, runtime_control_socket=paths.runtime_control_socket,
            reload_fence=paths.reload_fence, bootstrap_active=self._bootstrap_active,
            mock_windows_instance=paths.mock_windows_instance,
            bootstrap_unknown=self._bootstrap_unknown,
            bootstrap_recovery_required=self._bootstrap_recovery_required,
            site_recovery_script=paths.site_recovery_script)

    def _bootstrap_active(self) -> list[str]:
        ops = []
        thread_alive = self.deployment_thread is not None and self.deployment_thread.is_alive()
        try:
            record = _deployment_api_record(self.bootstrap_paths)
        except BootstrapServiceError:
            record = None
        if thread_alive or (record is not None and record["state"] in DEPLOYMENT_API_IN_FLIGHT_STATES):
            ops.append("bootstrap-deployment:" + (record["transaction_id"] if record else "unknown"))
        return ops

    def _bootstrap_unknown(self) -> list[str]:
        try:
            record = _deployment_api_record(self.bootstrap_paths)
        except BootstrapServiceError:
            return ["bootstrap-deployment:record-unreadable"]
        if record is not None and record["state"] == "recovery_required":
            return ["bootstrap-deployment:" + record["transaction_id"]]
        return []

    def _bootstrap_recovery_required(self) -> bool:
        if self.deployment_thread is not None and self.deployment_thread.is_alive():
            return False      # an active deployment defers takeover instead
        try:
            journal = _read_coordinator_journal(self.bootstrap_paths)
        except BootstrapServiceError:
            return True
        return journal is not None and journal.get("state") not in COORDINATOR_SAFE_RESTART_STATES

    def _start_worker(self, worker: Callable[[], None], owner_id: str,
                      transaction_id: str) -> None:
        """Run a deployment worker holding the restart fence shared until its
        terminal record is written. The admitting request already holds it, so
        the restart guard cannot slip in between admission and this hold."""
        fence = _restart_fence_shared(self.bootstrap_paths)

        def held() -> None:
            try:
                worker()
            except Exception as exc:
                # Includes failure of the very first queued -> running
                # journal write, outside the runner's own try/except. Never
                # leave an abandoned in-flight transaction apparently active.
                # A worker failure is NOT proof that the device was untouched.
                error = type(exc).__name__
                code = getattr(exc, "winerror", None)
                sys.stderr.write(
                    f"plasma-bootstrap deployment worker failed: transaction={transaction_id} "
                    f"type={error} winerror={code}\n")
                try:
                    current = _deployment_api_record(self.bootstrap_paths)
                    if (current is not None and current["transaction_id"] == transaction_id
                            and current["state"] in DEPLOYMENT_API_IN_FLIGHT_STATES):
                        self.operation_gate.transition("RECOVERY", reason="deployment worker failed",
                                                       owner_id=owner_id)
                        current.update(state="recovery_required",
                                       error_code="deployment_worker_unreconciled", error=error,
                                       result=None, updated_at_epoch_s=time.time())
                        _atomic_json(self.bootstrap_paths.deployment_record, current)
                except Exception as publication_error:
                    # Keep the original journal as evidence; the operation
                    # gate below remains fail-closed even if storage is down.
                    sys.stderr.write(
                        "plasma-bootstrap deployment worker recovery publication failed: "
                        f"transaction={transaction_id} type={type(publication_error).__name__} "
                        f"winerror={getattr(publication_error, 'winerror', None)}\n")
            finally:
                # A worker that died before its terminal transition never
                # leaves DEPLOYMENT held: unresolved is RECOVERY, not IDLE.
                try:
                    self.operation_gate.transition("RECOVERY", reason="deployment worker ended",
                                                   owner_id=owner_id)
                finally:
                    _release_restart_fence(fence)

        self.deployment_thread = threading.Thread(target=held, name="plasma-bootstrap-deploy",
                                                  daemon=True)
        try:
            self.deployment_thread.start()
        except BaseException:
            _release_restart_fence(fence)
            raise

    # -- DPS-01 PPU Operation State --------------------------------------------
    def _deployment_safety_blockers(self) -> list[str]:
        """Existing safety observation: no FPGA reload or Bootstrap transaction
        may be in progress. Seals and OUTCOME_UNKNOWN stay as they are (a
        software repair never clears them)."""
        probe = self._safety_probe()
        blockers = [op for op in probe.active_operations()
                    if not op.startswith("site-job:")]   # the Runtime admission decides those
        if probe._reload_fence_held() is None:
            blockers.append("FPGA_RELOAD_FENCE_UNKNOWN")
        return blockers

    def _deployment_running(self) -> bool:
        """Whether an admission must be refused for the current worker.

        A client may see the terminal record, published last by the work itself,
        before the worker thread has released its fence and ended. That tail
        is waited for, not refused; it never needs ``mutation_lock``, which the
        caller holds. The worker's own ``queued`` record precedes its start, so
        a terminal record beside a live thread is always that worker's."""
        thread = self.deployment_thread
        if thread is None or not thread.is_alive():
            return False
        try:
            record = _deployment_api_record(self.bootstrap_paths)
        except BootstrapServiceError:
            return True
        if record is not None and record["state"] in DEPLOYMENT_API_TERMINAL_STATES:
            thread.join(DEPLOYMENT_FINISH_WAIT_S)
        return thread.is_alive()

    def admit_operation(self, *, upload_id: str | None = None, force: bool = False,
                        kind: str = "api") -> dict[str, Any]:
        """Atomically take the PPU for a deployment, or continue the DEPLOYMENT
        this Bootstrap already holds for the same upload. Caller holds
        ``mutation_lock``."""
        if self._deployment_running():
            raise OperationStateRefused("DEPLOYMENT_RUNNING", self.operation_status())
        current = self.operation_gate.read()
        held = (current or {}).get("owner") or {}
        if (upload_id is not None and current and current["operation_state"] == "DEPLOYMENT"
                and held.get("upload_id") == upload_id and held.get("pid") == os.getpid()):
            if force and held.get("force") is not True:
                raise OperationStateRefused("FORCE_NOT_ADMITTED_FOR_UPLOAD")
            self.operation_gate.progress(held["id"])
            return held
        owner = self.operations.operation_owner(kind, uuid.uuid4().hex, force=force)
        if upload_id is not None:
            owner["upload_id"] = upload_id
        try:
            self.operation_gate.claim_deployment(
                owner, runtime_control_socket=self.bootstrap_paths.runtime_control_socket,
                safety=self._deployment_safety_blockers)
        except self.operations.OperationRefused as exc:
            raise OperationStateRefused(exc.code, exc.detail) from None
        return owner

    def require_upload_owner(self, upload_id: str) -> dict[str, Any]:
        current = self.operation_gate.read()
        owner = (current or {}).get("owner") or {}
        if not (current and current["operation_state"] == "DEPLOYMENT"
                and owner.get("upload_id") == upload_id and owner.get("pid") == os.getpid()):
            raise OperationStateRefused("UPLOAD_NOT_OWNED_BY_DEPLOYMENT", {
                "operation_state": current["operation_state"] if current else "BOOTING"})
        self.operation_gate.progress(owner["id"])
        return owner

    def _finish_deployment(self, record: dict[str, Any], owner_id: str) -> None:
        """DEPLOYMENT + success -> BOOTING (-> POST); failure -> RECOVERY. The
        state is settled before the terminal record is published, so a client
        that sees ``succeeded`` already sees the rechecked PPU."""
        if record.get("state") == "succeeded":
            if self.operation_gate.transition("BOOTING", reason="deployment succeeded",
                                              owner_id=owner_id) is not None:
                receipt = _restart_receipt(self.bootstrap_paths) or {}
                if receipt.get("state") != "scheduled":   # a restarted Bootstrap runs POST
                    # Restarted services may still be starting: the monitor
                    # keeps retrying POST until the BOOTING timeout.
                    self.run_post_transition(expect="BOOTING", starting=True,
                                             finished=record)
        else:
            self.operation_gate.transition("RECOVERY", owner_id=owner_id,
                                           reason="deployment " + str(record.get("state")))
        _atomic_json(self.bootstrap_paths.deployment_record, record)

    def operation_status(self) -> dict[str, Any]:
        """The one external ``operation_state``. PROGRAMMING is IDLE while the
        Runtime holds its Reservation or execution lease (cached observation;
        admission itself never relies on it)."""
        record = self.operation_gate.read()
        state = record["operation_state"] if record else "BOOTING"
        runtime = self.last_runtime or {}
        if state == "IDLE" and runtime.get("state") == "BUSY":
            state = "PROGRAMMING"
        owner = (record or {}).get("owner") or {}
        return {
            "schema": self.operations.OPERATION_STATE_SCHEMA,
            "operation_state": state,
            "reason": (record or {}).get("reason"),
            "since_epoch_s": (record or {}).get("since_epoch_s"),
            "deployment": ({"kind": owner.get("kind"), "force": owner.get("force") is True,
                            "upload_id": owner.get("upload_id")} if state == "DEPLOYMENT" else None),
            "runtime_admission": self.last_runtime,
            "post": self.last_post,
        }

    def _post_transactions(self, checks: list[dict[str, Any]], finished: dict[str, Any] | None) -> None:
        paths, check = self.bootstrap_paths, _post_checker(checks)
        # Deployment Journal: no in-flight or unresolved transaction.
        try:
            record = finished or _deployment_api_record(paths)
            unresolved = (record is not None and record["state"]
                          in DEPLOYMENT_API_IN_FLIGHT_STATES | {"recovery_required"})
            check("deployment_journal", "FAIL" if unresolved or self._bootstrap_recovery_required()
                  else "PASS", {"api_state": (record or {}).get("state"),
                                "coordinator_safe": not self._bootstrap_recovery_required()})
        except BootstrapServiceError as exc:
            check("deployment_journal", "UNKNOWN", str(exc))
        receipt = _restart_receipt(paths) or {}
        check("bootstrap_activation", "FAIL" if receipt.get("state") in {"failed", "scheduled"}
              else "PASS", receipt.get("state"))

    def _post_live_state(self, checks: list[dict[str, Any]]) -> None:
        paths, check = self.bootstrap_paths, _post_checker(checks)
        # Previous Job / Reservation through the Runtime's own admission lock.
        runtime = self._runtime_admission()
        self.last_runtime = runtime
        check("runtime_admission", {"IDLE": "PASS", "BUSY": "PASS", "DOWN": "ABSENT"}.get(
            runtime["state"], "FAIL"), runtime)
        # Service readiness + Controller Authentication readiness (G13 bound
        # to this Bootstrap identity) - the existing read-only GET checker.
        host, port = self.server_address[:2]
        local = "127.0.0.1" if host in ("0.0.0.0", "") else host   # same device, same address
        try:
            readiness = _readiness_module().check(
                f"http://{local}:{paths.gateway_port}", f"http://{local}:{port}", timeout_s=5.0)
            check("service_readiness", "PASS", readiness.get("g13"))
        except Exception as exc:  # noqa: BLE001 - any failure is not readiness
            check("service_readiness", "FAIL", f"{type(exc).__name__}: {str(exc)[:200]}")
        controller_state = self.engine.public_status(
            self.controller_module.boot_clock()).get("controller_state")
        check("controller_authentication",
              "PASS" if controller_state in {"NORMAL", "RECOVERY_ONLY"}
              else "ABSENT" if controller_state == "UNENROLLED" else "FAIL",
              controller_state, required=controller_state not in {"UNENROLLED"})
        # Shared hardware safety only: the Site Worker itself refuses a sealed
        # Site, and the others go on (#1956).
        blockers = self._safety_probe().extra_blockers()
        check("site_safety", "FAIL" if blockers else "PASS",
              {"blockers": blockers,
               "electrical_safe_off": "NOT_CLAIMED_HOST_OBSERVATION"})

    def power_on_self_test(self, finished: dict[str, Any] | None = None) -> dict[str, Any]:
        """M2 POST: aggregate the EXISTING checks into one result.

        Host observation only: PASS never claims FPGA, Site electrical or
        SAFE_OFF qualification. Every check distinguishes PASS, FAIL, ABSENT
        and UNKNOWN; a required check passes only on positive evidence.
        ``finished``: the terminal API record being published by
        ``_finish_deployment`` (the journal still holds its in-flight copy).
        """
        gate = self.operation_gate.read() or {}
        since = (gate.get("since_epoch_s")
                 if gate.get("operation_state") in {"RECOVERY", "BOOTING"} else None)
        if since is not None and self._recovery_basis is not None:
            # In one RECOVERY or BOOTING, the same failed observations already
            # prove the same FAIL: keep it without repeating the inventory
            # (hashes, systemctl). Leaving either always needs the full POST below.
            now: list[dict[str, Any]] = []
            self._post_transactions(now, finished)
            self._post_live_state(now)
            if (since, _post_blockers(now)) == self._recovery_basis:
                return self.last_post or {}
        self._recovery_basis = None
        paths = self.bootstrap_paths
        checks: list[dict[str, Any]] = []
        check = _post_checker(checks)
        self._post_transactions(checks, finished)
        light = list(checks)
        # Software Identity / Integrity, Programming Engine and FPGA status
        # from the one Coordinator inventory (no second registry).
        try:
            target = _trusted_package_target(paths)
        except (BootstrapServiceError, OSError, ValueError):
            target = None
        inventory = _platform_inventory(paths, target, None)
        components = {item.get("id"): item for item in inventory.get("components") or []
                      if isinstance(item, dict)}
        release = components.get("runtime-release") or {}
        check("software_identity",
              "ABSENT" if not release.get("installed")
              else "FAIL" if release.get("integrity") == "FAILED" else "PASS",
              {"release": release.get("version"), "integrity": release.get("integrity")})
        plane = components.get("bootstrap-control-plane") or {}
        check("control_plane_integrity", "FAIL" if plane.get("integrity") == "FAILED" else
              "PASS" if plane.get("integrity") == "VERIFIED" else "NOT_VERIFIED",
              plane.get("detail"), required=plane.get("integrity") == "FAILED")
        engine = components.get("openocd-engine") or {}
        check("programming_engine", "PASS" if engine.get("integrity") == "VERIFIED"
              else "ABSENT" if not engine.get("installed") else "FAIL",
              engine.get("detail") or engine.get("version"), required=False)
        fpga = next((item for item in components.values()
                     if str(item.get("id", "")).startswith("fpga")
                     and "loaded_image" in item), {})
        check("fpga_status", "NOT_VERIFIED", {"loaded_image": fpga.get("loaded_image"),
                                              "physical": "NOT_RUN"}, required=False)
        for item in inventory.get("compatibility") or []:
            if item.get("check") in {"site_worker_protocol", "site_adapter_driver_abi"}:
                check(item["check"], item.get("result", "UNKNOWN"), item.get("detail"))
        live: list[dict[str, Any]] = []
        self._post_live_state(live)
        checks.extend(live)
        blockers = _post_blockers(light + live)
        if since is not None and blockers:
            self._recovery_basis = (since, blockers)
        failed = [item["check"] for item in _post_blockers(checks)]
        return {"schema": POST_SCHEMA, "result": "FAIL" if failed else "PASS",
                "failed": failed, "checks": checks, "observed_at_epoch_s": time.time()}

    def run_post_transition(self, *, expect: str, starting: bool = False,
                            finished: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """BOOTING/RECOVERY + POST: PASS -> IDLE (RECOVERY passes via BOOTING);
        FAIL or an exception -> RECOVERY. Only from the expected state.
        ``starting``: within the BOOTING timeout a failure of only the
        still-starting services keeps BOOTING (retried next step)."""
        with self.post_lock:
            record = self.operation_gate.read()
            if (record["operation_state"] if record else "BOOTING") != expect:
                # Another POST already moved the state (a monitor step queued behind
                # a deployment's own POST): a stale POST is neither run nor published.
                return None
            if (expect == "BOOTING" and finished is None and self.deployment_thread is not None
                    and self.deployment_thread.is_alive()):
                # Between a deployment's BOOTING and its terminal record the journal
                # still says in-flight. Its worker runs the POST; the monitor goes
                # on after the worker ended (#2024 F2).
                return None
            try:
                post = dict(self.post_runner() if self.post_runner
                            else self.power_on_self_test(finished))
            except Exception as exc:  # noqa: BLE001 - POST timeout/crash is FAIL
                self._recovery_basis = None
                post = {"schema": POST_SCHEMA, "result": "FAIL",
                        "failed": ["post_execution"], "detail": f"{type(exc).__name__}: {exc}"}
            self.last_post = post
            passed = post.get("result") == "PASS"
            if (not passed and starting and expect == "BOOTING"
                    and set(post.get("failed") or ["post_execution"]) <= POST_STARTING_CHECKS):
                return None
            if expect == "RECOVERY":
                if not passed or self.operation_gate.transition(
                        "BOOTING", reason="automatic recovery", expect="RECOVERY") is None:
                    return None
                expect = "BOOTING"
            return self.operation_gate.transition(
                "IDLE" if passed else "RECOVERY", expect=expect,
                reason="POST PASS" if passed else "POST FAIL: " + ",".join(post.get("failed") or []))

    def reconcile_operation_state(self) -> None:
        """One monitor step: bound every non-IDLE state; never assume SAFE_OFF."""
        gate, record = self.operation_gate, self.operation_gate.read()
        state = record["operation_state"] if record else "BOOTING"
        runtime = self._runtime_admission()
        self.last_runtime = runtime
        now = time.time()
        if state == "BOOTING":
            receipt = _restart_receipt(self.bootstrap_paths) or {}
            if receipt.get("state") == "scheduled":
                restart_paths = self.operations.DeploymentPaths(
                    bootstrap_state_root=self.bootstrap_paths.state_root,
                    product_root=self.bootstrap_paths.product_root)
                self.operations.BootstrapRestart(restart_paths).reconcile_started()
            # A scheduled Bootstrap restart re-enters BOOTING itself; neither
            # it nor a slow start may hold BOOTING past the timeout.
            starting = now - ((record or {}).get("since_epoch_s") or now) < BOOTING_TIMEOUT_S
            if not starting or (_restart_receipt(self.bootstrap_paths) or {}).get("state") != "scheduled":
                self.run_post_transition(expect="BOOTING", starting=starting)
        elif state == "IDLE":
            if runtime["state"] not in {"IDLE", "BUSY"}:
                gate.transition("RECOVERY", expect="IDLE",
                                reason="Runtime admission " + runtime["state"])
        elif state == "DEPLOYMENT":
            owner = (record or {}).get("owner") or {}
            ours = owner.get("pid") == os.getpid() and self.operations.owner_alive(owner)
            if not self.operations.owner_alive(owner):
                gate.transition("RECOVERY", owner_id=owner.get("id"),
                                reason="deployment owner process ended")
            elif ours and not (self.deployment_thread is not None and self.deployment_thread.is_alive()):
                # Upload or B2 admission without a running transaction: nothing
                # executed, so expiry rechecks (BOOTING) instead of RECOVERY.
                progress = (record or {}).get("progress_epoch_s") or 0
                since = (record or {}).get("since_epoch_s") or 0
                if now - progress >= DEPLOYMENT_IDLE_EXPIRY_S or now - since >= DEPLOYMENT_MAX_EXPIRY_S:
                    with self.mutation_lock:
                        if not (self.deployment_thread is not None and self.deployment_thread.is_alive()):
                            gate.transition("BOOTING", owner_id=owner.get("id"),
                                            reason="deployment ownership expired without execution")
        elif state == "RECOVERY" and time.monotonic() - self._last_recovery_post >= RECOVERY_POST_RETRY_S:
            self._last_recovery_post = time.monotonic()
            with self.mutation_lock:
                if not (self.deployment_thread is not None and self.deployment_thread.is_alive()):
                    _settle_activated_bundle(self.bootstrap_paths,
                                             _deployment_api_record(self.bootstrap_paths),
                                             self._settle_refused)
            self.run_post_transition(expect="RECOVERY")

    def start_operation_monitor(self) -> None:
        """POWER ON -> BOOTING, rebuilt from durable evidence (not a stale
        flag); a live device-local repair keeps its DEPLOYMENT."""
        gate = self.operation_gate
        with gate.locked():
            current = gate.read()
            if not (current and current["operation_state"] == "DEPLOYMENT"
                    and self.operations.owner_alive(current.get("owner"))):
                gate._write("BOOTING", reason="bootstrap start")

        def loop() -> None:
            while not self.monitor_stop.wait(OPERATION_MONITOR_INTERVAL_S):
                try:
                    self.reconcile_operation_state()
                except Exception as exc:  # noqa: BLE001 - keep the authority alive
                    sys.stderr.write(f"plasma-bootstrap operation monitor: {type(exc).__name__}: {exc}\n")

        threading.Thread(target=loop, name="plasma-operation-state", daemon=True).start()

    def prune_stale_uploads(self) -> list[str]:
        """Upload retention before a new upload; never blocks the upload.

        Caller holds ``mutation_lock``. A running deployment skips the prune.
        """
        if self.deployment_thread is not None and self.deployment_thread.is_alive():
            return []
        try:
            return prune_uploads(self.bootstrap_paths)
        except Exception as exc:  # retention must never fail an upload
            sys.stderr.write(f"plasma-bootstrap upload prune skipped: {type(exc).__name__}: {exc}\n")
            return []

    def start_controller_services(self) -> None:
        """Admission socket for the Gateway (G13) and, when the board profile
        enables it, the PS-GPIO enrollment button watcher."""
        module = self.controller_module
        try:
            self.admission_server = (module.WindowsAdmissionServer(
                                         self.engine, self.bootstrap_paths.mock_windows_instance)
                                     if sys.platform == "win32" else
                                     module.AdmissionServer(self.bootstrap_paths.admission_socket,
                                                            self.engine))
        except OSError as exc:
            # Gateway writes then fail closed (503); Bootstrap recovery stays reachable.
            sys.stderr.write(f"plasma-controller admission socket unavailable: {exc}\n")
        else:
            threading.Thread(target=self.admission_server.serve_forever,
                             name="plasma-controller-admission", daemon=True).start()
        profile_path = self.bootstrap_paths.button_profile
        if not profile_path.exists():
            return
        try:
            profile = module.ButtonProfile.load(profile_path)
            if not profile.enabled:
                sys.stderr.write("plasma-enrollment button disabled: "
                                 f"{profile.disabled_reason or 'board profile'}\n")
                return
            line = module.SysfsGpioInput(profile)
        except Exception as exc:  # never arm on an untrusted/absent profile or line
            sys.stderr.write(f"plasma-enrollment button unavailable: {type(exc).__name__}: {exc}\n")
            return
        self.engine.button_enabled = True
        self.button_watcher = module.ButtonWatcher(self.engine, line, profile)
        self.button_watcher.start()

    def server_close(self) -> None:
        self.monitor_stop.set()
        if self.admission_server is not None:
            self.admission_server.shutdown()
            self.admission_server.server_close()
        if self.button_watcher is not None:
            self.button_watcher.stopped.set()
        super().server_close()

    def _local_device_id(self) -> str:
        """Device identity from the sibling factory script (never request data)."""
        identity = _load_script(Path(__file__).with_name("ppu-bootstrap.py"),
                                "plasma_ppu_bootstrap_device_identity")
        try:
            return identity._machine_device_id(self.bootstrap_paths.machine_id_path)
        except Exception as exc:
            raise BootstrapServiceError("bootstrap device identity is unavailable") from exc

    def device_id(self) -> str:
        try:
            return self.base_module._machine_device_id(self.bootstrap_paths.machine_id_path)
        except Exception as exc:
            raise BootstrapServiceError("bootstrap device identity is unavailable") from exc

    def admit_package(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Receive -> verify -> plan only. NEVER dispatch the runtime Installer.

        Requires an explicit owner ``bundle.admit`` authorization bound to
        this device, the committed upload and its exact SHA256.
        """
        if set(body) != {"kind", "upload_id", "authorization"}:
            raise BootstrapServiceError("PACKAGE_REQUEST_FIELDS_DENIED")
        kind, upload_id = body["kind"], body["upload_id"]
        if type(kind) is not str or kind != "bundle":
            raise BootstrapServiceError("PACKAGE_KIND_DENIED")
        if type(upload_id) is not str or not UPLOAD_ID_RE.fullmatch(upload_id):
            raise BootstrapServiceError("PACKAGE_UPLOAD_ID_DENIED")
        with self.mutation_lock:
            if self._deployment_running():
                raise BootstrapServiceError("another deployment is already running")
            # B2 is non-executing: it is admitted like any deployment step and
            # gives the PPU back unchanged. B3 is admitted again on its own.
            owner = self.admit_operation(upload_id=upload_id)
            try:
                return self._admit_package_locked(body, upload_id)
            finally:
                self.operation_gate.release(owner["id"])

    def _admit_package_locked(self, body: Mapping[str, Any], upload_id: str) -> dict[str, Any]:
        previous = _deployment_api_record(self.bootstrap_paths)
        if previous is not None and previous["state"] in DEPLOYMENT_API_IN_FLIGHT_STATES | {"recovery_required"}:
            raise BootstrapServiceError("previous deployment not safe for package admission")
        _admit_coordinator_journal(self.bootstrap_paths)
        upload = _upload_paths(self.bootstrap_paths, upload_id)
        meta = _read_json(upload.meta)
        if (meta.get("state") != "committed"
                or meta.get("upload_id") != upload_id
                or type(meta.get("sha256")) is not str
                or not HEX64_RE.fullmatch(meta["sha256"])):
            raise BootstrapServiceError("PACKAGE_UPLOAD_NOT_COMMITTED")
        owner = _owner_operation(
            self.bootstrap_paths, body["authorization"], action="bundle.admit",
            subject_sha256=meta["sha256"], transaction_id=upload_id,
        )
        target = _trusted_package_target(self.bootstrap_paths)
        # Bundle v3 verification and qualification have ONE domain
        # owner. The API only supplies trusted upload/owner context.
        deployment = _load_script(
            Path(__file__).with_name("ppu-bootstrap-deployment.py"),
            "plasma_ppu_b2_deployment_engine",
        )
        try:
            plan = deployment.DeploymentCoordinator.qualify_bundle_v3_admission(
                upload.committed, expected_sha256=meta["sha256"],
                target_profile=target,
            )
        except (deployment.BundleV3AdmissionVerificationDenied,
                deployment.BundleV3AdmissionQualificationDenied) as exc:
            raise BootstrapServiceError(str(exc)) from exc
        fpga_qualification = plan["fpga_qualification"]
        if plan["archive_sha256"] != owner["subject_sha256"]:
            raise BootstrapServiceError("OWNER_AUTHORIZATION_SUBJECT_MISMATCH")
        plan["owner_authorization"] = owner
        transaction_id = uuid.uuid4().hex
        now = time.time()
        record = {
            "schema_version": 1,
            "transaction_id": transaction_id,
            "state": "admitted",
            "upload_id": upload_id,
            "started_at_epoch_s": now,
            "updated_at_epoch_s": now,
            "error_code": None,
            "error": None,
            "result": {
                "result": "PASS",
                "stage": "package_admission_only",
                "owner_authorized": True,
                "fpga_static_qualification": (
                    "NOT_APPLICABLE" if fpga_qualification is None
                    else fpga_qualification["result"]),
                # B2 PASS is NOT execution, FPGA load or Identity readback.
                "fpga_loaded": False,
                "identity_readback": "NOT_RUN",
                "install_qualified": False,
                "plan": plan,
            },
        }
        _atomic_json(self.bootstrap_paths.deployment_record, record)
        return record

    def start_bundle_install(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """B3 only for the CURRENT B2 admission and a fresh owner install action."""
        if (type(body) is not dict
                or set(body) != {"kind", "upload_id", "mode", "fpga_load", "authorization"}
                or body["kind"] != "bundle" or type(body["fpga_load"]) is not bool
                or type(body["mode"]) is not str or body["mode"] not in {"activate", "stage_only"}
                or (body["mode"] == "stage_only" and body["fpga_load"])):
            raise BootstrapServiceError("B3_INSTALL_REQUEST_FIELDS_DENIED")
        fpga_load = body["fpga_load"]
        mode = body["mode"]
        upload_id = body["upload_id"]
        if type(upload_id) is not str or not UPLOAD_ID_RE.fullmatch(upload_id):
            raise BootstrapServiceError("B3_UPLOAD_ID_INVALID")
        with self.mutation_lock:
            if self._deployment_running():
                raise BootstrapServiceError("B3_DEPLOYMENT_ALREADY_RUNNING")
            owner = self.admit_operation(upload_id=upload_id)
            try:
                return self._start_bundle_install_locked(body, owner, upload_id, fpga_load, mode)
            except BaseException:
                self.operation_gate.release(owner["id"])
                raise

    def _start_bundle_install_locked(self, body: Mapping[str, Any], owner_record: Mapping[str, Any],
                                     upload_id: str, fpga_load: bool, mode: str) -> dict[str, Any]:
        earlier = _deployment_api_record(self.bootstrap_paths)
        if (earlier is None or earlier.get("state") != "admitted"
                or earlier.get("upload_id") != upload_id):
            raise BootstrapServiceError("B3_MATCHING_B2_ADMISSION_REQUIRED")
        admitted_at = earlier.get("started_at_epoch_s")
        age = time.time() - admitted_at if type(admitted_at) in (int, float) else -1
        if not 0 <= age <= B2_ADMISSION_TTL_S:
            raise BootstrapServiceError("B3_B2_ADMISSION_EXPIRED")
        result = earlier.get("result")
        plan = result.get("plan") if type(result) is dict else None
        policy = _trusted_b3_install_policy(self.bootstrap_paths)
        trusted_target = _trusted_package_target(self.bootstrap_paths)
        if (type(plan) is not dict
                or result.get("stage") != "package_admission_only"
                or plan.get("bundle_schema") != "plasma.ppu.bundle.v3"
                or plan.get("kind") != "bundle"
                or type(plan.get("archive_sha256")) is not str
                or not HEX64_RE.fullmatch(plan["archive_sha256"])
                or type(plan.get("packages")) is not list
                or not plan["packages"]
                or plan.get("target") != trusted_target
                or plan.get("requested_actions") != policy["actions"]
                or result.get("owner_authorized") is not True
                or type(plan.get("owner_authorization")) is not dict
                or plan["owner_authorization"].get("subject_sha256") != plan["archive_sha256"]):
            raise BootstrapServiceError("B3_ADMISSION_NOT_QUALIFIED")
        upload = _upload_paths(self.bootstrap_paths, upload_id)
        metadata = _read_json(upload.meta)
        if (metadata.get("state") != "committed"
                or metadata.get("upload_id") != upload_id
                or metadata.get("sha256") != plan["archive_sha256"]
                or not upload.committed.is_file()
                or upload.committed.is_symlink()
                or _sha256(upload.committed) != plan["archive_sha256"]):
            raise BootstrapServiceError("B3_UPLOADED_ARCHIVE_CHANGED")
        # A fresh, B3-specific owner authorization bound to THIS device,
        # these exact bytes and the CURRENT B2 transaction. The B2 receipt
        # is never accepted as install authority.
        owner = _owner_operation(
            self.bootstrap_paths, body["authorization"],
            action=("bundle.activate-fpga-load" if fpga_load else
                    "bundle.activate" if mode == "activate" else "bundle.install"),
            subject_sha256=plan["archive_sha256"],
            transaction_id=earlier["transaction_id"],
        )
        deployment = _load_script(
            Path(__file__).with_name("ppu-bootstrap-deployment.py"),
            "plasma_ppu_b3_deployment_engine",
        )
        try:
            reverified_plan = deployment.DeploymentCoordinator.qualify_bundle_v3_admission(
                upload.committed, expected_sha256=plan["archive_sha256"],
                target_profile=trusted_target,
            )
        except deployment.BundleV3AdmissionVerificationDenied as exc:
            raise BootstrapServiceError("B3_BUNDLE_REVERIFY_DENIED") from exc
        except deployment.BundleV3AdmissionQualificationDenied as exc:
            raise BootstrapServiceError("B3_FPGA_QUALIFICATION_DENIED") from exc
        # Re-qualification must match B2 for the exact uploaded archive.
        if ("fpga_qualification" not in plan or
                plan["fpga_qualification"] != reverified_plan["fpga_qualification"]):
            raise BootstrapServiceError("B3_FPGA_QUALIFICATION_CHANGED")
        has_fpga_image = any(
            type(item) is dict and item.get("kind") == "fpga-image"
            for item in plan["packages"])
        if fpga_load and not has_fpga_image:
            raise BootstrapServiceError("B3_FPGA_LOAD_REQUIRES_FPGA_IMAGE")
        if mode not in policy["modes"]:
            raise BootstrapServiceError("B3_MODE_POLICY_DENIED")
        previous_coordinator = _admit_coordinator_journal(self.bootstrap_paths)
        transaction_id = uuid.uuid4().hex

        def stored() -> tuple[str | None, str | None]:
            paths = self.bootstrap_paths
            return _file_sha256(paths.coordinator_journal), _active_set_sha256(paths)

        before = stored()
        record = {
            "schema_version": 1, "transaction_id": transaction_id,
            "state": "queued", "upload_id": upload_id,
            "started_at_epoch_s": time.time(),
            "updated_at_epoch_s": time.time(),
            "error_code": None, "error": None, "result": None,
            "mode": mode, "fpga_load": fpga_load,
            "admission_transaction_id": earlier["transaction_id"],
            "owner_authorization": owner,
        }
        # What bundle.install.reconcile compares later. An engine without the
        # late-start check makes these values no proof, so none are kept. Asked
        # is the very file the installation runs, not the one beside this service.
        script = self.bootstrap_paths.deployment_engine_script
        if script.is_file() and getattr(_cached_script(script, "plasma_ppu_installing_engine"),
                                        "INSTALL_REQUIRES_LIVE_API_RECORD", False) is True:
            record.update(previous_coordinator_sha256=before[0], previous_active_set_sha256=before[1])
        _atomic_json(self.bootstrap_paths.deployment_record, record)
        previous_id = previous_coordinator["transaction_id"] if previous_coordinator else None

        def worker() -> None:
            record["state"] = "running"
            record["updated_at_epoch_s"] = time.time()
            _atomic_json(self.bootstrap_paths.deployment_record, record)
            try:
                runner = getattr(self, "bundle_install_runner", run_bundle_install_subprocess)
                evidence = dict(runner(
                    self.bootstrap_paths, upload_id,
                    {"api_transaction_id": transaction_id,
                     "archive_sha256": plan["archive_sha256"],
                     "target": dict(trusted_target),
                     "mode": mode, "fpga_load": fpga_load},
                ))
                correlation = _reconcile_b3_install_result(
                    self.bootstrap_paths, api_transaction_id=transaction_id,
                    previous_coordinator_id=previous_id,
                    runner_result=evidence, fpga_load=fpga_load,
                    mode=mode,
                )
            except Exception as exc:
                known = _b3_known_failure(
                    self.bootstrap_paths, api_transaction_id=transaction_id,
                    previous_coordinator_id=previous_id,
                )
                if known is not None:
                    record["state"] = "failed"
                    record["error_code"] = known["error_code"]
                    record["error"] = known["coordinator_state"]
                    storage = known.pop("storage", None)
                    record["result"] = {"result": "FAIL", "coordinator_receipt": known,
                                        **({"storage": storage} if storage else {})}
                elif isinstance(exc, B3NotStarted) and stored() == before:
                    record["state"] = "failed"
                    record["error_code"] = B3_NOT_STARTED_CODE
                    record["error"] = str(exc)
                    record["result"] = None
                else:
                    record["state"] = "recovery_required"
                    record["error_code"] = "b3_install_outcome_unreconciled"
                    record["error"] = type(exc).__name__
                    record["result"] = None
            else:
                record["state"] = "succeeded"
                record["result"] = {**evidence, "coordinator_receipt": correlation}
            record["updated_at_epoch_s"] = time.time()
            self._finish_deployment(record, owner_record["id"])

        self._start_worker(worker, owner_record["id"], transaction_id)
        return record

    def _run_fpga_plan(self, paths: ServicePaths, request: Mapping[str, Any]) -> dict[str, Any]:
        """The Coordinator's read-only plan in this process (no new Python).

        Only while the installed control plane is proven and still the one this
        service started with. Otherwise, and on native Windows, the plan stays
        the Engine CLI's, in a process of its own.

        The caller waits no longer than it did for that process. A thread cannot
        be killed: a plan over its time is refused, its late answer is never
        used, and as long as it hangs every further plan is the CLI's again. So
        there is never more than one such thread. It only reads and holds
        neither the operation gate nor the deployment lock.
        """
        hanging = self.fpga_plan_thread is not None and self.fpga_plan_thread.is_alive()
        if (paths.mock_windows_instance is not None or hanging
                or self.control_plane_digest is None
                or _control_plane_digest(paths) != self.control_plane_digest):
            return run_fpga_resolve_subprocess(paths, request)
        requirement = _fpga_resolve_request(paths, request)
        target = {key: request["target"][key] for key in ("board", "fpga_part")}
        answer: list[tuple[float, Any]] = []

        def plan() -> None:
            try:
                result = _read_only_coordinator(paths).plan_job_fpga(requirement, target=target)
                answer.append((time.monotonic(), result))
            except Exception as exc:  # noqa: BLE001 - no answer is a refused plan
                sys.stderr.write(f"plasma-bootstrap FPGA plan failed: {type(exc).__name__}\n")

        thread = threading.Thread(target=plan, name="plasma-bootstrap-fpga-plan", daemon=True)
        deadline = time.monotonic() + FPGA_PLAN_TIMEOUT_S
        self.fpga_plan_thread = thread
        thread.start()
        thread.join(FPGA_PLAN_TIMEOUT_S)
        if thread.is_alive() or (answer and answer[0][0] > deadline):
            sys.stderr.write("plasma-bootstrap FPGA plan exceeded its time limit\n")
            raise BootstrapServiceError("FPGA_RESOLVE_PLAN_TIMEOUT")
        if not answer or type(answer[0][1]) is not dict:
            raise BootstrapServiceError("FPGA_RESOLVE_PLAN_FAILED")
        if _control_plane_digest(paths) != self.control_plane_digest:
            raise BootstrapServiceError("FPGA_RESOLVE_CONTROL_PLANE_CHANGED")
        return answer[0][1]

    def plan_job_fpga(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """ADR-0004 PLAN: the Coordinator's read-only resolution for one Job.

        Only a ``switch`` is persisted (state ``fpga_planned``), as the plan an
        owner authorizes next; ``reuse``/``refuse`` answer without clobbering
        the last real deployment record.
        """
        if set(body) != {"kind", "requirement"}:
            raise BootstrapServiceError("FPGA_RESOLVE_REQUEST_FIELDS_DENIED")
        requirement = _fpga_requirement(body["requirement"])
        with self.mutation_lock:
            if self._deployment_running():
                raise BootstrapServiceError("FPGA_RESOLVE_DEPLOYMENT_RUNNING")
            previous = _deployment_api_record(self.bootstrap_paths)
            if (previous is not None and previous["state"]
                    in DEPLOYMENT_API_IN_FLIGHT_STATES | {"recovery_required"}):
                raise BootstrapServiceError("FPGA_RESOLVE_PREVIOUS_DEPLOYMENT_NOT_SAFE")
            _admit_coordinator_journal(self.bootstrap_paths)
            runner = getattr(self, "fpga_resolve_runner", self._run_fpga_plan)
            plan = _fpga_plan(runner(self.bootstrap_paths, {
                "requirement": requirement,
                "target": _trusted_package_target(self.bootstrap_paths)}), requirement)
            now = time.time()
            record = {
                "schema_version": 1, "transaction_id": uuid.uuid4().hex,
                "kind": FPGA_RESOLVE_KIND,
                "state": {"switch": "fpga_planned", "reuse": "fpga_reused",
                          "refuse": "fpga_refused"}[plan["decision"]],
                "upload_id": None, "started_at_epoch_s": now, "updated_at_epoch_s": now,
                "error_code": None, "error": None,
                "result": {"stage": "fpga_resolution_plan", "plan": plan},
            }
            if plan["decision"] == "switch":
                _atomic_json(self.bootstrap_paths.deployment_record, record)
            return record

    def start_fpga_resolve(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """ADR-0004 EXECUTE: only the CURRENT ``switch`` plan, with a fresh owner
        ``bundle.activate-fpga-load`` bound to its Set SHA and plan transaction."""
        if (set(body) != {"kind", "plan_transaction_id", "authorization"}
                or type(body["plan_transaction_id"]) is not str
                or not UPLOAD_ID_RE.fullmatch(body["plan_transaction_id"])):
            raise BootstrapServiceError("FPGA_RESOLVE_REQUEST_FIELDS_DENIED")
        plan_tx = body["plan_transaction_id"]
        with self.mutation_lock:
            if self._deployment_running():
                raise BootstrapServiceError("FPGA_RESOLVE_DEPLOYMENT_RUNNING")
            operation = self.admit_operation(kind="fpga")
            try:
                return self._start_fpga_resolve_locked(body, plan_tx, operation)
            except BaseException:
                self.operation_gate.release(operation["id"])
                raise

    def _start_fpga_resolve_locked(self, body: Mapping[str, Any], plan_tx: str,
                                   operation: Mapping[str, Any]) -> dict[str, Any]:
        earlier = _deployment_api_record(self.bootstrap_paths)
        if (earlier is None or earlier.get("kind") != FPGA_RESOLVE_KIND
                or earlier.get("state") != "fpga_planned"
                or earlier.get("transaction_id") != plan_tx):
            raise BootstrapServiceError("FPGA_RESOLVE_MATCHING_PLAN_REQUIRED")
        planned_at = earlier.get("started_at_epoch_s")
        age = time.time() - planned_at if type(planned_at) in (int, float) else -1
        if not 0 <= age <= B2_ADMISSION_TTL_S:
            raise BootstrapServiceError("FPGA_RESOLVE_PLAN_EXPIRED")
        result = earlier.get("result")
        plan = result.get("plan") if type(result) is dict else None
        if (type(plan) is not dict or result.get("stage") != "fpga_resolution_plan"
                or plan.get("decision") != "switch"
                or type(plan.get("asset_set_sha256")) is not str
                or not HEX64_RE.fullmatch(plan["asset_set_sha256"])):
            raise BootstrapServiceError("FPGA_RESOLVE_PLAN_NOT_QUALIFIED")
        requirement = _fpga_requirement(plan.get("requirement"))
        # A fresh owner authorization bound to THIS device, the planned
        # Library Set and the CURRENT plan transaction.
        owner = _owner_operation(
            self.bootstrap_paths, body["authorization"],
            action="bundle.activate-fpga-load",
            subject_sha256=plan["asset_set_sha256"], transaction_id=plan_tx,
        )
        # The same generic device B3 enablement the Root bundle-load needs.
        _trusted_b3_install_policy(self.bootstrap_paths)
        trusted_target = _trusted_package_target(self.bootstrap_paths)
        previous_coordinator = _admit_coordinator_journal(self.bootstrap_paths)
        previous_id = previous_coordinator["transaction_id"] if previous_coordinator else None
        transaction_id = uuid.uuid4().hex
        now = time.time()
        record = {
            "schema_version": 1, "transaction_id": transaction_id,
            "kind": FPGA_RESOLVE_KIND, "state": "queued", "upload_id": None,
            "started_at_epoch_s": now, "updated_at_epoch_s": now,
            "error_code": None, "error": None, "result": None,
            "plan_transaction_id": plan_tx, "plan": plan,
            "owner_authorization": owner, "boot_id": self.engine.boot_id,
        }
        _atomic_json(self.bootstrap_paths.deployment_record, record)

        journal_before = _file_sha256(self.bootstrap_paths.coordinator_journal)

        def worker() -> None:
            record["state"] = "running"
            record["updated_at_epoch_s"] = time.time()
            _atomic_json(self.bootstrap_paths.deployment_record, record)
            try:
                runner = getattr(self, "fpga_resolve_runner", run_fpga_resolve_subprocess)
                evidence = dict(runner(self.bootstrap_paths, {
                    "requirement": requirement, "target": dict(trusted_target),
                    "switch_to": plan["asset_set_sha256"],
                    "api_transaction_id": transaction_id}))
                correlation = _reconcile_fpga_resolve_result(
                    self.bootstrap_paths, api_transaction_id=transaction_id,
                    previous_coordinator_id=previous_id, runner_result=evidence,
                    asset_set_sha256=plan["asset_set_sha256"])
            except Exception as exc:
                known = _b3_known_failure(
                    self.bootstrap_paths, api_transaction_id=transaction_id,
                    previous_coordinator_id=previous_id, kind=FPGA_RESOLVE_KIND,
                    states=FPGA_RESOLVE_KNOWN_FAILURE_STATES)
                if known is not None:
                    record["state"] = "failed"
                    record["error_code"] = known["error_code"]
                    record["error"] = known["coordinator_state"]
                    record["result"] = {"result": "FAIL", "coordinator_receipt": known}
                elif (isinstance(exc, BootstrapServiceError)
                      and _file_sha256(self.bootstrap_paths.coordinator_journal) == journal_before):
                    # The switch exited (no timeout) without ever journaling
                    # ``received``: the Root load runs only after it, so the
                    # PL was provably not touched (e.g. deployment.lock busy).
                    record["state"] = "failed"
                    record["error_code"] = "fpga_resolve_not_executed"
                    record["error"] = str(exc)
                    record["result"] = None
                else:
                    record["state"] = "recovery_required"
                    record["error_code"] = "fpga_resolve_outcome_unreconciled"
                    record["error"] = type(exc).__name__
                    record["result"] = None
            else:
                record["state"] = "succeeded"
                record["result"] = {**evidence, "coordinator_receipt": correlation}
            record["updated_at_epoch_s"] = time.time()
            self._finish_deployment(record, operation["id"])

        self._start_worker(worker, operation["id"], transaction_id)
        return record

    def start_deployment(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if type(body) is dict and body.get("kind") == FPGA_RESOLVE_KIND:
            if "plan_transaction_id" in body:
                return self.start_fpga_resolve(body)
            return self.plan_job_fpga(body)
        if type(body) is dict and body.get("kind") == "bundle":
            if "fpga_load" in body or "mode" in body:
                return self.start_bundle_install(body)
            return self.admit_package(body)
        force = type(body) is dict and body.get("force") is True
        if type(body) is dict and "force" in body and not force:
            raise BootstrapServiceError("force must be true when present")
        authorization = body.get("authorization") if type(body) is dict else None
        request = _deployment_request({key: value for key, value in body.items()
                                       if key not in ("force", "authorization")})
        if ((self.bootstrap_paths.product_root / "install/last-install.json").is_file()
                and {"ppu_id", "facility_id", "display_name"}.intersection(request)):
            raise BootstrapServiceError("Update uses existing PPU identity; first-install fields are refused")
        upload_id = request["upload_id"]
        upload = _upload_paths(self.bootstrap_paths, upload_id)
        meta = _read_json(upload.meta)
        if meta.get("state") != "committed":
            raise BootstrapServiceError("deployment upload is not committed")
        # #1817 P1: the release also replaces the Root FPGA code closure, so
        # every Runtime update carries the paired owner's explicit operation
        # over the exact bytes this PPU hashed (not publisher authenticity).
        owner_receipt = _owner_operation(
            self.bootstrap_paths, authorization, action="runtime.deploy",
            subject_sha256=meta.get("sha256"), transaction_id=upload_id)
        with self.mutation_lock:
            if self._deployment_running():
                raise BootstrapServiceError("another deployment is already running")
            owner = self.admit_operation(upload_id=upload_id, force=force)
            try:
                response = self._start_runtime_deployment_locked(owner, request, upload_id, force)
                response["owner_authorization"] = owner_receipt
                return response
            except BaseException:
                self.operation_gate.release(owner["id"])
                raise

    def _start_runtime_deployment_locked(self, owner: Mapping[str, Any], request: Mapping[str, Any],
                                         upload_id: str, force: bool) -> dict[str, Any]:
        existing = _deployment_api_record(self.bootstrap_paths)
        if existing is not None and existing["state"] in DEPLOYMENT_API_IN_FLIGHT_STATES:
            existing = _recover_interrupted_api_deployment(self.bootstrap_paths)
        superseded = None
        if existing is not None and existing["state"] == "recovery_required":
            # DPS-01 Force repairs an unresolved Runtime transaction with a
            # NEW verified transaction; the old record is kept verbatim.
            # An unresolved Bundle/FPGA (possible PL write) stays fenced.
            if not (force and _record_kind(existing) == "ppu-runtime"):
                raise BootstrapServiceError(
                    "previous deployment requires explicit recovery before another deployment"
                )
            superseded = _supersede_api_record(self.bootstrap_paths, existing)
        # Force: the Coordinator re-decides the shared journal under its
        # own lock (it may supersede only a Runtime transaction).
        previous_coordinator = (_read_coordinator_journal(self.bootstrap_paths) if force
                                else _admit_coordinator_journal(self.bootstrap_paths))
        transaction_id = uuid.uuid4().hex
        record = {
            "schema_version": 1,
            "transaction_id": transaction_id,
            "state": "queued",
            "upload_id": upload_id,
            "started_at_epoch_s": time.time(),
            "updated_at_epoch_s": time.time(),
            "error_code": None,
            "error": None,
            "result": None,
            "force": force,
        }
        if superseded is not None:
            record["superseded_deployment"] = superseded
        journal_before = _file_sha256(self.bootstrap_paths.coordinator_journal)
        current_before = _current_release_target(self.bootstrap_paths)
        record["previous_coordinator_sha256"] = journal_before
        record["previous_current_target"] = current_before
        if (self.bootstrap_paths.product_root / "install/last-install.json").is_file():
            base_paths = self.base_module.BootstrapPaths(
                self.bootstrap_paths.product_root, self.bootstrap_paths.state_root,
                self.bootstrap_paths.machine_id_path)
            previous_runtime = _runtime_deployment_state(
                self.bootstrap_paths, vars(self.base_module.inspect_runtime(base_paths)), existing)
            if (previous_runtime is not None and previous_runtime.get("state") == "succeeded"
                    and _file_sha256(self.bootstrap_paths.coordinator_journal) == journal_before
                    and _current_release_target(self.bootstrap_paths) == current_before):
                record["previous_runtime"] = previous_runtime
        _atomic_json(self.bootstrap_paths.deployment_record, record)

        def worker() -> None:
            record["state"] = "running"
            record["updated_at_epoch_s"] = time.time()
            _atomic_json(self.bootstrap_paths.deployment_record, record)
            try:
                # The public request is strictly normalized before this
                # internal correlation ID is added; clients cannot choose it.
                internal_request = {**request, "api_transaction_id": transaction_id}
                result = dict(self.deployment_runner(self.bootstrap_paths, upload_id, internal_request))
                receipt = _reconcile_runtime_result(
                    self.bootstrap_paths,
                    api_transaction_id=transaction_id,
                    previous_coordinator_id=(
                        previous_coordinator["transaction_id"] if previous_coordinator else None
                    ),
                    runner_result=result,
                )
            except DeploymentNotExecuted as exc:
                # Verification refusal: proven not executed only when the
                # Coordinator journal and the current release are unchanged.
                unchanged = (
                    _file_sha256(self.bootstrap_paths.coordinator_journal) == journal_before
                    and _current_release_target(self.bootstrap_paths) == current_before
                )
                record["state"] = "failed" if unchanged else "recovery_required"
                record["error_code"] = (KIT_PREINSTALL_REFUSED_CODE if unchanged
                                        else "coordinator_result_unreconciled")
                record["error"] = str(exc)
                record["result"] = ({"result": "FAIL", "storage": exc.storage}
                                    if unchanged and exc.storage else None)
            except Exception as exc:
                # A failed/ambiguous runner may already have activated a
                # release. Do not make this transaction retryable without
                # an authoritative matching Coordinator receipt.
                terminal = _coordinator_safe_failure(
                    self.bootstrap_paths, transaction_id,
                    previous_coordinator["transaction_id"] if previous_coordinator else None)
                record["state"] = "failed" if terminal else "recovery_required"
                record["error_code"] = (terminal["error_code"] if terminal
                                        else "coordinator_result_unreconciled")
                if terminal is None:
                    try:
                        os_journal = _read_coordinator_journal(self.bootstrap_paths)
                    except BootstrapServiceError:
                        os_journal = None
                    if (isinstance(os_journal, dict) and os_journal.get("kind") == "ppu-runtime"
                            and os_journal.get("module") == "os-provisioning"
                            and os_journal.get("api_transaction_id") == transaction_id
                            and os_journal.get("state") in {"staging", "verified", "recovery_required"}):
                        record["error_code"] = ("os_provisioning_mutation_unverified"
                                                if os_journal["state"] != "verified"
                                                else "post_os_provisioning_unreconciled")
                record["error"] = str(exc)
                record["result"] = ({"coordinator_receipt": terminal} if terminal else None)
            else:
                record["state"] = "succeeded"
                record["result"] = {**result, "coordinator_receipt": receipt}
            record["updated_at_epoch_s"] = time.time()
            self._finish_deployment(record, owner["id"])

        self._start_worker(worker, owner["id"], transaction_id)
        return record


# --- P0: explicit reconciliation of a Runtime deployment that DID activate ----
#
# ``coordinator_result_unreconciled`` means the API worker could not bind the
# runner result to the Coordinator receipt. The release may already be active.
# This operation never re-runs, re-sends or rolls back anything. It re-proves,
# under the API mutation lock AND the Coordinator's own flock, that the exact
# transaction activated and that the Runtime answers a G13-admitted request,
# then appends an evidence record and marks the API record ``reconciled``. The
# original error, the Coordinator journal and every receipt stay untouched.

RECONCILE_ACTION = "runtime.activation.reconcile"
RECONCILE_SCHEMA = "plasma.ppu.deployment-reconciliation.v1"
RECONCILE_ERROR_CODE = "coordinator_result_unreconciled"
RECONCILE_LOOPBACK_TARGET = "/api/engineering/diagnostics/loopback"
RECONCILE_LOOPBACK_MAX_AGE_S = 300.0
MAX_RECONCILE_LOOPBACK_BYTES = 64 * 1024
_GATEWAY_HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?\Z")
_COORDINATOR_TX_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_RELEASE_ID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,127}\Z")
RECONCILE_CRASH_POINTS = ("reconcile.after_evidence_record", "reconcile.after_coordinator_journal",
                          "reconcile.after_api_record")
# #2119: the second action, for a Bundle installation that changed no asset.
BUNDLE_RECONCILE_ACTION = "bundle.install.reconcile"
BUNDLE_RECONCILE_ERROR_CODES = frozenset({"b3_install_outcome_unreconciled", "interrupted_service_restart"})
BUNDLE_UNSTAGED_STATES = frozenset({"received", "verifying", "verified", "verify_failed"})


class ReconciliationDenied(BootstrapServiceError):
    """A reconciliation precondition failed. Nothing was written."""

    def __init__(self, code: str, detail: Any = None) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


def _deny(condition: bool, code: str, detail: Any = None) -> None:
    if not condition:
        raise ReconciliationDenied(code, detail)


def _current_release_target(paths: ServicePaths) -> str | None:
    """Where ``<product>/current`` points now (None if absent or unreadable)."""
    try:
        return os.readlink(paths.product_root / "current")
    except OSError:
        return None


def _file_sha256(path: Path) -> str | None:
    try:
        fd = _open(path, os.O_RDONLY | _NOFOLLOW | _CLOEXEC)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        return hashlib.sha256(stream.read(MAX_COORDINATOR_JOURNAL_BYTES + 1)).hexdigest()


def _active_set_sha256(paths: ServicePaths) -> str | None:
    return _file_sha256(paths.product_root / "assets/active.json")


def _gateway_get(host: str, port: int, path: str, timeout_s: float = 5.0) -> tuple[int, Any]:
    connection = http.client.HTTPConnection(host, port, timeout=timeout_s)
    try:
        connection.request("GET", path, headers={"Accept": "application/json"})
        response = connection.getresponse()
        raw = response.read(65537)
        status = response.status
    finally:
        connection.close()
    if len(raw) > 65536:
        return status, None
    try:
        return status, json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return status, None


def _validated_reconcile_request(body: Mapping[str, Any]) -> dict[str, Any]:
    _deny(set(body) == {"action", "transaction_id", "expected", "ps_loopback", "explicit_request"},
          "RECONCILE_REQUEST_FIELDS_DENIED")
    _deny(body["action"] == RECONCILE_ACTION, "RECONCILE_ACTION_DENIED")
    _deny(body["explicit_request"] is True, "RECOVERY_ACTION_NOT_REQUESTED")
    tx = body["transaction_id"]
    _deny(type(tx) is str and UPLOAD_ID_RE.fullmatch(tx) is not None, "RECONCILE_TRANSACTION_INVALID")
    expected = body["expected"]
    _deny(isinstance(expected, dict)
          and set(expected) == {"coordinator_transaction_id", "release_id", "artifact_sha256"},
          "RECONCILE_EXPECTED_FIELDS_DENIED")
    _deny(type(expected["coordinator_transaction_id"]) is str
          and _COORDINATOR_TX_RE.fullmatch(expected["coordinator_transaction_id"]) is not None
          and type(expected["release_id"]) is str
          and _RELEASE_ID_RE.fullmatch(expected["release_id"]) is not None
          and type(expected["artifact_sha256"]) is str
          and HEX64_RE.fullmatch(expected["artifact_sha256"]) is not None,
          "RECONCILE_EXPECTED_INVALID")
    proof = body["ps_loopback"]
    _deny(isinstance(proof, dict) and set(proof) == {"target", "response_base64"}
          and proof["target"] == RECONCILE_LOOPBACK_TARGET
          and type(proof["response_base64"]) is str,
          "RECONCILE_LOOPBACK_PROOF_INVALID")
    try:
        response = base64.b64decode(proof["response_base64"], validate=True)
    except (ValueError, binascii.Error):
        raise ReconciliationDenied("RECONCILE_LOOPBACK_PROOF_INVALID") from None
    _deny(0 < len(response) <= MAX_RECONCILE_LOOPBACK_BYTES, "RECONCILE_LOOPBACK_PROOF_INVALID")
    try:
        payload = json.loads(response.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ReconciliationDenied("RECONCILE_LOOPBACK_PROOF_INVALID") from None
    loopback = payload.get("loopback") if isinstance(payload, dict) else None
    _deny(isinstance(loopback, dict) and payload.get("ok") is True
          and loopback.get("endpoint") == "ps" and loopback.get("source") == "ps"
          and type(loopback.get("tx_crc32")) is str
          and loopback.get("tx_crc32") == loopback.get("rx_crc32"),
          "RECONCILE_LOOPBACK_NOT_PASS")
    return {"transaction_id": tx, "expected": dict(expected), "loopback_response": response}


def reconcile_deployment(server: Any, body: Mapping[str, Any]) -> dict[str, Any]:
    """Close ONE unresolved transaction: a Runtime activation or a Bundle installation.

    Every check must pass while both locks are held; otherwise a typed
    ``ReconciliationDenied`` is raised and nothing is written.
    """
    bundle = body.get("action") == BUNDLE_RECONCILE_ACTION
    request = (_validated_bundle_reconcile_request if bundle else _validated_reconcile_request)(body)
    tx = request["transaction_id"]
    paths: ServicePaths = server.bootstrap_paths
    engine = server.engine
    with server.mutation_lock:
        _deny(server.deployment_thread is None or not server.deployment_thread.is_alive(),
              "RECONCILE_DEPLOYMENT_ACTIVE")
        paths.state_root.mkdir(parents=True, exist_ok=True)
        with paths.coordinator_lock.open("a+b") as lock_stream:
            try:
                fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ReconciliationDenied("RECONCILE_COORDINATOR_ACTIVE") from None
            try:
                if bundle:
                    return _reconcile_bundle_locked(server, paths, engine, tx)
                return _reconcile_locked(server, paths, engine, tx, request["expected"],
                                         request["loopback_response"])
            finally:
                fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)


def _validated_bundle_reconcile_request(body: Mapping[str, Any]) -> dict[str, Any]:
    _deny(set(body) == {"action", "transaction_id", "explicit_request"},
          "RECONCILE_REQUEST_FIELDS_DENIED")
    _deny(body["explicit_request"] is True, "RECOVERY_ACTION_NOT_REQUESTED")
    tx = body["transaction_id"]
    _deny(type(tx) is str and UPLOAD_ID_RE.fullmatch(tx) is not None, "RECONCILE_TRANSACTION_INVALID")
    return {"transaction_id": tx}


def _reconcile_bundle_locked(server: Any, paths: ServicePaths, engine: Any, tx: str) -> dict[str, Any]:
    """End a Bundle installation that provably changed no asset, as failed (#2119).

    A: the engine never began: the journal and the Active Set are what they were
    before the start, and an engine that comes late refuses itself under this
    lock. B: the journal stops before ``staging``. All else, and any FPGA load,
    stays fenced. The POST decides about IDLE; nothing is installed again.
    """
    record_sha = _file_sha256(paths.deployment_record)
    try:
        record = _deployment_api_record(paths)
    except BootstrapServiceError as exc:
        raise ReconciliationDenied("RECONCILE_API_RECORD_UNREADABLE") from exc
    _deny(record is not None and record["transaction_id"] == tx, "RECONCILE_TRANSACTION_MISMATCH")
    _deny(_record_kind(record) == "bundle" and record["state"] == "recovery_required"
          and record.get("error_code") in BUNDLE_RECONCILE_ERROR_CODES,
          "RECONCILE_STATE_NOT_ELIGIBLE", {"state": record["state"],
                                           "error_code": record.get("error_code")})
    _deny(record.get("fpga_load") is False, "RECONCILE_FPGA_LOAD_NOT_ELIGIBLE")
    try:
        journal = _read_coordinator_journal(paths)
    except BootstrapServiceError as exc:
        raise ReconciliationDenied("RECONCILE_COORDINATOR_JOURNAL_UNREADABLE") from exc
    journal_sha, active_sha = _file_sha256(paths.coordinator_journal), _active_set_sha256(paths)
    kept = {"previous_coordinator_sha256", "previous_active_set_sha256"} <= set(record)
    _deny(not kept or active_sha == record["previous_active_set_sha256"], "RECONCILE_ACTIVE_SET_CHANGED")
    begun = journal is not None and journal.get("api_transaction_id") == tx
    if begun:
        # ``verify_failed``: the engine, or an earlier call of this action,
        # already ended it there.
        _deny(journal.get("kind") == "bundle" and journal.get("state") in BUNDLE_UNSTAGED_STATES
              and journal.get("artifact_sha256") == (record.get("owner_authorization") or {}).get("subject_sha256"),
              "RECONCILE_COORDINATOR_PAST_VERIFICATION",
              {"kind": journal.get("kind"), "state": journal.get("state")})
    else:
        _deny(kept, "RECONCILE_START_NOT_RECORDED")
        _deny(journal_sha == record["previous_coordinator_sha256"], "RECONCILE_COORDINATOR_JOURNAL_CHANGED")
    controller = engine.controller()
    _deny(controller is not None, "CONTROLLER_NOT_ENROLLED")
    now = time.time()
    found, found_sha = (_journal_before_reconciliation(paths, tx, journal, journal_sha) if begun
                        else (journal, journal_sha))
    evidence, evidence_sha = _keep_reconciliation_evidence(server, paths, tx, {
        "schema": RECONCILE_SCHEMA, "decision": "CONFIRMED_NOT_STAGED" if begun else "CONFIRMED_NOT_STARTED",
        "api_transaction_id": tx, "original_api_record": record, "original_api_record_sha256": record_sha,
        "coordinator_journal_sha256": found_sha, "coordinator": found, "active_set_sha256": active_sha,
        "controller_generation": controller["generation"], "reconciled_at_epoch_s": now,
        "boot_id": engine.boot_id})
    if begun and journal["state"] != "verify_failed":
        _atomic_json(paths.coordinator_journal,
                     _unstaged_journal_ended(journal, evidence["reconciled_at_epoch_s"]))
        server._reconcile_point("reconcile.after_coordinator_journal")
    updated = {**record, "state": "failed", "updated_at_epoch_s": now,
               "error_code": "b3_install_reconciled_not_started",
               "error": "The installation ended before it changed any asset; nothing was sent again",
               "result": None,
               "reconciliation": {
                   "schema": RECONCILE_SCHEMA, "decision": evidence["decision"],
                   "evidence_record": f"{paths.reconciliation_root.name}/{tx}.json",
                   "evidence_record_sha256": evidence_sha,
                   "original_error_code": record["error_code"],
                   "reconciled_at_epoch_s": evidence["reconciled_at_epoch_s"],
                   "controller_generation": evidence["controller_generation"]}}
    _atomic_json(paths.deployment_record, updated)
    server._reconcile_point("reconcile.after_api_record")
    sys.stderr.write(f"plasma-bootstrap BUNDLE_INSTALL_RECONCILED:{tx}:{evidence['decision']}\n")
    return {"deployment": updated, "evidence_record_sha256": evidence_sha}


def _unstaged_journal_ended(journal: Mapping[str, Any], at: float) -> dict[str, Any]:
    return {**journal, "state": "verify_failed", "sequence": journal["sequence"] + 1,
            "updated_at_epoch_s": at, "error_code": "interrupted_before_asset_mutation"}


def _journal_before_reconciliation(paths: ServicePaths, tx: str, journal: dict[str, Any],
                                   journal_sha: str | None) -> tuple[dict[str, Any], str | None]:
    """The journal an interrupted call of this action found, if it already ended it.

    Taken from its evidence record only if exactly that journal, ended at the
    recorded time, is the one stored now; otherwise the stored one is returned
    and the evidence record does not fit it.
    """
    try:
        existing = _read_private_json(paths.reconciliation_root / f"{tx}.json")
        earlier = existing["coordinator"]
        if (earlier["state"] in BUNDLE_UNSTAGED_STATES - {"verify_failed"}
                and journal == _unstaged_journal_ended(earlier, existing["reconciled_at_epoch_s"])):
            # Both journal writers use this one text form.
            text = (json.dumps(earlier, indent=2, sort_keys=True) + "\n").replace("\n", os.linesep)
            return earlier, hashlib.sha256(text.encode("utf-8")).hexdigest()
    except (BootstrapServiceError, KeyError, TypeError):
        pass
    return journal, journal_sha


def _keep_reconciliation_evidence(server: Any, paths: ServicePaths, tx: str,
                                  evidence_record: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    evidence_path = paths.reconciliation_root / f"{tx}.json"
    paths.reconciliation_root.mkdir(mode=0o777 if sys.platform == "win32" else 0o700, exist_ok=True)
    try:
        existing = _read_private_json(evidence_path) if evidence_path.exists() else None
    except BootstrapServiceError:
        raise ReconciliationDenied("RECONCILE_EVIDENCE_RECORD_UNREADABLE") from None
    if existing is not None:
        # Only a crash after the evidence write may leave one. Append-only:
        # never overwritten.
        # Everything that is derived from the stored state must be what it is now.
        # Only the observations of that earlier call may differ.
        observed = {"verified", "controller_generation", "reconciled_at_epoch_s", "boot_id"}
        generation, at = existing.get("controller_generation"), existing.get("reconciled_at_epoch_s")
        _deny(set(existing) == set(evidence_record)
              and all(existing[key] == value for key, value in evidence_record.items() if key not in observed)
              and type(generation) is int and 0 < generation <= evidence_record["controller_generation"]
              and type(at) is float and math.isfinite(at) and type(existing["boot_id"]) is type(evidence_record["boot_id"]),
              "RECONCILE_EVIDENCE_RECORD_CONFLICT")
        evidence_record = existing
    else:
        _atomic_json(evidence_path, evidence_record)
    server._reconcile_point("reconcile.after_evidence_record")
    return evidence_record, _file_sha256(evidence_path)


def _reconcile_locked(server: Any, paths: ServicePaths, engine: Any, tx: str,
                      expected: Mapping[str, str], loopback_response: bytes) -> dict[str, Any]:
    record_sha = _file_sha256(paths.deployment_record)
    journal_sha = _file_sha256(paths.coordinator_journal)
    # 1. The API record is exactly the unreconciled transaction named.
    try:
        record = _deployment_api_record(paths)
    except BootstrapServiceError as exc:
        raise ReconciliationDenied("RECONCILE_API_RECORD_UNREADABLE") from exc
    _deny(record is not None and record["transaction_id"] == tx, "RECONCILE_TRANSACTION_MISMATCH")
    _deny(record["state"] == "recovery_required" and record.get("error_code") == RECONCILE_ERROR_CODE,
          "RECONCILE_STATE_NOT_ELIGIBLE", {"state": record["state"],
                                           "error_code": record.get("error_code")})
    # 2. The Coordinator receipt names this API transaction and the expected identity.
    try:
        journal = _read_coordinator_journal(paths)
    except BootstrapServiceError as exc:
        raise ReconciliationDenied("RECONCILE_COORDINATOR_JOURNAL_UNREADABLE") from exc
    _deny(journal is not None, "RECONCILE_COORDINATOR_RECEIPT_MISSING")
    _deny(journal.get("api_transaction_id") == tx, "RECONCILE_COORDINATOR_TRANSACTION_MISMATCH")
    _deny(journal.get("kind") == "ppu-runtime" and journal.get("state") == "runtime_active",
          "RECONCILE_COORDINATOR_NOT_RUNTIME_ACTIVE",
          {"kind": journal.get("kind"), "state": journal.get("state")})
    _deny(journal["transaction_id"] == expected["coordinator_transaction_id"]
          and journal.get("release_id") == expected["release_id"]
          and journal.get("artifact_sha256") == expected["artifact_sha256"],
          "RECONCILE_COORDINATOR_IDENTITY_MISMATCH")
    activated_at = journal.get("updated_at_epoch_s")
    _deny(type(activated_at) in (int, float), "RECONCILE_COORDINATOR_RECEIPT_INVALID")
    # 3. The active release and its installer evidence are this release.
    product = paths.product_root
    release_root = product / "releases" / expected["release_id"]
    try:
        current = (product / "current").resolve(strict=True)
        expected_root = release_root.resolve(strict=True)
    except OSError:
        raise ReconciliationDenied("RECONCILE_CURRENT_RELEASE_MISMATCH") from None
    _deny((product / "current").is_symlink() and current == expected_root and current.is_dir(),
          "RECONCILE_CURRENT_RELEASE_MISMATCH")
    try:
        evidence = _read_json(product / "install" / "last-install.json")
    except BootstrapServiceError:
        raise ReconciliationDenied("RECONCILE_INSTALL_EVIDENCE_UNREADABLE") from None
    _deny(evidence.get("result") == "PASS" and evidence.get("release_id") == expected["release_id"]
          and evidence.get("archive_sha256") == expected["artifact_sha256"],
          "RECONCILE_INSTALL_EVIDENCE_MISMATCH")
    gateway_host = evidence.get("gateway_host")
    _deny(type(gateway_host) is str and _GATEWAY_HOST_RE.fullmatch(gateway_host) is not None,
          "RECONCILE_INSTALL_EVIDENCE_MISMATCH")
    # 6. Nothing is running, sealed or otherwise unknown (besides THIS tx).
    probe = engine.probe
    _deny(probe.active_operations() == [], "RECONCILE_ACTIVE_OPERATION", probe.active_operations())
    _deny(probe.seals() == [], "RECONCILE_SITE_SEALED", probe.seals())
    _deny(probe.extra_blockers() == [], "RECONCILE_STATE_UNOBSERVABLE", probe.extra_blockers())
    _deny(probe.unknown_outcomes() == ["bootstrap-deployment:" + tx],
          "RECONCILE_OTHER_UNKNOWN_OUTCOME", probe.unknown_outcomes())
    _deny(not probe.active_set_recovery_required(), "RECONCILE_COORDINATOR_UNSAFE")
    # 4. Bootstrap admission socket, Server (lease) and Gateway are serving, and
    #    the Gateway is bound to THIS controller through the admission socket.
    try:
        socket_ok = stat.S_ISSOCK(os.lstat(paths.admission_socket).st_mode)
    except OSError:
        socket_ok = False
    _deny(server.admission_server is not None and socket_ok, "RECONCILE_ADMISSION_SOCKET_UNAVAILABLE")
    _deny(probe._runtime_lease() == "idle", "RECONCILE_SERVER_NOT_IDLE")
    record_now = engine.controller()
    _deny(record_now is not None, "CONTROLLER_NOT_ENROLLED")
    generation = record_now["generation"]
    try:
        ready_status, ready = _gateway_get(gateway_host, paths.gateway_port, "/api/health/ready")
        challenge_status, challenge = _gateway_get(gateway_host, paths.gateway_port,
                                                   "/api/auth/challenge")
    except OSError:
        raise ReconciliationDenied("RECONCILE_GATEWAY_UNREACHABLE") from None
    _deny(ready_status == 200 and isinstance(ready, dict) and ready.get("gateway") == "alive"
          and ready.get("execution") == "ready", "RECONCILE_GATEWAY_NOT_READY")
    _deny(challenge_status == 200 and isinstance(challenge, dict)
          and challenge.get("device_id") == engine.device_id
          and challenge.get("controller_generation") == generation,
          "RECONCILE_GATEWAY_NOT_BOUND_TO_CONTROLLER")
    # 5. A fresh, PPU-admitted, PPU-MACed PS loopback after the activation.
    response_sha = hashlib.sha256(loopback_response).hexdigest()
    receipt = engine.find_gateway_receipt(
        method="POST", target=RECONCILE_LOOPBACK_TARGET, status=200, body_sha256=response_sha,
        generation=generation, not_before_epoch_s=float(activated_at),
        max_age_s=RECONCILE_LOOPBACK_MAX_AGE_S)
    _deny(receipt is not None, "RECONCILE_LOOPBACK_NOT_ADMITTED")
    # 7. Nothing changed the transaction state while we were checking.
    _deny(_file_sha256(paths.deployment_record) == record_sha
          and _file_sha256(paths.coordinator_journal) == journal_sha,
          "RECONCILE_STATE_CHANGED")
    now = time.time()
    evidence_record = {
        "schema": RECONCILE_SCHEMA,
        "decision": "CONFIRMED_EXECUTED_VERIFIED",
        "api_transaction_id": tx,
        "original_api_record": record,
        "original_api_record_sha256": record_sha,
        "coordinator_journal_sha256": journal_sha,
        "coordinator": {key: journal.get(key) for key in (
            "transaction_id", "kind", "state", "release_id", "artifact_sha256",
            "api_transaction_id", "sequence", "updated_at_epoch_s")},
        "verified": {
            "current_release": str(current), "install_evidence_release_id": evidence["release_id"],
            "install_evidence_archive_sha256": evidence["archive_sha256"],
            "gateway": {"host": gateway_host, "port": paths.gateway_port,
                        "ready": {"gateway": "alive", "execution": "ready"},
                        "challenge_device_id": challenge["device_id"],
                        "challenge_controller_generation": generation},
            "admission_socket": str(paths.admission_socket), "runtime_lease": "idle",
            "active_operations": [], "seals": [],
            "ps_loopback": {"target": RECONCILE_LOOPBACK_TARGET, "status": 200,
                            "response_sha256": response_sha,
                            "admitted_generation": receipt["generation"],
                            "admitted_at_epoch_s": receipt["recorded_at_epoch_s"]},
        },
        "controller_generation": generation,
        "reconciled_at_epoch_s": now,
        "boot_id": engine.boot_id,
    }
    evidence_record, evidence_sha = _keep_reconciliation_evidence(
        server, paths, tx, evidence_record)
    engine.find_gateway_receipt(
        method="POST", target=RECONCILE_LOOPBACK_TARGET, status=200, body_sha256=response_sha,
        generation=generation, not_before_epoch_s=float(activated_at),
        max_age_s=RECONCILE_LOOPBACK_MAX_AGE_S, consume=True)
    updated = dict(record)
    # Original error_code/error/result are preserved verbatim; result stays
    # whatever the runner reported (never a fabricated runner success).
    updated["state"] = "reconciled"
    updated["updated_at_epoch_s"] = now
    updated["reconciliation"] = {
        "schema": RECONCILE_SCHEMA,
        "decision": evidence_record["decision"],
        "evidence_record": f"{paths.reconciliation_root.name}/{tx}.json",
        "evidence_record_sha256": evidence_sha,
        "coordinator_transaction_id": journal["transaction_id"],
        "release_id": journal["release_id"],
        "reconciled_at_epoch_s": evidence_record["reconciled_at_epoch_s"],
        "controller_generation": evidence_record["controller_generation"],
    }
    _atomic_json(paths.deployment_record, updated)
    server._reconcile_point("reconcile.after_api_record")
    sys.stderr.write(f"plasma-bootstrap DEPLOYMENT_RECONCILED:{tx}:{journal['transaction_id']}\n")
    return {"deployment": updated, "evidence_record_sha256": evidence_sha}


class BootstrapHandler(BaseHTTPRequestHandler):
    server_version = "PlasmaBootstrap/1"

    @property
    def owner(self) -> BootstrapHTTPServer:
        return self.server  # type: ignore[return-value]

    _request_started_ns: int | None = None

    def parse_request(self) -> bool:
        self._request_started_ns = time.monotonic_ns()
        return super().parse_request()

    def log_message(self, fmt: str, *args: object) -> None:
        # OBS-T: handler duration on the existing access line (no new channel).
        started = self._request_started_ns
        duration = "" if started is None else (
            f" duration_ms={(time.monotonic_ns() - started) / 1e6:.1f}")
        sys.stderr.write("bootstrap-http " + (fmt % args) + duration + "\n")

    _auth_context: Any = None
    _auth_credential: str | None = None

    def _json(self, status: int, payload: Mapping[str, Any]) -> None:
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self._auth_context is not None and self._auth_credential is not None:
            # Every response to an authenticated request proves this PPU holds
            # the paired credential and binds status/body to that request.
            self.send_header(
                self.owner.request_auth.RESPONSE_HEADER,
                self.owner.request_auth.sign_response(
                    credential=self._auth_credential, context=self._auth_context,
                    status=int(status), body=body,
                ),
            )
        self.end_headers()
        self.wfile.write(body)

    def _raw_body(self) -> bytes:
        raw_length = self.headers.get("Content-Length")
        try:
            size = int(raw_length or "0")
        except ValueError as exc:
            raise BootstrapServiceError("invalid Content-Length") from exc
        if size <= 0 or size > MAX_JSON_BODY:
            raise BootstrapServiceError("request body size is invalid")
        return self.rfile.read(size)

    def _body(self, raw: bytes) -> dict[str, Any]:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BootstrapServiceError("request body must be valid JSON") from exc
        if not isinstance(payload, dict):
            raise BootstrapServiceError("request body must be a JSON object")
        return payload

    _fence_held = False

    def _controller_error(self, exc: Any) -> None:
        payload = exc.payload()
        if exc.code == "CONTROLLER_UNAUTHENTICATED":
            # P2A-1 wire contract plus the (non-secret) current generation so a
            # replaced Manager can tell it was revoked.
            payload = {"ok": False, "error": "unauthorized", "code": exc.code,
                       **(exc.detail or {})}
        self._json(exc.http_status, payload)

    def _release_fence(self) -> None:
        if self._fence_held:
            self._fence_held = False
            self.owner.engine.fence.release_shared()

    def _authenticate(
        self, *, required: bool, read_body: bool,
        operation_for: Callable[[bytes | None], str] | None = None,
    ) -> tuple[bool, bytes | None]:
        """Mutual request authentication; returns (proceed, raw body).

        The credential never crosses the wire. Header syntax, device identity
        and the single-use nonce are checked BEFORE the body is read; the MAC
        then binds method, exact request target and body SHA256 under the
        CURRENT controller record (re-read per request), and the operation
        class is checked against the controller mode. On success the
        transition fence is held shared until ``_release_fence`` so no
        takeover can commit while this request is being admitted.
        """
        self._auth_context = self._auth_credential = None  # never carry proof across requests
        header = self.headers.get("Authorization")
        if header is None and not required:
            return True, None          # anonymous read-only discovery
        engine = self.owner.engine
        controller = self.owner.controller_module
        try:
            admitted = engine.admit_header(header)
        except controller.ControllerError as exc:
            self._controller_error(exc)
            return False, None
        # A malformed body is a request rejection (409 by the caller), read
        # under the already-consumed nonce and bounded by MAX_JSON_BODY.
        raw = self._raw_body() if read_body else None
        operation = operation_for(raw) if operation_for is not None else "status.read"
        try:
            engine.fence.acquire_shared()
        except controller.ControllerError as exc:
            self._controller_error(exc)
            return False, None
        self._fence_held = True
        try:
            admission = engine.verify_admitted(
                admitted, method=self.command, target=self.path, operation=operation, body=raw)
        except controller.ControllerError as exc:
            self._release_fence()
            self._controller_error(exc)
            return False, None
        self._auth_context, self._auth_credential = admission.context, admission.credential
        return True, raw

    def _post_operation(self, path: str, raw: bytes | None) -> str:
        """Every authenticated POST maps to exactly one operation class.

        DPS-01: an explicit Force (RECOVERY -> DEPLOYMENT repair of the PPU
        Runtime) is its own recovery class, so a RECOVERY_ONLY controller can
        repair software without being granted every normal write.
        """
        if path == "/v1/uploads":
            return ("runtime.force_deploy" if self._body(raw or b"").get("force") is True
                    else "bundle.upload")
        match = re.fullmatch(r"/v1/uploads/([0-9a-f]{32})/(chunks|commit)", path)
        if match:
            owner = (self.owner.operation_gate.read() or {}).get("owner") or {}
            return ("runtime.force_deploy" if owner.get("upload_id") == match.group(1)
                    and owner.get("force") is True else "bundle.upload")
        if path == "/v1/deployments":
            body = self._body(raw or b"")
            if body.get("force") is True:
                return "runtime.force_deploy"
            if body.get("kind") == "bundle":
                if "fpga_load" in body or "mode" in body:
                    return "fpga.load" if body.get("fpga_load") is True else "bundle.install"
                return "bundle.admit"
            if body.get("kind") == FPGA_RESOLVE_KIND:
                return "fpga.load"
            return "runtime.deploy"
        if path == "/v1/deployment/reconcile":
            return "deployment.reconcile"
        if path == "/v1/controller/recovery":
            action = self._body(raw or b"").get("action")
            if action in {"site.diagnose", "site.recover", "outcome.reconcile", "recovery.complete"}:
                return action
        return "unclassified"

    def _small_body(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length")
        try:
            size = int(raw_length or "0")
        except ValueError as exc:
            raise BootstrapServiceError("invalid Content-Length") from exc
        if size <= 0 or size > 4096:
            raise BootstrapServiceError("request body size is invalid")
        return self._body(self.rfile.read(size))

    def _enrollment_post(self, path: str) -> None:
        """Anonymous, inert-unless-armed enrollment exchange (P2A-0 §5, §3.1)."""
        engine = self.owner.engine
        controller = self.owner.controller_module
        try:
            body = self._small_body()
            now = controller.boot_clock()
            if path == "/v1/enrollment/button-request":
                self._json(HTTPStatus.OK, {"ok": True, **engine.button_request(body, now)})
            else:
                self._json(HTTPStatus.OK, {"ok": True, **engine.claim(body, now)})
        except controller.ControllerError as exc:
            self._controller_error(exc)
        except BootstrapServiceError as exc:
            self._json(HTTPStatus.BAD_REQUEST,
                       {"ok": False, "error": "enrollment_request_invalid", "message": str(exc)})

    def _recovery_action(self, body: Mapping[str, Any]) -> None:
        """Explicit RECOVERY_ONLY actions (P2A-0 §7). The engine re-checks the
        credential and takes the fence itself, so the admission hold is released."""
        self._release_fence()
        engine = self.owner.engine
        credential = self._auth_credential
        explicit = body.get("explicit_request") is True
        action = body.get("action")
        site = body.get("site")
        if action in {"site.diagnose", "site.recover"} and (type(site) is not int or site < 1):
            raise BootstrapServiceError("recovery site must be a positive integer")
        try:
            if action == "site.diagnose":
                result = engine.diagnose_site(credential, site, explicit_request=explicit)
            elif action == "site.recover":
                generation = (engine.controller() or {}).get("generation")
                result = engine.recover_site(credential, site, explicit_request=explicit,
                                             operator=f"controller-generation-{generation}")
            elif action == "outcome.reconcile":
                result = engine.reconcile(
                    credential, str(body.get("transaction")), str(body.get("decision")),
                    body.get("evidence"), explicit_request=explicit)
            else:
                result = {"mode": engine.recovery_complete(
                    credential, observed_device_id=str(body.get("observed_device_id")))}
        except self.owner.controller_module.ControllerError as exc:
            self._controller_error(exc)      # MACed: this request was authenticated
            return
        except ValueError as exc:
            raise BootstrapServiceError(str(exc)) from exc
        self._json(HTTPStatus.OK, {"ok": True, "action": action, "result": result})

    def do_GET(self) -> None:  # noqa: N802
        self._auth_context = self._auth_credential = None
        path = urlparse(self.path).path
        if path == self.owner.request_auth.CHALLENGE_PATH and self.path == path:
            # P2A-1 challenge + current controller generation (LOM-P2A-2 §5.5).
            self._json(HTTPStatus.OK, self.owner.engine.auth_challenge())
            return
        if path == "/v1/enrollment/challenge" and self.path == path:
            controller = self.owner.controller_module
            try:
                self._json(HTTPStatus.OK, {
                    "ok": True, **self.owner.engine.challenge(controller.boot_clock())})
            except controller.ControllerError as exc:
                self._controller_error(exc)
            return
        if path in {"/v1/status", "/v1/assets", "/v1/deployment"}:
            # Read-only discovery stays anonymous; an authenticated read is
            # MACed so a client can trust the paired device's own status.
            proceed, _raw = self._authenticate(required=False, read_body=False)
            self._release_fence()       # reads need no fence beyond verification
            if not proceed:
                return
        if path == "/v1/assets":
            try:
                deployment = _load_script(
                    Path(__file__).with_name("ppu-bootstrap-deployment.py"),
                    "plasma_ppu_assets_status_engine",
                )
                current = deployment.DeploymentCoordinator(
                    paths=deployment.DeploymentPaths(
                        product_root=self.owner.bootstrap_paths.product_root,
                        bootstrap_state_root=self.owner.bootstrap_paths.state_root),
                    installer=self.owner.base_module,
                ).asset_status()
                self._json(HTTPStatus.OK, {"ok": True, "assets": current})
            except Exception:
                # An untrusted or corrupt pointer must not be returned as
                # matching SHA; otherwise Console could skip a needed update.
                self._json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"ok": False, "error": "asset_set_identity_untrusted"},
                )
            return
        if path == "/v1/health":
            self._json(
                HTTPStatus.OK,
                {"ok": True, "service": "plasma-ppu-bootstrap", "api_version": API_VERSION},
            )
            return
        if path == "/v1/status":
            try:
                base_paths = self.owner.base_module.BootstrapPaths(
                    self.owner.bootstrap_paths.product_root,
                    self.owner.bootstrap_paths.state_root,
                    self.owner.bootstrap_paths.machine_id_path,
                )
                payload = self.owner.base_module.status_document(base_paths)
                controller_status = self.owner.engine.public_status(
                    self.owner.controller_module.boot_clock())
                payload["capabilities"]["runtime_deployment"] = (
                    controller_status["controller_state"] in {"NORMAL", "RECOVERY_ONLY"}
                    and self.owner.bootstrap_paths.kit_tool.is_file()
                )
                payload["capabilities"]["contracts"] = dict(INTERFACE_CONTRACTS)
                factory_files_ready = all(
                    path.is_file() and not path.is_symlink() for path in (
                        self.owner.bootstrap_paths.bundle_install_policy,
                        self.owner.bootstrap_paths.deployment_engine_script,
                        self.owner.bootstrap_paths.z2_installer_script,
                    )
                )
                b3_policy = None
                if factory_files_ready:
                    try:
                        b3_policy = _trusted_b3_install_policy(self.owner.bootstrap_paths)
                    except BootstrapServiceError:
                        pass
                payload["capabilities"]["bundle_v3_b3_install"] = b3_policy is not None
                if b3_policy is not None:
                    payload["capabilities"]["bundle_v3_b3_mode"] = b3_policy["mode"]
                payload["security"] = {
                    "controller": controller_status,
                    "local_enrollment": self.owner.controller_module.SCHEMA,
                    "transport_confidentiality": "not_qualified",
                    "publisher_authenticity": "not_qualified",
                    "operation_authorization": "plasma.ppu.owner-operation-authorization.v1",
                    "request_authentication": self.owner.request_auth.SCHEMA,
                }
                api_deployment = _deployment_api_record(self.owner.bootstrap_paths)
                payload["api_deployment"] = api_deployment
                payload["runtime_deployment"] = _runtime_deployment_state(
                    self.owner.bootstrap_paths, payload["runtime"], api_deployment)
                if (payload["runtime_deployment"] is not None
                        and payload["runtime_deployment"].get("state") == "succeeded"):
                    payload["bootstrap"]["installed_software_release_id"] = payload["runtime_deployment"]["release_id"]
                    payload["bootstrap"]["running_software_release_id"] = payload["runtime_deployment"]["release_id"]
                payload["deployment"] = (
                    payload["runtime_deployment"]
                    if payload["runtime_deployment"] is not None
                    and payload["runtime_deployment"].get("source") == "local"
                    and not (isinstance(api_deployment, dict) and api_deployment.get("state") == "failed")
                    else api_deployment)
                payload["bootstrap_restart"] = _restart_receipt(self.owner.bootstrap_paths)
                # DPS-01: the one authoritative PPU Operation State.
                payload["operation"] = self.owner.operation_status()
                # Device-local target identity (root-provisioned, never sent by a
                # client). An authenticated read is MACed, so the Manager can
                # classify this PPU (Mock vs Physical) from it; null if absent.
                try:
                    payload["target"] = _trusted_package_target(self.owner.bootstrap_paths)
                except (BootstrapServiceError, OSError, ValueError):
                    # Unreadable or invalid: unclassified (never Mock), status still served.
                    payload["target"] = None
                # DEP-B Platform Inventory: only on a MACed read, so a client
                # never takes an anonymous answer for this device's inventory.
                # POLL-1: while a platform transaction runs, the deployment
                # record above is the progress view; Inventory is deferred.
                deploying = ((payload["deployment"] or {}).get("state") in {"queued", "running"}
                             # Not the tail of an ended worker: whoever saw its terminal
                             # record may start a Batch, which needs this Inventory.
                             or self.owner._deployment_running()
                             or payload["operation"]["operation_state"] in {"DEPLOYMENT", "BOOTING"})
                payload["inventory"] = (
                    None if self._auth_context is None
                    else {"schema": "plasma.ppu.platform-inventory.v1", "state": "UNAVAILABLE",
                          "detail": "DEFERRED_PLATFORM_TRANSACTION_IN_FLIGHT"} if deploying
                    else _platform_inventory(self.owner.bootstrap_paths, payload["target"],
                                             payload["identity"].get("hardware_revision")))
                self._json(HTTPStatus.OK, payload)
            except BootstrapServiceError as exc:
                self._json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"ok": False, "error": "bootstrap_state_invalid", "message": str(exc)},
                )
            return
        if path == "/v1/deployment":
            try:
                base_paths = self.owner.base_module.BootstrapPaths(
                    self.owner.bootstrap_paths.product_root,
                    self.owner.bootstrap_paths.state_root,
                    self.owner.bootstrap_paths.machine_id_path,
                )
                api_deployment = _deployment_api_record(self.owner.bootstrap_paths)
                self._json(
                    HTTPStatus.OK,
                    {"ok": True, "deployment": api_deployment,
                     "runtime_deployment": _runtime_deployment_state(
                         self.owner.bootstrap_paths,
                         vars(self.owner.base_module.inspect_runtime(base_paths)), api_deployment),
                     "bootstrap_restart": _restart_receipt(self.owner.bootstrap_paths),
                     "operation": self.owner.operation_status()},
                )
            except BootstrapServiceError as exc:
                self._json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"ok": False, "error": "bootstrap_state_invalid", "message": str(exc)},
                )
            return
        self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        self._auth_context = self._auth_credential = None
        path = urlparse(self.path).path
        try:
            # Every mutation holds the restart fence shared: the restart guard
            # never restarts this service under an admitted request.
            restart_fence = _restart_fence_shared(self.owner.bootstrap_paths)
        except BootstrapRestartInProgress:
            self._json(HTTPStatus.SERVICE_UNAVAILABLE,
                       {"ok": False, "error": "bootstrap_restart_in_progress"})
            return
        try:
            if path in {"/v1/enrollment/button-request", "/v1/enrollment/claim"} and self.path == path:
                self._enrollment_post(path)
                return
            try:
                self._do_authenticated_post(path)
            finally:
                self._release_fence()
        finally:
            _release_restart_fence(restart_fence)

    def _do_authenticated_post(self, path: str) -> None:
        try:
            proceed, raw = self._authenticate(
                required=True, read_body=True,
                operation_for=lambda raw: self._post_operation(path, raw))
        except BootstrapServiceError as exc:
            self._json(
                HTTPStatus.CONFLICT,
                {"ok": False, "error": "bootstrap_request_rejected", "message": str(exc)},
            )
            return
        if not proceed:
            return
        try:
            body = self._body(raw or b"")
            if path == "/v1/controller/recovery":
                self._recovery_action(body)
                return
            if path == "/v1/deployment/reconcile":
                try:
                    result = reconcile_deployment(self.owner, body)
                except ReconciliationDenied as exc:
                    self._json(HTTPStatus.CONFLICT, {
                        "ok": False, "error": "deployment_reconciliation_denied",
                        "code": exc.code, "detail": exc.detail})
                    return
                self._json(HTTPStatus.OK, {"ok": True, "reconciliation": result})
                return
            with self.owner.mutation_lock:
                if path == "/v1/uploads":
                    if (set(body) - {"size", "sha256", "force", "reuse"}
                            or body.get("force", True) is not True
                            or body.get("reuse", True) is not True or {"force", "reuse"} <= set(body)):
                        raise BootstrapServiceError("upload request fields are invalid")
                    # DPS-01: the upload starts the DEPLOYMENT operation.
                    owner = self.owner.admit_operation(force=body.get("force") is True)
                    try:
                        self.owner.prune_stale_uploads()
                        wanted = {"size": body.get("size"), "sha256": body.get("sha256")}
                        kept = (find_committed_upload(self.owner.bootstrap_paths, **wanted)
                                if "reuse" in body else None)
                        if kept:
                            require_upload_storage(self.owner.bootstrap_paths, kept["size"], kept=True)
                        upload = kept or create_upload(self.owner.bootstrap_paths, **wanted)
                    except BaseException as exc:
                        self.owner.operation_gate.release(owner["id"])
                        if isinstance(exc, OSError):
                            raise _write_failed(self.owner.bootstrap_paths, None, exc) from exc
                        raise
                    self.owner.operation_gate.bind(owner["id"], upload_id=upload["upload_id"])
                    self._json(HTTPStatus.OK if kept else HTTPStatus.CREATED,
                               {"ok": True, "upload": upload})
                    return
                match = re.fullmatch(r"/v1/uploads/([0-9a-f]{32})/(chunks|commit)", path)
                if match:
                    owner = self.owner.require_upload_owner(match.group(1))
                    try:
                        upload = (append_chunk(
                            self.owner.bootstrap_paths,
                            match.group(1),
                            offset=body.get("offset"),
                            data_base64=body.get("data_base64"),
                            sha256=body.get("sha256"),
                        ) if match.group(2) == "chunks"
                            else commit_upload(self.owner.bootstrap_paths, match.group(1)))
                    except FileNotFoundError:
                        raise  # the same request sent twice: the other one has moved the file
                    except OSError as exc:
                        self.owner.operation_gate.release(owner["id"])
                        raise _write_failed(self.owner.bootstrap_paths, match.group(1), exc) from exc
                    self._json(HTTPStatus.OK, {"ok": True, "upload": upload})
                    return
            if path == "/v1/deployments":
                record = self.owner.start_deployment(body)
                status = (HTTPStatus.OK if (record.get("result") or {}).get("stage")
                          in {"package_admission_only", "fpga_resolution_plan"}
                          else HTTPStatus.ACCEPTED)
                self._json(status, {"ok": True, "deployment": record})
                return
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})
        except OperationStateRefused as exc:
            self._json(HTTPStatus.CONFLICT, {
                "ok": False, "error": "operation_state_refused", "code": exc.code,
                "detail": exc.detail, "operation": self.owner.operation_status()})
        except BootstrapServiceError as exc:
            self._json(
                HTTPStatus.CONFLICT,
                {"ok": False, "error": "bootstrap_request_rejected", "message": str(exc), **exc.detail},
            )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Plasma PPU Bootstrap authenticated service")
    parser.add_argument("--product-root", type=Path, default=Path("/opt/plasma"))
    parser.add_argument("--state-root", type=Path, default=Path("/var/lib/plasma-bootstrap"))
    parser.add_argument("--machine-id", type=Path, default=Path("/etc/machine-id"))
    parser.add_argument("--package-target-file", type=Path,
                        default=Path("/etc/plasma/ppu-package-target.json"))
    parser.add_argument(
        "--bootstrap-script",
        type=Path,
        default=Path(__file__).with_name("ppu-bootstrap.py"),
    )
    parser.add_argument(
        "--kit-tool",
        type=Path,
        default=Path(__file__).with_name("ppu-bootstrap-kit.py"),
    )
    # Device-provisioned paths. The defaults are the Z2 layout; the built-in
    # Mock PPU (plasma_server.mock_ppu) points them at its own private root.
    defaults = ServicePaths()
    for flag, field in (
        ("--bundle-install-policy", "bundle_install_policy"),
        ("--deployment-engine-script", "deployment_engine_script"),
        ("--z2-installer-script", "z2_installer_script"),
        ("--button-profile", "button_profile"),
        ("--admission-socket", "admission_socket"),
        ("--seal-dir", "seal_dir"),
        ("--runtime-control-socket", "runtime_control_socket"),
        ("--reload-fence", "reload_fence"),
        ("--site-recovery-script", "site_recovery_script"),
    ):
        parser.add_argument(flag, dest=field, type=Path, default=getattr(defaults, field))
    parser.add_argument("--gateway-port", type=int, default=defaults.gateway_port)
    parser.add_argument("--mock-windows-instance")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve")
    serve.add_argument("--host", required=True)
    serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    serve.add_argument(
        "--mock-enrollment-ticket-file", type=Path, default=None,
        help="Mock PPU only: arm one Engineering ticket while UNENROLLED and "
             "write it to this new 0600 file. Refused unless the device-local "
             "package target platform is 'mock'.")
    return parser


def arm_mock_enrollment_ticket(server: "BootstrapHTTPServer", ticket_file: Path) -> bool:
    """The Mock PPU's own Engineering entry (the factory ``plasma-enroll arm``
    equivalent for a device that has no root or button).

    Allowed only for a device whose trusted, owner-provisioned package target
    is the Mock platform, so it can never open an enrollment window on a
    Physical PPU. Arms nothing once enrolled or while a ticket is pending.
    """
    if _trusted_package_target(server.bootstrap_paths).get("platform") != MOCK_PLATFORM:
        raise BootstrapServiceError("MOCK_ENROLLMENT_REQUIRES_MOCK_PLATFORM")
    controller = server.controller_module
    if server.engine.controller_state() != "UNENROLLED" or ticket_file.exists():
        return False
    try:
        ticket = server.engine.engineering_arm(controller.boot_clock(), authorized=True)
    except controller.ControllerError as exc:
        # A window armed by an earlier start is still open (its ticket is not
        # recoverable): serve anyway; it expires and the next start re-arms.
        sys.stderr.write(f"mock enrollment ticket not armed: {exc}\n")
        return False
    partial = ticket_file.with_name(ticket_file.name + ".part")
    fd = _open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(ticket)
    _replace(partial, ticket_file)
    return True


def create_server(args: argparse.Namespace) -> BootstrapHTTPServer:
    """Build one canonical Bootstrap server with its own device-local services."""
    paths = ServicePaths(
        product_root=args.product_root,
        state_root=args.state_root,
        machine_id_path=args.machine_id,
        bootstrap_script=args.bootstrap_script,
        kit_tool=args.kit_tool,
        package_target_file=args.package_target_file,
        bundle_install_policy=args.bundle_install_policy,
        deployment_engine_script=args.deployment_engine_script,
        z2_installer_script=args.z2_installer_script,
        button_profile=args.button_profile,
        admission_socket=args.admission_socket,
        seal_dir=args.seal_dir,
        runtime_control_socket=args.runtime_control_socket,
        mock_windows_instance=args.mock_windows_instance,
        reload_fence=args.reload_fence,
        site_recovery_script=args.site_recovery_script,
        gateway_port=args.gateway_port,
    )
    if sys.platform == "win32":
        from plasma_server.mock_ppu._windows_pipe import native_mock_host, pipe_address
        pipe_address(paths.mock_windows_instance, "runtime")
        if not native_mock_host(args.host):
            raise BootstrapServiceError("native Mock Bootstrap must bind its dedicated loopback")
        _trusted_package_target(paths)  # Native service may never serve a physical target.
    elif paths.mock_windows_instance is not None:
        raise BootstrapServiceError("Windows Mock pipe instances require Windows")
    base = _load_script(paths.bootstrap_script, "plasma_ppu_bootstrap_base")
    server = BootstrapHTTPServer((args.host, args.port), paths=paths, base_module=base)
    try:
        _record_running_code(paths)
        server.start_controller_services()
        server.start_operation_monitor()
        if args.mock_enrollment_ticket_file is not None:
            arm_mock_enrollment_ticket(server, args.mock_enrollment_ticket_file)
    except BaseException:
        server.server_close()
        raise
    print(f"ppu-bootstrap-service: listening on {args.host}:{args.port}", flush=True)
    return server


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        server = create_server(args)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0
    except BootstrapServiceError as exc:
        print(f"ppu-bootstrap-service: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
