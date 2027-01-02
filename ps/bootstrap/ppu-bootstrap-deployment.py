#!/usr/bin/env python3
"""Deterministic local deployment engine for the PPU Bootstrap.

The engine owns transaction state, locking and evidence. The current
``ppu-z2-installer.py`` remains the authority for release verification,
immutable release staging, systemd activation, readiness and rollback.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import re
from contextlib import ExitStack, contextmanager, nullcontext
from functools import partial
import importlib.util
import json
import os
import platform
import shutil
import shlex
import stat
import socket
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Mapping, Sequence

if sys.platform == "win32":
    from plasma_core import windows_state as fcntl
    from plasma_server.mock_ppu._windows_pipe import pipe_address, runtime_call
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


SCHEMA_VERSION = 1
SAFE_RESTART_STATES = {"runtime_active", "package_active", "bundle_installed", "asset_set_active", "rolled_back", "verify_failed", "fpga_loaded", "fpga_load_denied", "fpga_identity_failed"}
# B3 fpga_load: fixed protected Root Entry and its root-owned source pin.
# Neither path is ever taken from HTTP, the Bundle or the caller.
ROOT_ENTRY = Path("/opt/plasma/bootstrap/z2/plasma-path2-root-entry")
SYSTEMD_RUN = Path("/usr/bin/systemd-run")
ROOT_STAGED_ASSET_SETS = Path("/opt/plasma/assets/staged")
ROOT_BUNDLE_LOAD_TIMEOUT_S = 600
B3_RECEIPT_SCHEMA = "plasma.ppu.b3-deployment-receipt.v2"
_BUNDLE_LOAD_OUTCOMES = frozenset({
    "fpga_loaded", "fpga_load_denied", "recovery_required", "fpga_identity_failed",
})
_PATH2_DENIAL = re.compile(r"PATH2_[A-Z0-9_]{3,80}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_API_TRANSACTION_ID = re.compile(r"[0-9a-f]{32}\Z")
QUALIFICATION_HEALTH_FAILURE = "qualification-injected post-activation health-check failure"
# PR-B Full-Copy: the Runtime release's same-commit control plane is installed
# into the Bootstrap tree inside the SAME transaction, lock and journal.
CONTROL_PLANE_IDENTITY = "control-plane.json"
# #1817 P1: the one protected Root code tree. The Runtime release carries its
# closure as runtime/root-code (outside the control plane); this transaction
# installs it, manifest last, and snapshots / restores it with the Bootstrap.
ROOT_CODE_RELEASE_DIR = "root-code"
ROOT_CODE_MANIFEST = ".plasma-privileged-code.json"
# Retired standalone Root upgrade state beside the tree, and the copies of the
# Root closure the Bootstrap tree used to carry; removed after a commit.
LEGACY_ROOT_SIBLINGS = ("fpga-root.previous", "fpga-root.next", "fpga-root.retired",
                        "fpga-root.rejected", "fpga-root.transaction.json")
RETIRED_BOOTSTRAP_PATHS = ("pl", "software/python/plasma_interfaces", ROOT_CODE_MANIFEST,
                           "ppu-privileged-source-install.py")
CONTROL_PLANE_IDENTITY_SCHEMA = "plasma.ppu.control-plane-identity.v1"
CONTROL_PLANE_SNAPSHOT_SCHEMA = "plasma.ppu.control-plane-snapshot.v1"
CONTROL_PLANE_SERVICES = ("plasma-package-control.service", "plasma-site-worker.service")
ENGINE_SELECTION_NAME = "site-worker-engine.json"
# ADR-0011 / U2: the Runtime deployment selects the Kit-pinned Unified OpenOCD
# engine in the SAME transaction. The previous selection record (full bytes +
# SHA-256) is kept durably next to the journal, under the same lock and keyed by
# the same transaction id, so rollback, failure and interruption restore it.
# This existing subordinate record belongs to the Coordinator transaction;
# it is not a separately admitted updater or recovery engine.
ENGINE_SELECTION_JOURNAL_NAME = "deployment-engine-selection.json"
ENGINE_SELECTION_JOURNAL_SCHEMA = "plasma.ppu.deployment-engine-selection.v1"


class DeploymentError(RuntimeError):
    """Raised when a bootstrap deployment transaction cannot complete safely."""


class BundleV3AdmissionVerificationDenied(DeploymentError):
    """Canonical Bundle v3 verification failed before B3 installation."""


class BundleV3AdmissionQualificationDenied(DeploymentError):
    """Trusted FPGA static qualification failed before B3 installation."""


@dataclass(frozen=True)
class DeploymentPaths:
    bootstrap_state_root: Path = Path("/var/lib/plasma-bootstrap")
    product_root: Path = Path("/opt/plasma")
    config_root: Path = Path("/etc/plasma")
    runtime_state_root: Path = Path("/var/lib/plasma")
    log_root: Path = Path("/var/log/plasma")
    systemd_root: Path = Path("/etc/systemd/system")
    # Root FPGA lock and PPU reload fence (pl/hil/fpga_image_guard.py): held
    # while the Root code tree or the Root entry is replaced or restored.
    root_lock_dir: Path = Path("/run/plasma-z2-swd05")
    reload_fence: Path = Path("/run/lock/plasma-mmio.lock")
    # Retired Root entry, removed after a committed P1 release.
    legacy_root_entry: Path = Path("/usr/local/libexec/plasma/z2-path2-root-entry")

    @property
    def journal(self) -> Path:
        return self.bootstrap_state_root / "deployment.json"

    @property
    def lock(self) -> Path:
        return self.bootstrap_state_root / "deployment.lock"

    @property
    def bootstrap_install_root(self) -> Path:
        return self.product_root / "bootstrap"

    @property
    def root_code_root(self) -> Path:
        """The one protected Root code tree (#1817 P1)."""
        return self.product_root / "privileged" / "fpga-root"

    @property
    def control_plane_snapshots(self) -> Path:
        return self.bootstrap_state_root / "control-plane-snapshots"

    @property
    def restart_fence(self) -> Path:
        # Shared by every Bootstrap POST and deployment worker; exclusive by
        # the Bootstrap restart guard (Gate 1 #1582).
        return self.bootstrap_state_root / "bootstrap-restart.lock"

    @property
    def restart_receipt(self) -> Path:
        return self.bootstrap_state_root / "bootstrap-restart-receipt.json"

    @property
    def running_code(self) -> Path:
        return self.bootstrap_state_root / "bootstrap-running-code.json"

    @property
    def engine_selection_journal(self) -> Path:
        return self.bootstrap_state_root / ENGINE_SELECTION_JOURNAL_NAME

    @property
    def operation_state(self) -> Path:
        return operation_state_path(self.bootstrap_state_root)


@dataclass(frozen=True)
class DeploymentRequest:
    release_artifact: Path
    sidecar: Path
    plasma_python: Path
    gateway_host: str
    ppu_id: str | None = None
    facility_id: str | None = None
    display_name: str | None = None
    site_count: int = 8  # Fresh-install topology; existing canonical config wins.
    qualification_fail_health_check: bool = False
    api_transaction_id: str | None = None
    # Kit-pinned Unified OpenOCD engine (already installed by openocd-runtime.py).
    # None = this deployment does not manage the engine selection.
    openocd_engine_id: str | None = None
    # The kit CLI provisions OS dependencies before Python/OpenOCD installation.
    # Internal Host-only transaction fixtures do not provision an OS.
    require_os_dependencies: bool = False
    python_artifact: Path | None = None
    python_sidecar: Path | None = None




@dataclass(frozen=True)
class BundleV3InstallRequest:
    """Device-local B3 install, admitted by the existing Bootstrap API only.

    Exact archive digest and target are checked against device-local policy;
    HTTP can only refer to an already committed/admitted upload_id. Git
    provenance is never an admission or activation qualification.
    """

    archive: Path
    artifact_sha256: str
    target_profile: Mapping[str, str]
    api_transaction_id: str
    # Standard B3 selects the verified Set; stage_only is an explicit exception.
    mode: str = "activate"
    # Only a separately authorized, explicit request may load FPGA hardware.
    fpga_load: bool = False

@dataclass(frozen=True)
class HostOnlyPackageRequest:
    """Never built from HTTP; dry-run target identity comes from a test fixture."""

    archive: Path
    artifact_sha256: str
    target_profile: Mapping[str, str]




@dataclass
class DeploymentRecord:
    schema_version: int
    transaction_id: str
    state: str
    sequence: int
    started_at_epoch_s: float
    updated_at_epoch_s: float
    release_artifact: str
    release_id: str | None = None
    artifact_sha256: str | None = None
    previous_release: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    kind: str = "ppu-runtime"
    module: str | None = None
    source_commit: str | None = None
    api_transaction_id: str | None = None
    package_kind: str | None = None
    asset_activation_previous: dict[str, Any] | None = None
    asset_activation_fpga: bool = False
    activation_snapshot: bool = False


class Journal:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self.path = path
        self.clock = clock
        self.phase_durations_ms: dict[str, float] = {}

    def read(self) -> DeploymentRecord | None:
        try:
            try:
                fd = _open(self.path, os.O_RDONLY | _NOFOLLOW | _CLOEXEC)
            except FileNotFoundError:
                return None
            # On Windows _open verifies the DACL and reparse status of this
            # exact handle; the synthesized POSIX mode is not an ACL.
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                mode = os.fstat(stream.fileno()).st_mode
                if not stat.S_ISREG(mode):
                    raise DeploymentError("deployment journal is not a regular file")
                if sys.platform != "win32" and mode & 0o077:
                    raise DeploymentError(
                        f"deployment journal permissions are too broad: {oct(mode & 0o777)}"
                    )
                payload = json.load(stream)
            if not isinstance(payload, dict):
                raise DeploymentError("deployment journal must contain a JSON object")
            record = DeploymentRecord(**payload)
        except DeploymentError:
            raise
        except (OSError, json.JSONDecodeError, TypeError) as exc:
            raise DeploymentError(f"deployment journal is unreadable: {exc}") from exc
        if record.schema_version != SCHEMA_VERSION:
            raise DeploymentError(
                f"unsupported deployment journal schema: {record.schema_version}"
            )
        if not record.transaction_id or record.sequence < 1:
            raise DeploymentError("deployment journal identity/sequence is invalid")
        return record

    def write(self, record: DeploymentRecord, state: str, **updates: Any) -> None:
        tick = time.monotonic()
        if state == "received":
            self.phase_durations_ms.clear()
            self._phase_started = tick
        else:
            elapsed = (tick - getattr(self, "_phase_started", tick)) * 1000
            self.phase_durations_ms[record.state] = round(
                self.phase_durations_ms.get(record.state, 0.0) + elapsed, 3)
            self._phase_started = tick
            print("plasma-deployment-stage " + json.dumps({
                "transaction_id": record.transaction_id, "phase": record.state,
                "duration_ms": round(elapsed, 3), "monotonic_s": tick,
            }, sort_keys=True), file=sys.stderr)
        record.sequence += 1
        record.state = state
        record.updated_at_epoch_s = self.clock()
        for key, value in updates.items():
            if not hasattr(record, key):
                raise DeploymentError(f"unknown deployment journal field: {key}")
            setattr(record, key, value)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".new")
        payload = json.dumps(asdict(record), indent=2, sort_keys=True) + "\n"
        fd = _open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            os.close(fd)
        os.chmod(temporary, 0o600)
        _replace(temporary, self.path)
        _fsync_directory(self.path.parent)


class _RuntimeQuiesceDenied(DeploymentError):
    """The running Runtime refused (or could not grant) its upgrade quiesce gate."""


class _ReleaseStagingRefused(DeploymentError):
    """The immutable release tree could not be staged; nothing active changed."""


class _PythonRuntimeRefused(DeploymentError):
    """The installed Plasma Python tree is not bound to its verified input; nothing changed."""


PYTHON_EVIDENCE = Path("install") / "python-runtime.json"


def _python_tree_state(product_root: Path, verify: Callable[[Path], None],
                       candidate: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """DEP-B B06-04: prove the installed Plasma Python tree from its binding.

    ``install/python-runtime.json`` records the SHA-256 of the SHA256SUMS the
    Python tool derived from its verified artifact; the tree carries that
    exact file. Integrity is VERIFIED only when the tree verifies against it
    and its digest is the recorded one. A staged ``repair_deferred`` copy is
    proven the same way. No binding at all stays NOT_VERIFIED.
    """
    try:
        evidence = dict(candidate) if candidate is not None else json.loads(
            (product_root / PYTHON_EVIDENCE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"integrity": "NOT_VERIFIED", "detail": "no Python runtime evidence"}
    if not isinstance(evidence, dict) or not _HEX64.fullmatch(str(evidence.get("tree_sha256sums", ""))):
        return {"integrity": "NOT_VERIFIED", "detail": "no Python runtime integrity binding",
                "evidence": evidence if isinstance(evidence, dict) else None}
    python_root = product_root / "python"
    version = evidence.get("python_version")
    if not isinstance(version, str) or re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) is None:
        return {"integrity": "FAILED", "detail": "unsafe Python version"}
    target = python_root / version
    tree = evidence.get("tree") if isinstance(evidence.get("tree"), dict) else {}
    state: dict[str, Any] = {"evidence": evidence, "target": target, "tree": tree}

    def proven(root: Path) -> str | None:
        try:
            # One stat walk (seconds on a PPU) serves the proof witness and the cache key.
            walk = _tree_walk(root)
            fingerprint = _tree_fingerprint(root, walk)
            proof = evidence.get("tree_proof") or {}
            nonce = os.environ.get("PLASMA_DEPLOYMENT_PROOF_ID", "")
            if (isinstance(proof, dict) and _HEX64.fullmatch(nonce)
                    and proof.get("transaction_id") == nonce
                    and proof.get("basis") == "full_per_file_verify"
                    and proof.get("product_root") == str(product_root.resolve())
                    and proof.get("artifact_sha256") == evidence.get("artifact_sha256")
                    and proof.get("tree_sha256sums") == evidence.get("tree_sha256sums")
                    and proof.get("fingerprint_sha256") == _python_fingerprint(root, walk)):
                _TREE_PROOFS[str(root)] = fingerprint
            _verified_tree(root, verify, fingerprint)
            if _sha256_file(root / "SHA256SUMS") != evidence["tree_sha256sums"]:
                return "SHA256SUMS is not the verified input's"
        except Exception as exc:  # damaged, missing or untrusted member
            return str(exc)[:300]
        return None

    if str(tree.get("action", "")).endswith("_deferred"):
        staging = python_root / f".{target.name}.staging"
        damage = proven(staging) if Path(str(tree.get("staged"))) == staging else "staged path is not canonical"
        state.update(integrity="FAILED", staging=staging, repair="pending" if damage is None else "invalid",
                     detail=tree.get("damage") if damage is None else damage)
        return state
    damage = proven(target)
    state.update(integrity="FAILED" if damage else "VERIFIED", detail=damage)
    return state


def _sha256_file(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise DeploymentError(f"not a regular file: {path.name}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class _ControlPlaneNotMutated(DeploymentError):
    """Control-plane snapshot could not be taken; nothing was replaced."""


class _EngineSelectionFailed(DeploymentError):
    """Writing or checking the Kit-pinned engine selection failed before activation."""


class _ControlPlaneInstallFailed(DeploymentError):
    """Control-plane files may be partially replaced; restore the snapshot."""


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


_INSTALL_MISMATCH_DETAIL_LIMIT = 5


def _installed_file_mismatch(install_root: Path, relative: str, expected: str) -> str | None:
    """None when the installed file matches; else ``<relative> <observed state>``."""
    path = install_root / relative
    try:
        if path.is_symlink():
            return f"{relative} reason=symlink expected={expected}"
        if not path.exists():
            return f"{relative} reason=missing expected={expected}"
        if not path.is_file():
            return f"{relative} reason=not_file expected={expected}"
        size = path.stat().st_size
        actual = _file_sha256(path)
    except OSError as exc:
        return f"{relative} reason=unreadable expected={expected} error={type(exc).__name__}:{exc.errno}"
    if actual == expected:
        return None
    return f"{relative} reason=digest expected={expected} actual={actual} size={size}"


INVENTORY_SCHEMA = "plasma.ppu.platform-inventory.v1"
INVENTORY_SERVICES = (
    "plasma-bootstrap.service", "plasma-server.service", "plasma-web.service",
    "plasma-package-control.service", "plasma-site-worker.service",
)
FPGA_ROOT_STATE = Path("/var/lib/plasma-privileged/fpga-deployment-state.json")


_TREE_PROOFS: dict[str, tuple[Any, ...]] = {}
LAST_INSTALL_EVIDENCE = Path("install") / "last-install.json"
# Status reports the result a deployment transaction recorded after its own
# full digest proof; it never walks or re-hashes a tree (seconds per read on a
# PPU, enough to starve uploads and Gateway start-up and to time out callers).
LAST_FULL_VERIFICATION = "last_full_verification_by_deployment_transaction"


def _recorded_verification(path: Path) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """One evidence file a transaction wrote, and when: no tree access."""
    verification: dict[str, Any] = {"basis": LAST_FULL_VERIFICATION, "recorded_at_epoch_s": None,
                                    "live_rehash": "NOT_RUN"}
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        verification["recorded_at_epoch_s"] = path.stat().st_mtime
    except (OSError, ValueError):
        return None, verification
    return (record if isinstance(record, dict) else None), verification


def _release_tree_record(product_root: Path, release: Path) -> dict[str, Any]:
    """Status view of the active release tree from ``install/last-install.json``."""
    record, verification = _recorded_verification(product_root / LAST_INSTALL_EVIDENCE)
    tree = record.get("release_tree") if isinstance(record, dict) else None
    verification["tree_action"] = tree.get("action") if isinstance(tree, dict) else None
    if (not isinstance(record, dict) or record.get("result") != "PASS"
            or record.get("release_id") != release.name
            or Path(str(record.get("release_root"))) != release):
        return {"integrity": "NOT_VERIFIED", "verification": verification,
                "detail": "no full verification recorded for this release by a deployment transaction"}
    return {"integrity": "VERIFIED", "verification": verification, "detail": None}


def _python_tree_record(product_root: Path) -> dict[str, Any]:
    """Status view of the Plasma Python trees from ``install/python-runtime.json``.

    Distinguishes the active tree, a staged pending repair and the last full
    verification result. The tree binding digest alone is never reported as a
    live verification; the per-file proof stays in the deployment transaction.
    """
    record, verification = _recorded_verification(product_root / PYTHON_EVIDENCE)
    if record is None:
        return {"integrity": "NOT_VERIFIED", "detail": "no Python runtime evidence",
                "verification": verification}
    if not _HEX64.fullmatch(str(record.get("tree_sha256sums", ""))):
        return {"integrity": "NOT_VERIFIED", "detail": "no Python runtime integrity binding",
                "evidence": record, "verification": verification}
    target = product_root / "python" / str(record.get("python_version"))
    tree = record.get("tree") if isinstance(record.get("tree"), dict) else {}
    verification.update(result=record.get("integrity"), tree_action=tree.get("action"))
    trees: dict[str, Any] = {"active": str(target), "staging": None, "repair": None}
    state: dict[str, Any] = {"evidence": record, "verification": verification, "trees": trees}
    if tree.get("action") == "repair_deferred":
        staging = target.with_name(f".{target.name}.staging")
        trees.update(staging=str(staging),
                     repair="pending" if staging.is_dir() and not staging.is_symlink() else "staging_missing")
        # The active tree failed its last full proof; the staged copy replaces it after quiesce.
        return {**state, "integrity": "FAILED", "detail": tree.get("damage")}
    return {**state, "integrity": "VERIFIED" if record.get("integrity") == "VERIFIED" else "NOT_VERIFIED",
            "detail": None}


def _tree_walk(root: Path) -> list[tuple[str, os.stat_result]]:
    """One ``lstat`` of every member below ``root``."""
    return [(path.relative_to(root).as_posix(), path.lstat()) for path in [root, *sorted(root.rglob("*"))]]


def _tree_fingerprint(root: Path, walk: list[tuple[str, os.stat_result]] | None = None) -> tuple[Any, ...]:
    return tuple((name, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
                 for name, info in (_tree_walk(root) if walk is None else walk))


def _python_fingerprint(root: Path, walk: list[tuple[str, os.stat_result]] | None = None) -> str:
    # Same witness as the Python installer; only valid with its fresh scope nonce.
    digest = hashlib.sha256()
    for name, info in (_tree_walk(root) if walk is None else walk):
        digest.update(
            f"{name}\0{info.st_mode}\0{info.st_size}\0"
            f"{info.st_mtime_ns}\0{info.st_ctime_ns}\0{info.st_ino}\0{info.st_dev}\n".encode("utf-8", "surrogateescape"))
    return digest.hexdigest()


def _verified_tree(root: Path, verify: Callable[[Path], None],
                   fingerprint: tuple[Any, ...] | None = None) -> None:
    """Full digest proof, re-run whenever any member's stat identity changes.

    ``fingerprint`` is the caller's stat walk taken just now; the post-proof
    walk below still re-checks the tree after any full verification.
    """
    fingerprint = _tree_fingerprint(root) if fingerprint is None else fingerprint
    if _TREE_PROOFS.get(str(root)) == fingerprint:
        return
    _TREE_PROOFS.pop(str(root), None)
    verify(root)
    if _tree_fingerprint(root) != fingerprint:
        raise DeploymentError("tree changed during verification")
    _TREE_PROOFS[str(root)] = fingerprint


def _systemd_unit_states(units: Sequence[str]) -> dict[str, str]:
    """``systemctl is-active`` per unit; an unavailable systemd is UNKNOWN."""
    try:
        completed = subprocess.run(["systemctl", "is-active", *units], capture_output=True,
                                   text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return {}
    states = completed.stdout.split()
    if len(states) != len(units):
        return {}
    return dict(zip(units, states))


def _running(units: Mapping[str, str], required: Sequence[str]) -> Any:
    if not all(unit in units for unit in required):
        return "UNKNOWN"
    return all(units[unit] == "active" for unit in required)


def _fpga_inventory(helper: ModuleType, product: Path, assets: Mapping[str, Any],
                    target: Mapping[str, Any] | None, *, root_state: Path = FPGA_ROOT_STATE,
                    _proofs: dict | None = None) -> dict[str, Any]:
    """Installed (Active Set Image) vs Loaded (Root journal) vs Qualified (never here)."""
    item = {"id": "fpga-image", "version": None, "installed": False, "integrity": "NOT_VERIFIED",
            "running": "NOT_APPLICABLE", "active": False, "loaded": "UNKNOWN",
            "qualification": "NOT_VERIFIED", "detail": None}
    checks: list[dict[str, Any]] = []
    image = None
    if assets.get("state") == "ACTIVE":
        try:
            if helper.bundle_has_fpga_image(product, assets["asset_set_sha256"], _proofs=_proofs):
                image = helper.resolve_staged_fpga_handoff(product, assets["asset_set_sha256"], _proofs=_proofs)["fpga_image"]
        except Exception as exc:
            item.update(integrity="FAILED", detail=str(exc)[:200])
    if image is not None:
        item.update(version=image["image_id"], installed=True, active=True, integrity="VERIFIED",
                    image={key: image[key] for key in ("package_id", "package_version", "bin_sha256",
                                                       "hwh_sha256", "manifest_sha256", "board_id",
                                                       "fpga_part", "abi_version_claim")})
        if isinstance(target, Mapping):
            checks.append({"check": "fpga_image_target",
                           "result": "PASS" if (image["board_id"], image["fpga_part"])
                           == (target.get("board"), target.get("fpga_part")) else "FAIL",
                           "detail": {"image": [image["board_id"], image["fpga_part"]]}})
    try:
        state = json.loads(root_state.read_text(encoding="utf-8"))
        loaded = {key: state.get(key) for key in ("status", "image_id", "firmware_sha256", "boot_id")}
    except (OSError, ValueError, AttributeError):
        loaded = None
    if isinstance(loaded, dict):
        item["loaded_image"] = loaded
        if image is not None:
            # Same image identity AND bytes; boot/session ownership is the Root's.
            item["loaded"] = (loaded["status"] == "IMAGE" and loaded["image_id"] == image["image_id"]
                              and loaded["firmware_sha256"] == image["bin_sha256"])
    if not item["installed"] and item["detail"] is None:
        item["detail"] = "no FPGA Image in the Active Asset Set"
    return {"component": item, "checks": checks}


def _hardware_profile(product: Path, target: Mapping[str, Any] | None,
                      hardware_revision: str | None, machine: str) -> dict[str, Any]:
    """Declared (root-provisioned) and observed values are kept apart."""
    memory = None
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemTotal:"):
                memory = int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        memory = None
    try:
        usage = shutil.disk_usage(product if product.exists() else product.parent)
        storage = {"path": str(product), "total_bytes": usage.total, "free_bytes": usage.free}
    except OSError:
        storage = None
    return {
        "declared": {"target": dict(target) if isinstance(target, Mapping) else None,
                     "hardware_revision": hardware_revision,
                     "source": "root-provisioned target profile"},
        "observed": {"cpu_architecture": machine, "cpu_count": os.cpu_count(),
                     "memory_bytes": memory, "storage": storage},
        "sites": {"design_capacity": 8, "physically_installed": "UNKNOWN",
                  "interface_capability": "UNKNOWN"},
    }


def _fsync_directory(path: Path) -> None:
    if sys.platform == "win32":
        return
    fd = _open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_private_atomic(path: Path, payload: bytes, mode: int) -> None:
    temporary = path.with_name(path.name + ".new")
    if path.is_symlink() or temporary.is_symlink():
        raise DeploymentError(f"CONTROL_PLANE_DESTINATION_SYMLINK:{path.name}")
    fd = _open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        os.close(fd)
    os.chmod(temporary, mode)
    _replace(temporary, path)
    _fsync_directory(path.parent)


def _root_code_verifier(plane: Any) -> ModuleType:
    """The release's own closure verifier (CODE_FILES, manifest format),
    compiled from the verified bytes without writing bytecode beside them."""
    source = plane.root / "ppu_privileged_source.py"
    name = "plasma_ppu_root_code_verifier_release"
    module = ModuleType(name)
    module.__file__ = str(source)
    sys.modules[name] = module
    try:
        exec(compile(source.read_bytes(), str(source), "exec"), module.__dict__)
    finally:
        sys.modules.pop(name, None)
    return module


RUNTIME_CONTROL_SOCKET = Path("/run/plasma-server/control.sock")
RUNTIME_RESTART_QUIESCE_TTL_S = 60


def _runtime_control_call(path: Path | None, request: Mapping[str, Any],
                          *, mock_windows_instance: str | None = None) -> Any:
    """One request on the Runtime's private control socket (trusted node only).

    Self-contained on purpose: the Runtime upgrade runs this module from the
    Z2 PS kit ``scripts/`` directory, which ships no sibling helper modules.
    It leaves no open connection, so it cannot stall the Runtime's graceful
    shutdown (Python >= 3.12.1 Server.wait_closed()). ``FileNotFoundError`` /
    ``ConnectionRefusedError`` mean no Runtime listens.
    """
    if sys.platform == "win32":
        return runtime_call(mock_windows_instance, dict(request))
    path = RUNTIME_CONTROL_SOCKET if path is None else path
    if (not isinstance(path, Path) or not path.is_absolute()
            or path.is_symlink() or path.parent.is_symlink()):
        raise _RuntimeQuiesceDenied("RUNTIME_CONTROL_SOCKET_UNTRUSTED")
    node = path.stat()
    directory = path.parent.stat()
    if (not stat.S_ISSOCK(node.st_mode) or node.st_mode & 0o077
            or not stat.S_ISDIR(directory.st_mode) or directory.st_mode & 0o022
            or node.st_uid != directory.st_uid):
        raise _RuntimeQuiesceDenied("RUNTIME_CONTROL_SOCKET_UNTRUSTED")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as control:
        control.settimeout(5)
        control.connect(str(path))
        control.sendall(json.dumps(dict(request)).encode() + b"\n")
        buffer = bytearray()
        while b"\n" not in buffer:
            chunk = control.recv(4096)
            if not chunk or len(buffer) + len(chunk) > 65536:
                raise ValueError("runtime control reply is invalid")
            buffer.extend(chunk)
        return json.loads(bytes(buffer).split(b"\n", 1)[0])


def quiesce_runtime_for_restart(
    socket_path: Path | None = None,
    ttl_s: int = RUNTIME_RESTART_QUIESCE_TTL_S,
    *, release_token: str | None = None,
) -> dict[str, Any]:
    """Acquire the running Runtime's bounded TTL quiesce before an upgrade restart.

    Same gate as the runtime-activation helper: refused while any execution
    lease exists; blocks new Job/Package admission until the TTL expires or
    the process restarts.
    """
    request = ({"operation": "quiesce", "ttl_s": ttl_s} if release_token is None
               else {"operation": "release", "token": release_token})
    try:
        record = _runtime_control_call(socket_path, request)
    except _RuntimeQuiesceDenied:
        raise
    except (FileNotFoundError, ConnectionRefusedError) as exc:
        raise _RuntimeQuiesceDenied("RUNTIME_CONTROL_SOCKET_UNAVAILABLE") from exc
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise _RuntimeQuiesceDenied("RUNTIME_RESTART_QUIESCE_TRANSPORT_UNAVAILABLE") from exc
    if (not isinstance(record, dict) or record.get("ok") is not True
            or not isinstance(record.get("result"), dict)
            or (release_token is None and (record["result"].get("ttl_s") != ttl_s
                                          or type(record["result"].get("token")) is not str))):
        message = ""
        if isinstance(record, dict) and isinstance(record.get("error"), dict):
            message = str(record["error"].get("message") or "")[:200]
        raise _RuntimeQuiesceDenied("RUNTIME_RESTART_QUIESCE_NOT_GRANTED" + (f": {message}" if message else ""))
    return dict(record["result"])


# --- DPS-01: the PPU Operation State ------------------------------------------
#
# Bootstrap is the single PPU-wide Operation State authority. The published
# gate holds BOOTING, IDLE, DEPLOYMENT or RECOVERY; PROGRAMMING is IDLE while
# the Runtime holds its existing Batch Resource Reservation or execution lease
# (the Runtime keeps Site/Job/Reservation ownership). The Runtime admits a new
# Reservation only while the gate reads IDLE, under its _execution_lock; a
# deployment publishes DEPLOYMENT first and then observes the Runtime under
# that same lock. Either order leaves exactly one winner, across processes.
# The gate is a projection of the durable deployment records and the Runtime
# Reservation, not a second journal: Bootstrap rebuilds it at every start, and
# tmpfs clears it on reboot (absent = not IDLE: fail closed).

OPERATION_STATE_SCHEMA = "plasma.ppu.operation-state.v1"
OPERATION_STATES = ("BOOTING", "IDLE", "PROGRAMMING", "DEPLOYMENT", "RECOVERY")
GATE_STATES = frozenset({"BOOTING", "IDLE", "DEPLOYMENT", "RECOVERY"})
OPERATION_STATE_PATH = Path("/run/plasma-bootstrap/operation-state.json")
PRODUCTION_BOOTSTRAP_STATE_ROOT = Path("/var/lib/plasma-bootstrap")


def operation_state_path(bootstrap_state_root: Path) -> Path:
    """The production gate lives on tmpfs where the Runtime can read it; a
    non-production state root (host tests, labs) keeps it beside its state."""
    return (OPERATION_STATE_PATH if bootstrap_state_root == PRODUCTION_BOOTSTRAP_STATE_ROOT
            else bootstrap_state_root / "operation-state.json")


class OperationRefused(DeploymentError):
    """The PPU Operation State does not admit the requested operation."""

    def __init__(self, code: str, detail: Any = None) -> None:
        super().__init__(code if detail is None else f"{code}: {detail}")
        self.code, self.detail = code, detail


def runtime_admission(socket_path: Path | None, *,
                      mock_windows_instance: str | None = None) -> dict[str, Any]:
    """One coherent Runtime observation: Reservation, execution lease and
    quiesce under the Runtime's _execution_lock (``status`` operation).

    DOWN: no Runtime listens (it cannot admit anything). UNKNOWN: it answered
    unusably or timed out - never proof of idleness or SAFE_OFF.
    """
    try:
        request = {"operation": "status"}
        reply = (_runtime_control_call(socket_path, request, mock_windows_instance=mock_windows_instance)
                 if mock_windows_instance is not None else _runtime_control_call(socket_path, request))
    except (FileNotFoundError, ConnectionRefusedError):
        return {"state": "DOWN"}
    except (_RuntimeQuiesceDenied, OSError, ValueError, UnicodeDecodeError) as exc:
        return {"state": "UNKNOWN", "detail": type(exc).__name__}
    result = reply.get("result") if isinstance(reply, dict) and reply.get("ok") is True else None
    execution = result.get("execution") if isinstance(result, dict) else None
    reservation = result.get("resource_reservation") if isinstance(result, dict) else None
    if (not isinstance(execution, dict) or type(execution.get("busy")) is not bool
            or not isinstance(reservation, dict) or not isinstance(reservation.get("state"), str)
            or type(result.get("active")) is not bool):
        return {"state": "UNKNOWN", "detail": "status reply is invalid"}
    observed = {"resource_reservation": reservation["state"], "execution_busy": execution["busy"],
                "quiesce_active": result["active"]}
    if reservation["state"] == "RECOVERY_REQUIRED":
        return {"state": "RECOVERY_REQUIRED", **observed}
    busy = execution["busy"] or reservation["state"] != "NONE" or result["active"]
    return {"state": "BUSY" if busy else "IDLE", **observed}


def _process_start(pid: int) -> str | None:
    if sys.platform == "win32":
        return fcntl.process_start(pid)
    if sys.platform == "darwin":  # built-in Mock only: macOS has no /proc
        import ctypes
        import struct
        info = ctypes.create_string_buffer(136)  # struct proc_bsdinfo (PROC_PIDTBSDINFO = 3)
        if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo(
                ctypes.c_int(pid), 3, ctypes.c_uint64(0), info, len(info)) != len(info):
            return None
        return "%d.%06d" % struct.unpack_from("=QQ", info, 120)  # pbi_start_tvsec, _tvusec
    try:
        stat_line = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    return stat_line.rsplit(")", 1)[-1].split()[19]


def operation_owner(kind: str, owner_id: str, *, force: bool = False) -> dict[str, Any]:
    pid = os.getpid()
    return {"kind": kind, "id": owner_id, "force": force, "pid": pid,
            "process_start": _process_start(pid)}


def owner_alive(owner: Mapping[str, Any] | None) -> bool:
    if not isinstance(owner, Mapping) or type(owner.get("pid")) is not int:
        return False
    start = _process_start(owner["pid"])
    return start is not None and start == owner.get("process_start")


class OperationGate:
    """Read-modify-write of the published gate under one short flock."""

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time,
                 mock_windows_instance: str | None = None) -> None:
        self.path, self.clock = path, clock
        self.mock_windows_instance = mock_windows_instance

    @contextmanager
    def locked(self):
        self.path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        fd = _open(self.path.with_name(self.path.name + ".lock"),
                     os.O_RDWR | os.O_CREAT | _CLOEXEC | _NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def read(self) -> dict[str, Any] | None:
        try:
            # On Windows _open shares delete, so a reader never blocks _write.
            with os.fdopen(_open(self.path, os.O_RDONLY | _CLOEXEC), encoding="utf-8") as stream:
                record = json.load(stream)
        except (OSError, ValueError):
            return None
        if (not isinstance(record, dict) or record.get("schema") != OPERATION_STATE_SCHEMA
                or record.get("operation_state") not in GATE_STATES):
            return None
        return record

    def state(self) -> str:
        record = self.read()
        return record["operation_state"] if record else "BOOTING"

    def _write(self, state: str, *, reason: str | None, owner: Mapping[str, Any] | None = None,
               **extra: Any) -> dict[str, Any]:
        now = self.clock()
        record = {"schema": OPERATION_STATE_SCHEMA, "operation_state": state, "reason": reason,
                  "owner": dict(owner) if owner else None, "since_epoch_s": now,
                  "progress_epoch_s": now, **extra}
        _write_private_atomic(self.path, json.dumps(record, sort_keys=True).encode(), 0o644)
        return record

    @staticmethod
    def _owned(current: Mapping[str, Any] | None, owner_id: str) -> bool:
        return bool(current and current["operation_state"] == "DEPLOYMENT"
                    and (current.get("owner") or {}).get("id") == owner_id)

    def transition(self, state: str, *, reason: str | None, owner_id: str | None = None,
                   expect: str | None = None, **extra: Any) -> dict[str, Any] | None:
        """Leave the current state. With ``owner_id`` only the DEPLOYMENT that
        owner holds is left, with ``expect`` only that state: a stale or
        foreign finisher changes nothing (returns None)."""
        if state not in GATE_STATES:
            raise ValueError(state)
        with self.locked():
            current = self.read()
            if owner_id is not None and not self._owned(current, owner_id):
                return None
            if expect is not None and (current["operation_state"] if current else "BOOTING") != expect:
                return None
            return self._write(state, reason=reason, **extra)

    def release(self, owner_id: str) -> dict[str, Any] | None:
        """Undo a claim that did nothing: back to the state it was taken from."""
        with self.locked():
            current = self.read()
            if not self._owned(current, owner_id):
                return None
            return self._write(current.get("previous_state") or "BOOTING",
                               reason="deployment not started")

    def bind(self, owner_id: str, **fields: Any) -> bool:
        """Record owner facts (upload id) and progress on the held DEPLOYMENT."""
        with self.locked():
            current = self.read()
            if not self._owned(current, owner_id):
                return False
            current["owner"].update(fields)
            current["progress_epoch_s"] = self.clock()
            _write_private_atomic(self.path, json.dumps(current, sort_keys=True).encode(), 0o644)
            return True

    def progress(self, owner_id: str) -> bool:
        return self.bind(owner_id)

    def claim_deployment(self, owner: Mapping[str, Any], *, runtime_control_socket: Path | None,
                         local: bool = False,
                         safety: Callable[[], list[str]] | None = None) -> dict[str, Any]:
        """IDLE -> DEPLOYMENT, or RECOVERY -> DEPLOYMENT for an authorized Force.

        ``local`` is the explicit engineer's device-local Coordinator (SSH
        rescue): it may also start from BOOTING, and from a DEPLOYMENT whose
        owning process no longer exists, so no dead owner locks software out.
        Programming exclusion and SAFE_OFF evidence are never relaxed.
        """
        force = bool(owner.get("force"))
        with self.locked():
            current = self.read()
            state = current["operation_state"] if current else "BOOTING"
            allowed = {"RECOVERY"} if force else {"IDLE"}
            if local:
                allowed = {"IDLE", "RECOVERY", "BOOTING"}
                if state == "DEPLOYMENT" and not owner_alive((current or {}).get("owner")):
                    allowed.add("DEPLOYMENT")
            if state not in allowed:
                raise OperationRefused("OPERATION_STATE_" + state, {
                    "operation_state": state, "force_required": state == "RECOVERY"})
            blockers = list(safety()) if safety is not None else []
            if blockers:
                raise OperationRefused("DEPLOYMENT_SAFETY_BLOCKED", blockers)
            if local and state != "IDLE":
                owner, force = {**owner, "force": True}, True
            claimed = self._write("DEPLOYMENT", reason="force" if force else "deployment",
                                  owner=owner, previous_state=state)
            runtime = (runtime_admission(runtime_control_socket, mock_windows_instance=self.mock_windows_instance)
                       if self.mock_windows_instance is not None else runtime_admission(runtime_control_socket))
            # Dekker check after publishing DEPLOYMENT: never over an active
            # or unanswerable Runtime. DOWN (no Runtime listening) holds no
            # lease and cannot admit a Reservation while the gate says
            # DEPLOYMENT, so a broken Runtime never blocks its own repair.
            if runtime["state"] not in {"IDLE", "DOWN"}:
                self._write(state, reason=(current or {}).get("reason"),
                            owner=(current or {}).get("owner"))
                raise OperationRefused(
                    "PROGRAMMING_ACTIVE" if runtime["state"] == "BUSY"
                    else "RUNTIME_ADMISSION_" + runtime["state"], runtime)
            claimed["runtime_admission"] = runtime
            return claimed


# Runtime DOWN under Force: the Embedded seal-recovery preconditions stand in
# for the Runtime's quiesce (no seal, no per-Site admission record, no OpenOCD,
# no FPGA reload). Any unobservable item is a blocker, never SAFE_OFF.
SITE_SEAL_DIR = Path("/run/plasma-z2-swd05/seals")
SITE_ADMISSION_RECORD_DIR = Path("/run/plasma-z2-swd05")
FPGA_RELOAD_FENCE = Path("/run/lock/plasma-mmio.lock")


def _openocd_running() -> bool | None:
    try:
        out = subprocess.run(["pgrep", "-x", "openocd"], capture_output=True, text=True,
                             env={"PATH": "/usr/bin:/bin"}, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return None if out.returncode not in (0, 1) else bool(out.stdout.split())


def runtime_down_hardware_blockers() -> list[str]:
    blockers = []
    for directory, pattern, code in (
            (SITE_SEAL_DIR, r"site[1-9][0-9]*\.sealed", "SITE_SEALED"),
            (SITE_ADMISSION_RECORD_DIR, r"swd-site[1-9][0-9]*-admission", "SITE_ADMISSION_RECORD_PRESENT")):
        try:
            names = os.listdir(directory)
        except FileNotFoundError:
            names = []
        except OSError:
            blockers.append(code + "_UNKNOWN")
            continue
        if any(re.fullmatch(pattern, name) for name in names):
            blockers.append(code)
    running = _openocd_running()
    if running is not False:
        blockers.append("OPENOCD_RUNNING" if running else "OPENOCD_STATE_UNKNOWN")
    try:
        fd = _open(FPGA_RELOAD_FENCE, os.O_RDONLY | _NOFOLLOW | _CLOEXEC)
    except FileNotFoundError:
        fd = None
    except OSError:
        blockers.append("FPGA_RELOAD_FENCE_UNKNOWN")
        fd = None
    if fd is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)   # never blocks a loader
        except BlockingIOError:
            blockers.append("FPGA_RELOAD_FENCE_HELD")
        except OSError:
            blockers.append("FPGA_RELOAD_FENCE_UNKNOWN")
        finally:
            os.close(fd)
    return blockers


# Units an installed PPU keeps off; nothing is uninstalled and every other unit
# is left alone. Unattended APT work writes to the SD card during production
# (#1939); only its schedule is turned off, manual updates still work. The
# Controller sets the PPU's clock (#1904), so no NTP client may set it as well.
APT_TIMERS = ("apt-daily.timer", "apt-daily-upgrade.timer")
NTP_SERVICES = ("chrony.service", "systemd-timesyncd.service")


def _unit_states(names: Sequence[str], runner=None) -> dict[str, str]:
    """``absent``, ``off``, or the systemd state of a unit that can still run."""
    states = {}
    for name in names:
        result = (runner or subprocess.run)(
            ["systemctl", "show", "-p", "LoadState,UnitFileState,ActiveState", name],
            capture_output=True, text=True, check=False)
        shown = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        load, unit, active = (shown.get(key) for key in ("LoadState", "UnitFileState", "ActiveState"))
        if result.returncode or not load or not active:
            raise DeploymentError(f"cannot read the state of {name}")
        if load == "not-found" and active == "inactive":
            states[name] = "absent"
        elif unit in {"disabled", "masked"} and active in {"inactive", "failed"}:
            states[name] = "off"
        else:
            states[name] = f"{unit or load}/{active}"
    return states


def _units_on(states: Mapping[str, str]) -> list[str]:
    return [name for name, state in states.items() if state not in {"absent", "off"}]


def _os_dependency_evidence(runner=None) -> dict[str, Any]:
    timers, clocks = _unit_states(APT_TIMERS, runner), _unit_states(NTP_SERVICES, runner)
    if _units_on(timers):
        raise DeploymentError(f"automatic APT updates are still on: {timers}")
    if _units_on(clocks):
        raise DeploymentError(f"another service still sets the PPU clock: {clocks}")
    return {"automatic_apt": timers, "ntp_services": clocks}


def _provision_os_dependencies(*, runner=None,
                               before_mutation: Callable[[], None] = lambda: None) -> dict[str, Any]:
    """Turn those units off, under the Coordinator lock and Job exclusion."""
    action = "reused"
    units = _units_on(_unit_states((*APT_TIMERS, *NTP_SERVICES), runner))
    if units:
        before_mutation()
        # Stops the schedule only. An APT job that already runs is not killed.
        result = (runner or subprocess.run)(["systemctl", "disable", "--now", *units],
                                            capture_output=True, text=True, check=False)
        if result.returncode:
            raise DeploymentError("OS provisioning failed: systemctl: "
                                  f"{(result.stderr or result.stdout)[-1200:]}")
        action = "configured"
    return {"action": action, **_os_dependency_evidence(runner)}


class DeploymentLockBusy(DeploymentError):
    """Another transaction holds deployment.lock. Raised before the journal is
    read and before any write of the refused transaction."""


# One line on stdout plus exit 3: this transaction was refused before any
# mutation. The same form as the Kit refusal (ppu-bootstrap-kit.py).
PREINSTALL_REFUSAL_PREFIX = "PLASMA_PREINSTALL_REFUSAL="
EXIT_PREINSTALL_REFUSED = 3


# The Bootstrap keeps its proof values for a later reconciliation only if the
# engine it starts has this check (#2119).
INSTALL_REQUIRES_LIVE_API_RECORD = True


class DeploymentCoordinator:
    def __init__(
        self,
        *,
        paths: DeploymentPaths,
        installer: ModuleType,
        clock: Callable[[], float] = time.time,
        transaction_id_factory: Callable[[], str] = lambda: str(uuid.uuid4()),
        root_bundle_loader: Callable[[str], Mapping[str, Any]] | None = None,
        quiescence_lease: Callable[[], Any] | None = None,
        runtime_restart_quiesce: Callable[[], Any] | None = None,
        runtime_control_socket: Path | None = None,
        engine_require_root: bool = True,
        mock_windows_instance: str | None = None,
    ) -> None:
        self.paths = paths
        # Root ownership of engine files is part of the Worker's own check;
        # only Host-only tests running unprivileged turn it off.
        self.engine_require_root = engine_require_root
        self.installer = installer
        self.clock = clock
        self.transaction_id_factory = transaction_id_factory
        self.journal = Journal(paths.journal, clock)
        # Host-only tests inject fakes; production uses the fixed Root Entry
        # and the Runtime's connection-held Job quiesce lease.
        self.root_bundle_loader = root_bundle_loader
        self.quiescence_lease = quiescence_lease
        self.runtime_restart_quiesce = runtime_restart_quiesce
        # The Runtime control socket the Job-admission lease is borrowed from.
        # ``None`` keeps the helper's fixed production socket. Only the
        # Bootstrap service configuration supplies another one (U10 D2).
        self.runtime_control_socket = runtime_control_socket
        self.mock_windows_instance = mock_windows_instance

    @staticmethod
    def qualify_bundle_v3_admission(
        archive: Path, *, expected_sha256: str,
        target_profile: Mapping[str, str],
    ) -> dict[str, Any]:
        """One read-only B2/B3 preflight for the canonical Bundle v3.

        The Bootstrap API owns upload transport and owner authorization; this
        Engine owns Bundle verification, static FPGA qualification and the
        canonical admission plan. This writes no journal or active pointer.
        B3 independently verifies the ZIP again *under* deployment.lock.
        """
        contract_path = Path(__file__).with_name("ppu_unified_deployment.py")
        spec = importlib.util.spec_from_file_location(
            "plasma_bundle_v3_engine_admission", contract_path,
        )
        if spec is None or spec.loader is None:
            raise BundleV3AdmissionVerificationDenied("BUNDLE_VERIFIER_UNAVAILABLE")
        contract = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = contract
        spec.loader.exec_module(contract)
        try:
            verified = contract.verify_host_only_artifact(
                archive, expected_sha256=expected_sha256,
                target_profile=target_profile,
            )
        except contract.UnifiedDeploymentError as exc:
            raise BundleV3AdmissionVerificationDenied(str(exc)) from exc
        if (not isinstance(verified, contract.VerifiedBundle)
                or verified.kind != "bundle" or verified.schema != contract.BUNDLE_SCHEMA):
            raise BundleV3AdmissionVerificationDenied("PACKAGE_KIND_MISMATCH")

        fpga_path = Path(__file__).with_name("ppu_fpga_qualification.py")
        fpga_spec = importlib.util.spec_from_file_location(
            "plasma_bundle_v3_engine_fpga_qualification", fpga_path,
        )
        if fpga_spec is None or fpga_spec.loader is None:
            raise BundleV3AdmissionQualificationDenied("FPGA_QUALIFIER_UNAVAILABLE")
        fpga = importlib.util.module_from_spec(fpga_spec)
        sys.modules[fpga_spec.name] = fpga
        fpga_spec.loader.exec_module(fpga)
        try:
            fpga_qualification = fpga.qualify_bundle_fpga(
                archive, verified, trusted_target=target_profile,
            )
        except fpga.FpgaQualificationDenied as exc:
            raise BundleV3AdmissionQualificationDenied(str(exc)) from exc

        return {
            "package": verified.name,
            "kind": verified.kind,
            "version": verified.version,
            "source_commit": verified.source_commit,
            "archive_sha256": verified.archive_sha256,
            "files": [dict(path=item.path, sha256=item.sha256, size=item.size,
                           executable=item.executable) for item in verified.files],
            "target": dict(verified.target),
            "requested_actions": list(verified.actions),
            "execution_permitted": False,
            "fpga_qualification": fpga_qualification,
            "purpose": verified.purpose,
            "packages": [
                {"id": package.id, "kind": package.kind, "version": package.version,
                 "requires": list(package.requires),
                 "files": [item.path for item in package.files]}
                for package in verified.packages
            ],
            "bundle_schema": verified.schema,
        }

    @staticmethod
    def _stage_c_paths():
        return {"systemd": ("plasma-package@.service", "plasma-site-worker.service",
                "plasma-package-control.service", "plasma-server.service.d/50-package-actions.conf")}

    def _plan_bootstrap_units(self, plane, gateway_host):
        # Renderer code comes from the verified release; deployment addresses
        # come from the root-owned installed unit, never a factory IP default.
        def load(name):
            source = plane.root / name
            module = ModuleType("plasma_update_" + name.replace("-", "_").replace(".", "_"))
            module.__file__ = str(source)
            sys.modules[module.__name__] = module
            try:
                exec(compile(source.read_bytes(), str(source), "exec"), module.__dict__)
            finally:
                sys.modules.pop(module.__name__, None)
            return module
        base, factory = load("ppu-bootstrap.py"), load("ppu-bootstrap-installer.py")
        host, port = gateway_host, 18081
        unit = self.paths.systemd_root / "plasma-bootstrap.service"
        if unit.is_symlink():
            raise DeploymentError("BOOTSTRAP_UNIT_SYMLINK")
        if unit.exists():
            commands = [line[len("ExecStart="):] for line in unit.read_text().splitlines()
                        if line.startswith("ExecStart=")]
            if len(commands) != 1:
                raise DeploymentError("BOOTSTRAP_UNIT_EXECSTART_INVALID")
            argv = shlex.split(commands[0])
            if (len(argv) != 7 or argv[0] != "/usr/bin/python3"
                    or argv[2] != "serve" or argv[3] != "--host" or argv[5] != "--port"):
                raise DeploymentError("BOOTSTRAP_UNIT_EXECSTART_INVALID")
            host, port = argv[4], int(argv[6])
        return {
            "plasma-bootstrap.service": base.render_systemd_unit(
                python_executable="/usr/bin/python3",
                script_path=str(self.paths.bootstrap_install_root / "ppu-bootstrap-service.py"),
                host=host, port=port),
            "plasma-enroll-boot.service": factory.render_enroll_boot_unit(
                python_executable="/usr/bin/python3",
                script_path=str(self.paths.bootstrap_install_root / "ppu-enroll.py"),
                state_root=str(self.paths.bootstrap_state_root)),
        }

    def _install_bootstrap_units(self, units):
        changed = []
        self.paths.systemd_root.mkdir(parents=True, exist_ok=True)
        for name, text in units.items():
            path = self.paths.systemd_root / name
            payload = text.encode()
            if path.is_symlink():
                raise DeploymentError("BOOTSTRAP_UNIT_SYMLINK")
            if not path.is_file() or path.read_bytes() != payload or stat.S_IMODE(path.stat().st_mode) != 0o644:
                _write_private_atomic(path, payload, 0o644)
                changed.append("systemd/" + name)
            if path.read_bytes() != payload:
                raise DeploymentError("BOOTSTRAP_UNIT_UNVERIFIED")
        if changed:
            self.installer._systemctl("daemon-reload")
        self.installer._systemctl("enable", "--no-reload", *units)
        wants = self.paths.systemd_root / "multi-user.target.wants"
        if wants.is_symlink():
            raise DeploymentError("UNIT_ENABLEMENT_TARGET_INVALID")
        for name in units:
            link = wants / name
            unit = self.paths.systemd_root / name
            if (not link.is_symlink() or link.resolve(strict=True) != unit.resolve(strict=True)):
                raise DeploymentError(f"UNIT_ENABLEMENT_UNVERIFIED:{name}")
        return changed

    def _stop_python_consumers(self):
        # Quiesce only stops admission; process exit is a separate requirement.
        self.installer.stop_python_consumers(self._installer_paths())

    def _write_python_selection(self, evidence):
        directory = self.paths.product_root / PYTHON_EVIDENCE.parent
        if directory.is_symlink() or directory.exists() and not directory.is_dir():
            raise DeploymentError("PYTHON_EVIDENCE_DIRECTORY_INVALID")
        directory.mkdir(mode=0o755, parents=True, exist_ok=True)
        directory.chmod(0o755)
        _write_private_atomic(self.paths.product_root / PYTHON_EVIDENCE,
            (json.dumps(evidence, indent=2, sort_keys=True) + "\n").encode(), 0o644)

    def _restore_python(self, saved):
        if saved is None:
            return
        target, staging, preserved = (Path(saved[k]) for k in ("target", "staging", "preserved"))
        root = self.paths.product_root / "python"
        if (target.parent != root or staging != target.with_name("." + target.name + ".staging")
                or preserved.parent != root or not preserved.name.startswith(target.name + ".previous-")
                or any(p.is_symlink() for p in (root, target, staging, preserved))):
            raise DeploymentError("PYTHON_RECOVERY_PATH_INVALID")
        if preserved.exists():
            # The old directory is never deleted. Keep a failed candidate too.
            if target.exists():
                rejected = preserved.with_name(preserved.name + ".rejected")
                if rejected.exists():
                    raise DeploymentError("PYTHON_RECOVERY_TARGET_BUSY")
                _replace(target, rejected)
                _fsync_directory(root)
            _replace(preserved, target)
            _fsync_directory(root)
        elif not saved["existed"] and target.exists():
            _replace(target, preserved.with_name(preserved.name + ".rejected"))
            _fsync_directory(root)
        if saved["existed"] and saved["action"] != "repair_deferred":
            self.installer._verify_internal_hashes(target)
        elif saved["action"] == "repair_deferred":
            raise DeploymentError("PREVIOUS_PYTHON_DAMAGED_RECOVERY_REQUIRED")

    def _recover_runtime_activation(self, record):
        # Same operation gate, Runtime quiescence and hardware-down observations
        # as a new activation. No journal/Boot-ID clearing or hardware replay.
        if not self._runtime_down_under_force():
            (self.runtime_restart_quiesce or quiesce_runtime_for_restart)()
        snapshot = self.paths.control_plane_snapshots / record.transaction_id
        self._restore_engine_selection(record.transaction_id, "interrupted_activation")
        self._rollback_control_plane(snapshot, restart_runtime=True)

    def _complete_python_repair(self, state: Mapping[str, Any], snapshot: Path) -> dict[str, Any]:
        """Activate a verified install/repair/replacement under existing fences.

        Both directory renames are recoverable from the durable snapshot. No
        consumer can observe the gap: admission is held and users are reaped.
        """
        saved = json.loads((snapshot / "index.json").read_text())["activation"]["python"]
        target, staging, preserved = (Path(saved[k]) for k in ("target", "staging", "preserved"))
        self._stop_python_consumers()
        _TREE_PROOFS.pop(str(staging), None)
        _verified_tree(staging, self.installer._verify_internal_hashes)
        if _sha256_file(staging / "SHA256SUMS") != saved["candidate_sums"]:
            raise DeploymentError("PYTHON_CANDIDATE_CHANGED")
        if preserved.exists() or preserved.is_symlink():
            raise DeploymentError("PYTHON_PREVIOUS_TARGET_EXISTS")
        if target.exists():
            _replace(target, preserved)
            _fsync_directory(target.parent)
        _replace(staging, target)
        _fsync_directory(target.parent)
        evidence = dict(state["evidence"])
        action = {"repair_deferred": "repaired", "replace_deferred": "replaced",
                  "install_deferred": "installed"}[saved["action"]]
        evidence["tree"] = {"action": action, "preserved_damaged_tree": str(preserved)}
        evidence["integrity"] = "VERIFIED"
        evidence["tree_proof"] = None
        self._write_python_selection(evidence)
        repaired = _python_tree_state(self.paths.product_root, self.installer._verify_internal_hashes)
        if repaired["integrity"] != "VERIFIED":
            raise DeploymentError("PYTHON_ACTIVATION_UNVERIFIED")
        return repaired

    def _installer_paths(self):
        return self.installer.InstallPaths(
            product_root=self.paths.product_root,
            config_root=self.paths.config_root,
            state_root=self.paths.runtime_state_root,
            log_root=self.paths.log_root,
            systemd_root=self.paths.systemd_root,
        )

    def asset_status(self, *, _proofs: dict | None = None) -> dict[str, Any]:
        """Read-only identity plus the sole transaction journal's safety fence."""
        record = self.journal.read()
        current = self._asset_helper().read_active(self.paths.product_root, _proofs=_proofs)
        if record is not None and record.state in {
                "control_plane_installing", "activating", "fpga_loading", "recovery_required",
                "fpga_identity_failed"}:
            current.update(state="RECOVERY_REQUIRED", ready=False,
                           coordinator_state=record.state)
        return current

    def platform_inventory(
        self, *, target: Mapping[str, Any] | None, hardware_revision: str | None,
        unit_states: Callable[[Sequence[str]], Mapping[str, str]] | None = None,
    ) -> dict[str, Any]:
        """DEP-B read-only Platform Inventory over the existing records.

        One projection of the Hardware Profile (root-provisioned declaration
        vs host observation), the installed Release and the components this
        Coordinator manages. Release and Plasma Python trees report the last
        full digest proof a deployment transaction recorded (with its basis and
        time), never a per-read re-hash; small artifacts (control plane,
        engine, Active Set, FPGA Library) are re-proved from bytes; anything
        else stays NOT_VERIFIED. Installed is
        not Running, Running is not Qualified: no FPGA/Site/IC qualification
        is ever derived here.
        """
        product = self.paths.product_root
        units = (unit_states or _systemd_unit_states)(INVENTORY_SERVICES)
        components: list[dict[str, Any]] = []
        checks: list[dict[str, Any]] = []

        def component(cid: str, **fields: Any) -> dict[str, Any]:
            item = {"id": cid, "version": None, "installed": False, "integrity": "NOT_VERIFIED",
                    "running": "UNKNOWN", "active": False, "qualification": "NOT_VERIFIED",
                    "detail": None, **fields}
            components.append(item)
            return item

        def check(name: str, result: str, detail: Any = None) -> None:
            checks.append({"check": name, "result": result, "detail": detail})

        # Runtime release: integrity is the last full SHA256SUMS proof recorded
        # by a deployment transaction (Update re-proves and repairs, B06-04);
        # identity from release.json. Status never walks or re-hashes the tree.
        release = runtime_manifest = None
        try:
            release = (product / "current").resolve(strict=True) if (product / "current").is_symlink() else None
        except OSError:
            release = None
        runtime = component("runtime-release")
        if release is not None:
            runtime.update(installed=True, active=True, version=release.name,
                           **_release_tree_record(product, release))
            try:
                runtime_manifest = self.installer._verify_release_manifest(release)
            except Exception as exc:
                runtime.update(integrity="FAILED", detail=str(exc)[:300])
            runtime["running"] = _running(units, ("plasma-server.service", "plasma-web.service"))
        # Control plane installed into the Bootstrap tree by the same transaction.
        plane = component("bootstrap-control-plane")
        identity_path = self.paths.bootstrap_install_root / CONTROL_PLANE_IDENTITY
        try:
            identity = json.loads(identity_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            identity = None
        if isinstance(identity, dict) and identity.get("schema") == CONTROL_PLANE_IDENTITY_SCHEMA:
            plane.update(installed=True, version=identity.get("release_id"),
                         running=_running(units, ("plasma-bootstrap.service",)))
            manifest_path = (release / "runtime" / "control-plane" / "control-plane-manifest.json"
                             if release is not None else None)
            if runtime["integrity"] == "VERIFIED" and identity.get("release_id") == release.name:
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    mismatches = [m for name, digest in manifest["files"].items()
                                  if (m := _installed_file_mismatch(
                                      self.paths.bootstrap_install_root, name, digest)) is not None]
                except (OSError, ValueError, KeyError, AttributeError) as exc:
                    manifest, mismatches = {"site_worker_protocol": None}, [f"manifest: {exc}"]
                plane["active"] = True
                plane["integrity"] = "FAILED" if mismatches else "VERIFIED"
                plane["detail"] = mismatches[:5] or None
                check("site_worker_protocol",
                      "PASS" if identity.get("site_worker_protocol") == manifest["site_worker_protocol"]
                      else "FAIL", identity.get("site_worker_protocol"))
            else:
                plane["detail"] = "control plane does not belong to the active verified release"
        # Plasma Python: active tree, pending staged repair and the last full
        # proof a transaction recorded (B06-04); never re-hashed here.
        python = component("plasma-python")
        python_state = _python_tree_record(product)
        python.update(verification=python_state["verification"], trees=python_state.get("trees"))
        evidence = python_state.get("evidence")
        if isinstance(evidence, dict):
            interpreter = Path(str(evidence.get("python_path", "")))
            python.update(version=evidence.get("python_version"),
                          installed=interpreter.is_absolute() and interpreter.is_file(),
                          integrity=python_state["integrity"], detail=python_state.get("detail"),
                          running=_running(units, ("plasma-server.service", "plasma-web.service")))
        # Unified OpenOCD engine: the existing selection verifier re-hashes it.
        engine = component("openocd-engine")
        engine_identity: Mapping[str, Any] = {}
        try:
            engine_identity = self._site_engine().selected_identity(
                record=self.paths.config_root / ENGINE_SELECTION_NAME,
                base=product / "programming-engines" / "openocd")
        except Exception as exc:
            engine["detail"] = f"engine verifier unavailable: {type(exc).__name__}"
        if engine_identity.get("selection") == "READY":
            engine.update(version=engine_identity.get("engine_id"), installed=True, active=True,
                          integrity="VERIFIED", running=_running(units, ("plasma-site-worker.service",)),
                          driver_abi={engine_identity.get("adapter_driver"): engine_identity.get("driver_abi")})
        elif engine_identity:
            engine["detail"] = engine_identity.get("code")
        # The Controller compares these with its released Programmers before START.
        native = component("native-programmer")
        try:
            reports = self._site_engine().programmer_reports(
                engine_identity, product, require_root=self.engine_require_root)
        except Exception as exc:  # noqa: BLE001 - no report: the Controller refuses
            native["detail"] = f"engine verifier unavailable: {type(exc).__name__}"
        else:
            engine["programmer"] = reports["openocd-engine"].get("programmer")
            native["programmer"] = seen = reports["native-programmer"].get("programmer")
            if seen is None:
                native["detail"] = reports["native-programmer"]["code"]
            else:
                native.update(version=seen["version"], installed=True, active=True,
                              integrity="VERIFIED",
                              running=_running(units, ("plasma-site-worker.service",)))
        if isinstance(identity, dict) and engine.get("driver_abi"):
            declared = (identity.get("site_adapter") or {}).get("driver_abi") or {}
            (driver, abi), = engine["driver_abi"].items()
            check("site_adapter_driver_abi", "PASS" if abi in declared.get(driver, []) else "FAIL",
                  {"adapter": declared, "engine": engine["driver_abi"]})
        # Bundle v3 Active Asset Set and its FPGA Image (installed is not loaded).
        assets: Mapping[str, Any]
        asset_proofs: dict = {}
        try:
            assets = self.asset_status(_proofs=asset_proofs)
        except Exception as exc:
            assets = {"state": "UNTRUSTED", "detail": type(exc).__name__}
        asset = component("active-asset-set", version=assets.get("asset_set_sha256"),
                          installed=assets.get("state") == "ACTIVE", active=assets.get("state") == "ACTIVE",
                          integrity="VERIFIED" if assets.get("state") == "ACTIVE" else "NOT_VERIFIED",
                          running="NOT_APPLICABLE", detail=assets.get("state"))
        fpga = _fpga_inventory(self._asset_helper(), product, assets, target, _proofs=asset_proofs)
        components.append(fpga["component"])
        checks.extend(fpga["checks"])
        # Default FPGA Image Library: installed, and hashed here only when Active;
        # loaded only from the Root journal; qualified only as the catalog grants.
        loaded = fpga["component"].get("loaded_image") or {}
        try:
            library = self._asset_helper().fpga_library(
                product, verify={assets.get("asset_set_sha256")}, _proofs=asset_proofs)
        except Exception as exc:  # noqa: BLE001 - shown as unavailable, never as empty
            library = []
            check("fpga_library", "UNKNOWN", {"error": type(exc).__name__})
        for entry in library:
            grant = (entry.get("catalog") or {}).get("programming")
            component("fpga-library:" + entry["image_id"], version=entry["bin_sha256"], installed=True,
                      integrity="VERIFIED" if entry["verified"] else "NOT_VERIFIED", running="NOT_APPLICABLE",
                      active=(loaded.get("status") == "IMAGE" and loaded.get("image_id") == entry["image_id"]
                              and loaded.get("firmware_sha256") == entry["bin_sha256"]),
                      qualification=("QUALIFIED" if grant else "NOT_VERIFIED"),
                      detail={"asset_set_sha256": entry["asset_set_sha256"],
                              "approved_default": entry.get("catalog") is not None,
                              "programming": grant, "mmio_resources": entry["mmio_resources"]})
            if isinstance(target, Mapping):
                check("fpga_library_target:" + entry["image_id"],
                      "PASS" if (entry["board_id"], entry["fpga_part"])
                      == (target.get("board"), target.get("fpga_part")) else "FAIL", None)
        if asset["installed"]:
            try:
                staged = json.loads((product / "assets" / "staged" / str(assets["asset_set_sha256"])
                                     / "manifest.json").read_text(encoding="utf-8"))["target"]
            except (OSError, ValueError, KeyError, TypeError):
                staged = None
            # Exact match with the root-provisioned profile; never normalized.
            check("bundle_admission_target",
                  "UNKNOWN" if not isinstance(target, Mapping)
                  else "PASS" if staged == dict(target) else "FAIL",
                  {"bundle": staged, "device": dict(target) if isinstance(target, Mapping) else None})
        # Runtime architecture identity and Bundle admission target keep their
        # own semantics: linux-armv7l (release) is never equated to linux-armv7.
        machine = platform.machine().lower()
        if runtime_manifest is not None:
            check("runtime_release_target",
                  "PASS" if runtime_manifest.get("target") == "linux-armv7l" and machine.startswith("armv7")
                  else "FAIL", {"release": runtime_manifest.get("target"), "observed_machine": machine})
        for unit in INVENTORY_SERVICES:
            component(unit, installed=(self.paths.systemd_root / unit).is_file(),
                      running=units.get(unit, "UNKNOWN"), integrity="NOT_APPLICABLE",
                      active=units.get(unit) == "active")
        return {
            "schema": INVENTORY_SCHEMA,
            "hardware": _hardware_profile(product, target, hardware_revision, machine),
            "components": components,
            "compatibility": checks,
            "not_claimed": ["physical_site_count", "fpga_qualification", "site_hil",
                            "ic_programming", "publisher_authenticity"],
        }

    def _site_engine(self) -> ModuleType:
        path = Path(__file__).with_name("ppu_site_engine.py")
        spec = importlib.util.spec_from_file_location("plasma_ppu_inventory_site_engine", path)
        if spec is None or spec.loader is None:
            raise DeploymentError("SITE_ENGINE_UNAVAILABLE")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    def _admit_previous_transaction(self, *, recover_assets: bool = False,
                                    resume_os: tuple[str, str] | None = None) -> None:
        previous = self.journal.read()
        if previous is None or previous.state in SAFE_RESTART_STATES:
            return
        # A successful OS phase is not a successful Update. Only the same
        # API transaction and extracted Kit may continue to Runtime activation.
        if (resume_os is not None and previous.kind == "ppu-runtime"
                and previous.module == "os-provisioning" and previous.state == "verified"
                and (previous.api_transaction_id, previous.release_artifact) == resume_os):
            return
        if (previous.kind in {"bundle", "asset-set"}
                and previous.state in {"received", "verifying", "verified"}):
            # These phases precede staging, Root entry and pointer mutation.
            self.journal.write(previous, "verify_failed",
                               error_code="interrupted_before_asset_mutation")
            return
        # Only a pointer-only activation can be recovered without hardware
        # evidence. The snapshot is durable BEFORE publication; a PL write
        # (including a successful download with uncertain publication) must
        # remain fenced for guarded recovery.
        if (recover_assets and previous.asset_activation_previous is not None
                and previous.kind in {"bundle", "asset-set"}
                and previous.asset_activation_fpga is False
                and previous.state in {"activating", "recovery_required"}):
            helper = self._asset_helper()
            lease = self._runtime_asset_lease(helper)
            try:
                with lease():
                    helper.restore_previous(
                        self.paths.product_root, previous.asset_activation_previous,
                        previous.artifact_sha256, runtime_quiesced=True,
                    )
                    self.journal.write(previous, "rolled_back",
                                       error_code="asset_activation_recovered",
                                       error_message=None)
            except Exception as exc:
                self.journal.write(previous, "recovery_required",
                                   error_code="asset_rollback_unproven",
                                   error_message=type(exc).__name__)
                raise DeploymentError("ASSET_SET_ROLLBACK_REQUIRES_RECOVERY") from exc
            return
        # "installed" is terminal for a verified B3 Host-only sandbox ONLY.
        # Do not admit this state for runtime/engineering/Bootstrap HTTP:
        # those paths have their own activation and recovery contract.
        if (previous.state == "installed" and previous.kind == "host-only-package"
                and self.paths.bootstrap_state_root != DeploymentPaths().bootstrap_state_root
                and self.paths.bootstrap_state_root.is_absolute()
                and not self.paths.bootstrap_state_root.is_symlink()
                and self.paths.bootstrap_state_root.resolve().is_relative_to(
                    Path(tempfile.gettempdir()).resolve())):
            return
        if (previous.kind == "ppu-runtime" and previous.activation_snapshot
                and previous.state != "recovery_required"):
            try:
                self._recover_runtime_activation(previous)
            except Exception as exc:
                self.journal.write(previous, "recovery_required",
                    error_code="activation_recovery_failed", error_message=str(exc))
                raise DeploymentError("ACTIVATION_RECOVERY_FAILED:" + str(exc)) from exc
            self.journal.write(previous, "rolled_back", error_code="interrupted_activation_restored")
            return
        # A Runtime deployment that did not reach runtime_active never keeps
        # the engine it selected: the journaled previous selection is put back
        # (idempotent; the deployment itself stays fenced for recovery).
        engine_note = ""
        if previous.kind == "ppu-runtime" and previous.module != "os-provisioning":
            try:
                restored = self._restore_engine_selection(previous.transaction_id,
                                                          "interrupted_transaction")
            except DeploymentError as exc:
                engine_note = f"; engine selection restore FAILED: {exc}"
            else:
                if restored is not None:
                    engine_note = "; previous engine selection restored"
        if previous.kind == "ppu-runtime" and self._force_repair_authorized():
            # DPS-01 Force / device-local repair: a NEW full-copy transaction
            # re-proves the release; the unresolved one is archived verbatim,
            # never cleared, edited or replayed. Bundle/Asset journals (a
            # possible PL write) are never superseded here.
            archive = self.paths.bootstrap_state_root / "deployment-superseded"
            archive.mkdir(mode=0o777 if sys.platform == "win32" else 0o700, parents=True, exist_ok=True)
            target = archive / f"coordinator-{previous.transaction_id}.json"
            if not target.exists():
                _write_private_atomic(target, json.dumps(asdict(previous), sort_keys=True).encode(), 0o600)
            return
        if previous.state == "recovery_required":
            raise DeploymentError(
                "previous deployment requires recovery before another transaction may start"
                + engine_note
            )
        interrupted_state = previous.state
        self.journal.write(
            previous,
            "recovery_required",
            error_code="interrupted_transaction",
            error_message=(
                "previous deployment ended without a terminal result while in state "
                f"{interrupted_state}; inspect active release/service state before recovery"
                + engine_note
            ),
        )
        raise DeploymentError(
            f"previous deployment transaction was interrupted in state {interrupted_state}; recovery is required"
        )

    def _runtime_down_under_force(self) -> bool:
        """Force / SSH rescue of a Runtime that is not running (stopped or broken).

        Only under this transaction's own live Force DEPLOYMENT gate (which no
        Runtime admits a Reservation against) and only with no Runtime
        listening is there no lease or quiesce to take. A missing socket is
        never SAFE_OFF by itself: the existing hardware observations must show
        the hardware quiet, otherwise the upgrade is refused as before.
        """
        if not self._force_repair_authorized():
            return False
        if runtime_admission(self.runtime_control_socket)["state"] != "DOWN":
            return False   # BUSY / UNKNOWN / IDLE: the Runtime's own lease decides
        blockers = runtime_down_hardware_blockers()
        if blockers:
            raise _RuntimeQuiesceDenied("RUNTIME_DOWN_HARDWARE_NOT_PROVEN_QUIET: " + ", ".join(blockers))
        return True

    def _force_repair_authorized(self) -> bool:
        """Only the held DEPLOYMENT of an explicit Force (or a device-local
        repair from a non-IDLE state) may supersede an unresolved Runtime."""
        record = OperationGate(self.paths.operation_state).read()
        owner = (record or {}).get("owner") or {}
        return bool(record and record["operation_state"] == "DEPLOYMENT"
                    and owner.get("force") is True and owner_alive(owner))

    def _require_live_api_record(self, api_transaction_id: str) -> None:
        """Under the lock, before any write: an engine that comes late must not
        begin a transaction the Bootstrap has already ended (#2119)."""
        try:
            record = json.loads((self.paths.bootstrap_state_root / "deployment-api.json")
                                .read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise DeploymentError("B3_API_TRANSACTION_UNREADABLE") from exc
        if (not isinstance(record, dict) or record.get("transaction_id") != api_transaction_id
                or record.get("state") not in {"queued", "running"}):
            raise DeploymentError("B3_API_TRANSACTION_NOT_LIVE")

    @contextmanager
    def _deployment_lock(self, *, recover_assets: bool = False,
                         resume_os: tuple[str, str] | None = None,
                         live_api_transaction: str | None = None):
        """The *same* durable lock for PS Runtime and Engineering plans."""
        self.paths.bootstrap_state_root.mkdir(parents=True, exist_ok=True)
        with self.paths.lock.open("a+b") as lock_stream:
            os.chmod(self.paths.lock, 0o600)
            try:
                fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise DeploymentLockBusy("another PPU deployment transaction is active") from exc
            try:
                if live_api_transaction is not None:
                    self._require_live_api_record(live_api_transaction)
                self._admit_previous_transaction(recover_assets=recover_assets, resume_os=resume_os)
                yield
            finally:
                fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)

    def provision_os(self, packages: Path, *, api_transaction_id: str | None = None) -> Mapping[str, Any]:
        # Distro-owned provisioning is not Runtime activation or rollback.
        # For an API Update, bind the first potentially mutating OS command
        # durably to the existing Coordinator journal BEFORE invoking it.
        if api_transaction_id is not None and (
                not isinstance(api_transaction_id, str) or not _API_TRANSACTION_ID.fullmatch(api_transaction_id)):
            raise DeploymentError("Bootstrap API transaction identity is invalid")
        self.installer._require_target_baseline()
        packages = packages.resolve()
        with self._deployment_lock():
            previous = self.installer._previous_current(self._installer_paths().current)
            try:
                return {"action": "reused", **_os_dependency_evidence()}
            except DeploymentError:
                pass
            record = None

            def before_mutation() -> None:
                nonlocal record
                if api_transaction_id is None or record is not None:
                    return
                now = self.clock()
                record = DeploymentRecord(SCHEMA_VERSION, self.transaction_id_factory(),
                    "staging", 0, now, now, str(packages), module="os-provisioning",
                    api_transaction_id=api_transaction_id)
                self.journal.write(record, "staging")

            lease = (self._runtime_asset_lease(self._asset_helper())()
                     if previous is not None and not self._runtime_down_under_force()
                     else nullcontext())
            try:
                with lease:
                    result = _provision_os_dependencies(before_mutation=before_mutation)
            except Exception as exc:
                if record is not None:
                    self.journal.write(record, "recovery_required",
                        error_code="os_provisioning_mutation_unverified", error_message=str(exc))
                raise
            if record is not None:
                self.journal.write(record, "verified")
            return result

    def execute(self, request: DeploymentRequest) -> Mapping[str, Any]:
        if type(request.site_count) is not int or not 1 <= request.site_count <= 8:
            raise DeploymentError("site_count must be an integer between 1 and 8")
        # This is an audit correlation tag only, never a Root/Master grant.
        if request.api_transaction_id is not None and (
            not isinstance(request.api_transaction_id, str)
            or not _API_TRANSACTION_ID.fullmatch(request.api_transaction_id)
        ):
            raise DeploymentError("Bootstrap API transaction identity is invalid")
        resume_os = ((request.api_transaction_id, str(
            (request.release_artifact.parent / "os-dependencies").resolve()))
            if request.api_transaction_id is not None else None)
        with self._deployment_lock(resume_os=resume_os):
            _TREE_PROOFS.clear()
            if request.qualification_fail_health_check:
                previous = self.installer._previous_current(self._installer_paths().current)
                if previous is None:
                    raise DeploymentError(
                        "qualification health-check failure injection requires an existing previous release"
                    )
            try:
                return self._execute_locked(request)
            finally:
                _TREE_PROOFS.clear()



    def execute_bundle_v3_install(
        self, request: BundleV3InstallRequest, *, require_live_api_record: bool = False,
    ) -> Mapping[str, Any]:
        """Single locked B3 Install/Activate or explicit stage_only, no B4.

        This is NOT the Host-only simulator. A factory provisioned local policy
        and a matching B2 admission receipt must be checked by Bootstrap before
        invoking this path. The Installer independently verifies ZIP content.
        """
        if not isinstance(request, BundleV3InstallRequest):
            raise DeploymentError("B3_INSTALL_REQUEST_INVALID")
        if (not _HEX64.fullmatch(request.artifact_sha256)
                or not _API_TRANSACTION_ID.fullmatch(request.api_transaction_id)
                or not isinstance(request.archive, Path)
                or request.archive.is_symlink()
                or not request.archive.is_file()):
            raise DeploymentError("B3_INSTALL_PROVENANCE_INVALID")
        if (not isinstance(request.target_profile, Mapping)
                or set(request.target_profile) != {"platform", "board", "fpga_part"}):
            raise DeploymentError("B3_INSTALL_TARGET_INVALID")
        if type(request.fpga_load) is not bool:
            raise DeploymentError("B3_FPGA_LOAD_FLAG_INVALID")
        if type(request.mode) is not str or request.mode not in {"activate", "stage_only"}:
            raise DeploymentError("B3_MODE_INVALID")
        if request.mode == "stage_only" and request.fpga_load:
            raise DeploymentError("B3_STAGE_ONLY_FPGA_LOAD_DENIED")
        verify_contract = Path(__file__).with_name("ppu_unified_deployment.py")
        spec = importlib.util.spec_from_file_location("plasma_b3_device_contract", verify_contract)
        if spec is None or spec.loader is None:
            raise DeploymentError("B3_VERIFIER_UNAVAILABLE")
        contract = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = contract
        spec.loader.exec_module(contract)
        # Explicitly reuse the sole deployment lock and journal. Do not add
        # another lock, daemon, process supervisor or recovery mechanism.
        live = request.api_transaction_id if require_live_api_record else None
        with self._deployment_lock(recover_assets=request.mode == "activate", live_api_transaction=live):
            install = getattr(self.installer, "install_verified_bundle_v3", None)
            if not callable(install):
                raise DeploymentError("B3_DEVICE_INSTALLER_NOT_QUALIFIED")
            now = self.clock()
            record = DeploymentRecord(
                schema_version=SCHEMA_VERSION,
                transaction_id=self.transaction_id_factory(),
                state="received",
                sequence=0,
                started_at_epoch_s=now,
                updated_at_epoch_s=now,
                release_artifact=str(request.archive),
                api_transaction_id=request.api_transaction_id,
                artifact_sha256=request.artifact_sha256,
                kind="bundle",
                package_kind="bundle",
            )
            self.journal.write(record, "received")
            try:
                self.journal.write(record, "verifying")
                bundle = contract.verify_host_only_artifact(
                    request.archive, expected_sha256=request.artifact_sha256,
                    target_profile=request.target_profile,
                )
                if (not isinstance(bundle, contract.VerifiedBundle)
                        or bundle.schema != contract.BUNDLE_SCHEMA
                        or bundle.kind != "bundle"
                        or bundle.actions != ("install", "verify")
                        or not bundle.packages):
                    raise DeploymentError("B3_BUNDLE_INSTALL_CONTRACT_DENIED")
                # The canonical Bundle verifier already enforces Package IDs,
                # kinds, file constraints, target compatibility, SHA-256, and
                # closed acyclic dependency graph. Never special-case a named
                # fixture or treat its contents as execution authority.
                record.source_commit = bundle.source_commit
                record.module = bundle.name
                record.release_id = (bundle.version + "-" +
                                     bundle.archive_sha256[:16])
                has_fpga_image = any(
                    package.kind == "fpga-image" for package in bundle.packages)
                if request.fpga_load and not has_fpga_image:
                    raise DeploymentError("B3_FPGA_LOAD_REQUIRES_FPGA_IMAGE")
                self.journal.write(record, "verified")
            except Exception as exc:
                if str(exc) == "B3_FPGA_LOAD_REQUIRES_FPGA_IMAGE":
                    self.journal.write(
                        record, "verify_failed",
                        error_code="b3_fpga_load_requires_fpga_image",
                        error_message=type(exc).__name__,
                    )
                    raise
                self.journal.write(
                    record, "verify_failed",
                    error_code="b3_bundle_verification_failed",
                    error_message=type(exc).__name__,
                )
                raise DeploymentError("B3_BUNDLE_VERIFICATION_DENIED") from exc
            # The disk can fill up after the upload was admitted. The Manifest
            # now gives the real size; a stored Set is not written again.
            policy = _load_installer(Path(__file__).with_name("ppu-bootstrap.py"))
            stored = self.paths.product_root / "assets/staged" / bundle.archive_sha256
            refusal = policy.storage_refusal("INSTALL", {
                self.paths.product_root: 0 if stored.is_dir() else sum(item.size for item in bundle.files)})
            if refusal is not None:
                self.journal.write(record, "verify_failed", error_code=refusal["code"],
                                   error_message=json.dumps(refusal, sort_keys=True))
                raise DeploymentError(policy.storage_message(refusal))
            try:
                self.journal.write(record, "staging")
                evidence = install(
                    bundle, archive=request.archive, paths=self._installer_paths(),
                )
                if (not isinstance(evidence, Mapping)
                        or evidence.get("result") != "PASS"
                        or evidence.get("archive_sha256") != request.artifact_sha256
                        or evidence.get("bundle_name") != bundle.name):
                    raise DeploymentError("B3_DEVICE_INSTALL_RECEIPT_INVALID")
            except Exception as exc:
                if (isinstance(exc, getattr(self.installer, "ExistingAssetSetRefused", ()))
                        and self._other_active_set_verified(request.artifact_sha256)):
                    # Known and mutation-free: only this unused Set is unusable.
                    self.journal.write(record, "verify_failed",
                                       error_code="b3_existing_asset_set_refused",
                                       error_message=str(exc))
                    raise DeploymentError("B3_EXISTING_ASSET_SET_REFUSED") from exc
                self.journal.write(
                    record, "recovery_required",
                    error_code="b3_install_outcome_uncertain",
                    error_message=type(exc).__name__,
                )
                raise DeploymentError("B3_INSTALL_REQUIRES_RECOVERY") from exc
            self.journal.write(record, "bundle_installed")
            fpga_load: dict[str, Any] = {"requested": False, "result": "NOT_RUN"}
            active: Mapping[str, Any] | None = None
            if request.fpga_load:
                fpga_load, active = self._b3_fpga_load_locked(
                    record, request.artifact_sha256, Path(evidence["path"]),
                )
            elif request.mode == "activate":
                active = self._b3_activate_without_fpga_locked(
                    record, request.artifact_sha256,
                )
            return {
                "result": "PASS",
                "schema": B3_RECEIPT_SCHEMA,
                "stage": ("bundle_install_and_fpga_load" if request.fpga_load
                          else "bundle_install_and_activate" if request.mode == "activate"
                          else "bundle_staged_only"),
                "mode": request.mode,
                "ready": False,
                "transaction": asdict(record),
                "bundle_name": bundle.name,
                "archive_sha256": request.artifact_sha256,
                "source_commit": bundle.source_commit,
                "package_order": evidence["package_order"],
                "files_verified": evidence["files_verified"],
                "install_path": evidence["path"],
                "per_package_install_executed": True,
                "runtime_activation_executed": False,
                "fpga": "LOADED" if request.fpga_load else "NOT_RUN",
                "fpga_load": fpga_load,
                "active_asset_set": None if active is None else dict(active),
                # The Runtime's view of the PL is stale after a reload; Site
                # execution needs a fresh Site admission (not done in B3).
                "runtime_site_readmission": (
                    "REQUIRED" if request.fpga_load else "NOT_REQUIRED"),
                "dut": "NOT_RUN",
            }

    def _other_active_set_verified(self, asset_set_sha256: str) -> bool:
        try:
            active = self._asset_helper().read_active(self.paths.product_root)
        except Exception:  # noqa: BLE001 - an unproven Active Set stays in Recovery
            return False
        return active["asset_set_sha256"] != asset_set_sha256

    def _b3_activate_without_fpga_locked(
        self, record: DeploymentRecord, asset_set_sha256: str,
    ) -> Mapping[str, Any]:
        """Reuse the same Runtime lease and atomic Active Set publisher under deployment.lock.

        Activation is not FPGA readiness: an ``fpga-image`` in this Set stays
        unloaded until ``switch_job_fpga``, and a Job is refused while the
        loaded Image is not the Active Set's own.
        """
        helper = self._asset_helper()
        lease = self._runtime_asset_lease(helper)
        try:
            hold = lease()
            with hold:
                self.journal.write(record, "activating",
                                   asset_activation_previous=helper.read_active(self.paths.product_root))
                try:
                    active = helper.activate_verified(
                        self.paths.product_root, asset_set_sha256, runtime_quiesced=True,
                    )
                    if (active.get("result") != "PASS"
                            or active.get("asset_set_sha256") != asset_set_sha256
                            or active.get("ready") is not False
                            or active.get("fpga") != "NOT_RUN"):
                        raise DeploymentError("B3_ACTIVE_SET_RECEIPT_INVALID")
                except Exception as exc:
                    self.journal.write(record, "recovery_required",
                                       error_code="b3_active_set_publish_uncertain",
                                       error_message=type(exc).__name__)
                    raise DeploymentError("B3_ACTIVE_SET_PUBLISH_REQUIRES_RECOVERY") from exc
                self.journal.write(record, "asset_set_active")
                self._prune_stored_sets(helper)
        except DeploymentError:
            raise
        except Exception as exc:
            if record.state == "bundle_installed":
                self.journal.write(record, "verify_failed",
                                   error_code="b3_runtime_quiesce_denied",
                                   error_message=type(exc).__name__)
                raise DeploymentError("B3_RUNTIME_QUIESCE_DENIED") from exc
            self.journal.write(record, "recovery_required",
                               error_code="b3_activation_outcome_uncertain",
                               error_message=type(exc).__name__)
            raise DeploymentError("B3_ACTIVATION_REQUIRES_RECOVERY") from exc
        return {"asset_set_sha256": active["asset_set_sha256"],
                "generation": active["generation"],
                "already_active": active["already_active"]}

    def _prune_stored_sets(self, helper: ModuleType) -> None:
        """Inside the lease of a finished activation; its failure changes no result."""
        try:
            for name in helper.prune_staged(self.paths.product_root, runtime_quiesced=True):
                print(f"plasma-stored-set-removed {name}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 - more stored Sets, never a failed activation
            print(f"plasma-stored-set-cleanup {type(exc).__name__}: {exc}", file=sys.stderr)

    def plan_job_fpga(self, requirement: Mapping[str, Any], *,
                      target: Mapping[str, Any] | None,
                      root_state: Path = FPGA_ROOT_STATE,
                      boot_id_path: Path = Path("/proc/sys/kernel/random/boot_id")) -> dict[str, Any]:
        """Read-only ADR-0004 resolution: Library, Root journal, engine ABI, Active Set."""
        helper = self._asset_helper()
        product = self.paths.product_root
        try:
            state = json.loads(root_state.read_text(encoding="utf-8"))
            loaded = {key: state.get(key) for key in ("status", "image_id", "firmware_sha256", "manifest_sha256", "boot_id")}
        except (OSError, ValueError, AttributeError):
            loaded = None
        try:
            boot_id = boot_id_path.read_text(encoding="utf-8").strip()
        except OSError:
            boot_id = None
        try:
            engine = self._site_engine().selected_identity(
                record=self.paths.config_root / ENGINE_SELECTION_NAME,
                base=product / "programming-engines" / "openocd", require_root=self.engine_require_root)
        except Exception:  # noqa: BLE001
            engine = {}
        if engine.get("selection") != "READY":
            try:  # the native Programmer needs no OpenOCD engine
                engine = vars(self._site_engine().native_engine(
                    product, require_root=self.engine_require_root))
            except Exception:  # noqa: BLE001
                engine = {}
        active_image = None
        try:
            assets = self.asset_status()
            if assets["state"] not in {"ACTIVE", "EMPTY"}:
                raise DeploymentError("FPGA_ASSET_RECOVERY_REQUIRED")
            if assets["state"] == "ACTIVE":
                active_image = helper.active_job_image(product, assets)
            if active_image is not None and active_image["catalog"] is None:
                from ppu_site_adapter_abi5 import Abi5OpenocdAdapter
                if not set(requirement["site_ids"]) <= Abi5OpenocdAdapter.supported_sites:
                    return {"decision": "refuse", "code": "FPGA_IMAGE_INCOMPATIBLE",
                            "asset_set_sha256": None, "image_id": None}
        except Exception:  # noqa: BLE001
            return {"decision": "refuse", "code": "FPGA_ACTIVE_SET_UNTRUSTED",
                    "asset_set_sha256": None, "image_id": None}
        try:
            # Only a catalogued Image can be chosen here, so only those are hashed.
            library = helper.fpga_library(product, verify={
                e["asset_set_sha256"] for e in helper.FPGA_LIBRARY}) if active_image is None else []
        except Exception as exc:  # noqa: BLE001 - an unreadable Library resolves nothing
            return {"decision": "refuse", "code": "FPGA_LIBRARY_UNREADABLE:" + type(exc).__name__,
                    "asset_set_sha256": None, "image_id": None}
        decision = helper.resolve_job_fpga(
            library=library, loaded=loaded, boot_id=boot_id, requirement=requirement,
            target=target, engine_abi=engine.get("driver_abi"),
            adapter_driver=engine.get("adapter_driver"), active_image=active_image)
        return {**decision, "schema": "plasma.ppu.job-fpga-resolution.v1",
                "loaded_image_id": (loaded or {}).get("image_id"),
                "library": [{"asset_set_sha256": e["asset_set_sha256"], "image_id": e["image_id"],
                             "qualified_for": (e.get("catalog") or {}).get("programming")}
                            for e in library]}

    def switch_job_fpga(self, asset_set_sha256: str, requirement: Mapping[str, Any], *,
                        api_transaction_id: str, target: Mapping[str, Any] | None,
                        **plan_inputs: Any) -> dict[str, Any]:
        """Authorized Job-driven switch: re-plan under deployment.lock, then the
        same quiesce lease -> Root bundle-load path as B3, without Active publish."""
        if (not _HEX64.fullmatch(asset_set_sha256)
                or not _API_TRANSACTION_ID.fullmatch(api_transaction_id)):
            raise DeploymentError("FPGA_SWITCH_REQUEST_INVALID")
        with self._deployment_lock(recover_assets=False):
            plan = self.plan_job_fpga(requirement, target=target, **plan_inputs)
            if plan["decision"] == "reuse" and plan["asset_set_sha256"] == asset_set_sha256:
                # Already compatible (e.g. a concurrent switch finished): no reload.
                return {"result": "PASS", "decision": "reuse", "fpga_load": {"requested": False},
                        "image_id": plan["image_id"], "runtime_site_readmission": "NOT_REQUIRED"}
            now = self.clock()
            record = DeploymentRecord(
                schema_version=SCHEMA_VERSION, transaction_id=self.transaction_id_factory(),
                state="received", sequence=0, started_at_epoch_s=now, updated_at_epoch_s=now,
                release_artifact=str(self.paths.product_root / "assets/staged" / asset_set_sha256),
                api_transaction_id=api_transaction_id, artifact_sha256=asset_set_sha256,
                kind="fpga-resolve", package_kind="fpga-image")
            self.journal.write(record, "received")
            if plan["decision"] != "switch" or plan["asset_set_sha256"] != asset_set_sha256:
                # Journal-proven safe refusal: the PL was never touched.
                self.journal.write(record, "fpga_load_denied", error_code="fpga_resolution_changed",
                                   error_message=plan["code"])
                raise DeploymentError("FPGA_RESOLUTION_CHANGED:" + plan["code"])
            fpga_load, _active = self._b3_fpga_load_locked(
                record, asset_set_sha256,
                self.paths.product_root / "assets/staged" / asset_set_sha256,
                publish_active=False)
            return {"result": "PASS", "decision": "switch", "fpga_load": fpga_load,
                    "image_id": plan["image_id"], "transaction": asdict(record),
                    # Every Site session re-proves PL identity under Root admission.
                    "runtime_site_readmission": "REQUIRED", "dut": "NOT_RUN"}

    def _runtime_asset_lease(self, helper: ModuleType) -> Callable[[], Any]:
        """The connection-held Runtime Job-admission lease for an Active Set switch.

        Same lease and the same trusted-socket checks either way; only the
        socket location can come from the service configuration.
        """
        if self.quiescence_lease is not None:
            return self.quiescence_lease
        if self.mock_windows_instance is not None:
            return partial(helper.held_runtime_asset_lease, mock_windows_instance=self.mock_windows_instance)
        if self.runtime_control_socket is None:
            return helper.held_runtime_asset_lease
        return partial(helper.held_runtime_asset_lease, self.runtime_control_socket)

    def _asset_helper(self) -> ModuleType:
        helper_path = Path(__file__).with_name("ppu_asset_set.py")
        spec = importlib.util.spec_from_file_location("plasma_ppu_active_asset_set", helper_path)
        if spec is None or spec.loader is None:
            raise DeploymentError("ASSET_SET_MANAGER_UNAVAILABLE")
        helper = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = helper
        spec.loader.exec_module(helper)
        return helper

    def _b3_fpga_load_locked(
        self, record: DeploymentRecord, asset_set_sha256: str, install_path: Path,
        *, publish_active: bool = True,
    ) -> tuple[dict[str, Any], Mapping[str, Any] | None]:
        """B3 v2: Quiesce -> Root bundle-load -> publish active.json.

        Runs under the caller's deployment.lock. Journal outcomes:
        fpga_loaded | fpga_load_denied (PL untouched) | recovery_required |
        fpga_identity_failed (Image kept loaded, no automatic Golden Restore).
        active.json changes only after Root Identity PASS.
        """
        def deny(code: str, exc: BaseException | None = None) -> DeploymentError:
            self.journal.write(record, "fpga_load_denied", error_code=code,
                               error_message=type(exc).__name__ if exc else code)
            return DeploymentError("B3_FPGA_LOAD_DENIED:" + code)

        helper = self._asset_helper()
        loader = self.root_bundle_loader
        if loader is None:
            # The protected Root locates the Set under its fixed product root.
            if install_path != ROOT_STAGED_ASSET_SETS / asset_set_sha256:
                raise deny("b3_fpga_load_install_path_not_canonical")
            loader = run_root_bundle_load
        try:
            handoff = helper.resolve_staged_fpga_handoff(
                self.paths.product_root, asset_set_sha256)
        except Exception as exc:
            raise deny("b3_fpga_handoff_denied", exc) from exc
        lease = self._runtime_asset_lease(helper)
        hold = ExitStack()
        try:
            # Connection-held for the whole load + active.json publish.
            hold.enter_context(lease())
        except Exception as exc:
            raise deny("b3_runtime_quiesce_denied", exc) from exc
        with hold:
            self.journal.write(record, "fpga_loading", asset_activation_fpga=True,
                               asset_activation_previous=helper.read_active(self.paths.product_root))
            try:
                outcome = dict(loader(asset_set_sha256))
            except Exception as exc:
                outcome = {"result": "recovery_required",
                           "code": "ROOT_ENTRY_OUTCOME_UNKNOWN:" + type(exc).__name__}
            result = outcome.get("result")
            code = outcome.get("code")
            code = code if isinstance(code, str) and code else str(result)
            if result not in _BUNDLE_LOAD_OUTCOMES:
                result, code = "recovery_required", "ROOT_ENTRY_OUTCOME_INVALID"
            if result == "fpga_loaded" and (
                    outcome.get("asset_set_sha256") != asset_set_sha256
                    or outcome.get("fpga_image_id") != handoff["fpga_image"]["image_id"]
                    or outcome.get("fpga_bin_sha256") != handoff["fpga_image"]["bin_sha256"]
                    or (not publish_active and outcome.get("fpga_manifest_sha256")
                        != handoff["fpga_image"]["manifest_sha256"])
                    or outcome.get("identity") != "IDENTITY_PASS"):
                # PL was written but the Root receipt does not match the Set.
                result, code = "recovery_required", "ROOT_RECEIPT_MISMATCH"
            if result == "fpga_load_denied":
                raise deny(code[:200])
            if result == "fpga_identity_failed":
                self.journal.write(record, "fpga_identity_failed",
                                   error_code="b3_fpga_identity_failed",
                                   error_message=code[:200])
                raise DeploymentError("B3_FPGA_IDENTITY_FAILED:" + code[:200])
            if result == "recovery_required":
                self.journal.write(record, "recovery_required",
                                   error_code="b3_fpga_download_outcome_uncertain",
                                   error_message=code[:200])
                raise DeploymentError("B3_FPGA_LOAD_REQUIRES_RECOVERY:" + code[:200])
            if not publish_active:
                # Job-driven switch (ADR-0004): the Library Set is loaded, the
                # Programming Set stays the Active Set.
                self.journal.write(record, "fpga_loaded")
                return ({"requested": True, "result": "fpga_loaded",
                         "fpga_image_id": outcome["fpga_image_id"],
                         "fpga_bin_sha256": outcome["fpga_bin_sha256"],
                         "fpga_manifest_sha256": outcome.get("fpga_manifest_sha256"),
                         "identity": outcome["identity"], "boot_id": outcome.get("boot_id"),
                         "auto_restore": False}, None)
            self.journal.write(record, "activating")
            try:
                active = helper.activate_verified(
                    self.paths.product_root, asset_set_sha256, runtime_quiesced=True,
                )
                if (active.get("result") != "PASS"
                        or active.get("asset_set_sha256") != asset_set_sha256):
                    raise DeploymentError("ASSET_SET_ACTIVATION_RECEIPT_INVALID")
            except Exception as exc:
                self.journal.write(record, "recovery_required",
                                   error_code="b3_active_set_publish_uncertain",
                                   error_message=type(exc).__name__)
                raise DeploymentError("B3_ACTIVE_SET_PUBLISH_REQUIRES_RECOVERY") from exc
            self.journal.write(record, "fpga_loaded")
            self._prune_stored_sets(helper)
        return ({
            "requested": True, "result": "fpga_loaded",
            "fpga_image_id": outcome["fpga_image_id"],
            "fpga_bin_sha256": outcome["fpga_bin_sha256"],
            "fpga_manifest_sha256": outcome.get("fpga_manifest_sha256"),
            "manifest_promoted": outcome.get("manifest_promoted"),
            "download_count": outcome.get("download_count"),
            "identity": outcome["identity"],
            "boot_id": outcome.get("boot_id"),
            "auto_restore": False,
        }, {
            "asset_set_sha256": active["asset_set_sha256"],
            "generation": active["generation"],
            "already_active": active["already_active"],
        })

    def activate_staged_asset_set(
        self, asset_set_sha256: str, *,
        quiescence_lease: Callable[[], Any] | None = None,
    ) -> Mapping[str, Any]:
        """P1 Host-only integration seam; never a Console-supplied idle bool.

        By default, the existing PPU Runtime's root-only Unix control
        socket grants a connection-held Job-admission quiesce lease. An
        absent Runtime, a busy/cancelling Site, or an untrusted socket fails
        closed. The existing Hardware Manager remains a separate P2 guard
        before any FPGA configuration or real IC programming.
        """
        if (type(asset_set_sha256) is not str
                or not _HEX64.fullmatch(asset_set_sha256)):
            raise DeploymentError("ASSET_SET_SHA_INVALID")
        # An omitted lease is NOT an idle authorization. It must use the
        # existing Runtime's private connection-held Job admission gate.
        # Host-only tests can inject an equivalent trusted lease explicitly.
        helper_path = Path(__file__).with_name("ppu_asset_set.py")
        spec = importlib.util.spec_from_file_location("plasma_ppu_active_asset_set", helper_path)
        if spec is None or spec.loader is None:
            raise DeploymentError("ASSET_SET_MANAGER_UNAVAILABLE")
        helper = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = helper
        spec.loader.exec_module(helper)
        if quiescence_lease is None:
            quiescence_lease = self._runtime_asset_lease(helper)
        with self._deployment_lock(recover_assets=True):
            now = self.clock()
            record = DeploymentRecord(
                schema_version=SCHEMA_VERSION,
                transaction_id=self.transaction_id_factory(),
                state="received", sequence=0,
                started_at_epoch_s=now, updated_at_epoch_s=now,
                release_artifact=str(self.paths.product_root / "assets" / "staged" / asset_set_sha256),
                artifact_sha256=asset_set_sha256,
                kind="asset-set",
            )
            self.journal.write(record, "received")
            try:
                self.journal.write(record, "verifying")
                helper.verify_staged(self.paths.product_root, asset_set_sha256)
                self.journal.write(record, "verified")
            except Exception as exc:
                self.journal.write(
                    record, "verify_failed", error_code="asset_set_verification_failed",
                    error_message=type(exc).__name__,
                )
                raise DeploymentError("ASSET_SET_NOT_VERIFIED") from exc
            try:
                with quiescence_lease():
                    self.journal.write(record, "activating",
                                       asset_activation_previous=helper.read_active(self.paths.product_root))
                    result = helper.activate_verified(
                        self.paths.product_root, asset_set_sha256,
                        runtime_quiesced=True,
                    )
                    if (result.get("result") != "PASS"
                            or result.get("asset_set_sha256") != asset_set_sha256
                            or result.get("ready") is not False
                            or result.get("fpga") != "NOT_RUN"):
                        raise DeploymentError("ASSET_SET_ACTIVATION_RECEIPT_INVALID")
            except Exception as exc:
                if record.state == "verified":
                    # Runtime refused the exclusive quiescence lease BEFORE
                    # any Active Set write: safe to retry after Jobs finish.
                    self.journal.write(
                        record, "verify_failed",
                        error_code="asset_set_quiescence_denied",
                        error_message=type(exc).__name__,
                    )
                    raise DeploymentError("ASSET_SET_QUIESCE_DENIED") from exc
                self.journal.write(
                    record, "recovery_required",
                    error_code="asset_set_activation_outcome_uncertain",
                    error_message=type(exc).__name__,
                )
                raise DeploymentError("ASSET_SET_ACTIVATION_REQUIRES_RECOVERY") from exc
            self.journal.write(record, "asset_set_active")
            return {
                "result": "PASS", "stage": "asset_set_active",
                "transaction": asdict(record), **dict(result),
                "runtime_activation_executed": False,
                "fpga": "NOT_RUN", "dut": "NOT_RUN",
            }

    def execute_authorized_bundle_host_only(
        self,
        request: HostOnlyPackageRequest,
        *,
        owner_authorization: Mapping[str, object],
        trusted_inventory: Mapping[str, Mapping[str, object]],
        inject_failure: str | None = None,
    ) -> Mapping[str, Any]:
        """PR3 policy/resolution -> the SAME Host-only Engine Lock/Journal.

        Test-fixture trust is never accepted from HTTP, never a real publisher
        signature or Master authorization. The only eventual writer is the
        existing execute_package_host_only() transaction.
        """
        if not isinstance(request, HostOnlyPackageRequest):
            raise DeploymentError("HOST_ONLY_PACKAGE_REQUEST_INVALID")
        # An independently qualified device installer is NOT connected here.
        contract_path = Path(__file__).with_name("ppu_unified_deployment.py")
        spec = importlib.util.spec_from_file_location("ppu_pr3_host_only_contract", contract_path)
        if spec is None or spec.loader is None:
            raise DeploymentError("HOST_ONLY_CONTRACT_UNAVAILABLE")
        contract = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = contract
        spec.loader.exec_module(contract)
        try:
            bundle = contract.verify_host_only_artifact(
                request.archive, expected_sha256=request.artifact_sha256,
                target_profile=request.target_profile,
            )
            if (not isinstance(bundle, contract.VerifiedBundle)
                    or bundle.schema != contract.BUNDLE_SCHEMA):
                raise contract.UnifiedDeploymentError("BUNDLE_V3_REQUIRED")
            authority = contract.evaluate_host_only_owner_authorization(
                bundle, owner_authorization=owner_authorization,
            )
            resolution = contract.resolve_host_only_bundle(
                bundle, trusted_inventory=trusted_inventory,
            )
        except contract.UnifiedDeploymentError as exc:
            raise DeploymentError(f"host-only Bundle authorization denied: {exc}") from exc
        receipt = dict(self.execute_package_host_only(
            request, inject_failure=inject_failure, install_only=True,
        ))
        receipt["authorization"] = authority
        receipt["resolution"] = resolution
        # The existing sandbox engine stages the verified archive and atomically
        # switches ONE bundle receipt. It does NOT install individual packages
        # or activate runtime services. Do not label the resolver's planned
        # package actions as completed B3/B4 operations.
        receipt["b3_install"] = {
            "status": "HOST_ONLY_VERIFIED",
            "archive_staged_host_only": True,
            "package_order_plan": resolution["package_order"],
            "package_stage_plan": resolution["stage"],
            "package_reuse_plan": resolution["reuse"],
            "per_package_install_executed": False,
            "per_package_host_only_staging_verified": True,
            "real_device_install_qualified": False,
        }
        receipt["b4_activate"] = {
            "status": "NOT_QUALIFIED",
            "bundle_receipt_switched_host_only": False,
            "runtime_activation_executed": False,
            "rollback_simulation_supported": True,
        }
        receipt["install_qualified"] = False
        return receipt

    def execute_package_host_only(
        self, request: HostOnlyPackageRequest, *, inject_failure: str | None = None,
        install_only: bool = False,
    ) -> Mapping[str, Any]:
        """One Lock/Journal/Engine; exercise package lifecycle in a sandbox ONLY.

        No installed Root path, service, hardware handler or HTTP request calls
        this method. The sandbox is under a non-production Bootstrap state root;
        payload files are never executed, imported or installed into product_root.
        """
        if not isinstance(request, HostOnlyPackageRequest):
            raise DeploymentError("HOST_ONLY_PACKAGE_REQUEST_INVALID")
        if self.paths.bootstrap_state_root == DeploymentPaths().bootstrap_state_root:
            raise DeploymentError("HOST_ONLY_PRODUCTION_STATE_ROOT_DENIED")
        if (not self.paths.bootstrap_state_root.is_absolute()
                or self.paths.bootstrap_state_root.is_symlink()):
            raise DeploymentError("HOST_ONLY_SANDBOX_ROOT_INVALID")
        temporary_root = Path(tempfile.gettempdir()).resolve()
        if not self.paths.bootstrap_state_root.resolve().is_relative_to(temporary_root):
            raise DeploymentError("HOST_ONLY_SANDBOX_MUST_BE_TEMPORARY")
        if inject_failure not in (None, "after_stage", "after_activate", "rollback_unknown"):
            raise DeploymentError("HOST_ONLY_FAILURE_SELECTOR_INVALID")
        if install_only and inject_failure in ("after_activate", "rollback_unknown"):
            raise DeploymentError("INSTALL_ONLY_ACTIVATION_FAILURE_SELECTOR_DENIED")
        if type(install_only) is not bool:
            raise DeploymentError("HOST_ONLY_FAILURE_SELECTOR_INVALID")

        # A data-only contract module, not an installer, adapter or new daemon.
        contract_path = Path(__file__).with_name("ppu_unified_deployment.py")
        spec = importlib.util.spec_from_file_location("ppu_host_only_package_contract", contract_path)
        if spec is None or spec.loader is None:
            raise DeploymentError("HOST_ONLY_CONTRACT_UNAVAILABLE")
        contract = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = contract
        spec.loader.exec_module(contract)

        with self._deployment_lock():
            now = self.clock()
            record = DeploymentRecord(
                schema_version=SCHEMA_VERSION,
                transaction_id=self.transaction_id_factory(),
                state="received", sequence=0, started_at_epoch_s=now,
                updated_at_epoch_s=now, release_artifact=str(request.archive),
                kind="host-only-package",
            )
            self.journal.write(record, "received")
            try:
                self.journal.write(record, "verifying")
                package = contract.verify_host_only_artifact(
                    request.archive, expected_sha256=request.artifact_sha256,
                    target_profile=request.target_profile,
                )
            except Exception as exc:
                self.journal.write(record, "verify_failed",
                                   error_code="package_verification_failed", error_message=str(exc))
                raise DeploymentError(f"host-only package verification failed: {exc}") from exc
            record.source_commit = package.source_commit
            record.module = package.name
            record.package_kind = package.kind
            record.artifact_sha256 = package.archive_sha256
            self.journal.write(record, "verified")
            # Resolve the canonical v3 DAG BEFORE mutating the sandbox.
            # The single existing transaction still activates the entire
            # bundle atomically; package binaries are never executed.
            resolution = contract.resolve_host_only_bundle(package, trusted_inventory={})
            package_by_id = {p.id: p for p in package.packages}
            ordered_members = []
            for package_id in resolution["package_order"]:
                component = package_by_id[package_id]
                prefix = f"payload/packages/{package_id}/"
                members = [entry for entry in component.files]
                for member in members:
                    if not member.path.startswith(prefix):
                        raise DeploymentError("HOST_ONLY_PACKAGE_FILE_SCOPE_INVALID")
                ordered_members.extend(members)
            if {m.path for m in ordered_members} != {m.path for m in package.files}:
                raise DeploymentError("HOST_ONLY_PACKAGE_FILE_COVERAGE_MISMATCH")

            # Only a non-production simulation store is mutated; the real
            # /opt/plasma, FPGA Manager and factory recovery are untouched.
            store = self.paths.bootstrap_state_root / "host-only-packages"
            release_id = (f"{package.version}-"
                          f"{package.archive_sha256[:16]}")
            release_root = store / "releases" / package.name / release_id
            active_path = store / "active" / f"{package.name}.json"
            record.release_id = release_id
            previous: bytes | None = None
            activated = False

            # Never follow an existing symlink in the simulated install tree.
            for boundary in (store, store / "releases", release_root.parent,
                             release_root, store / "active", active_path):
                if boundary.is_symlink():
                    self.journal.write(record, "verify_failed",
                                       error_code="host_only_store_symlink_denied")
                    raise DeploymentError("HOST_ONLY_SANDBOX_SYMLINK_DENIED")

            def verify_staged_files() -> None:
                allowed = {member.path for member in package.files}
                observed = set()
                for item in release_root.rglob("*"):
                    if item.is_symlink():
                        raise DeploymentError("HOST_ONLY_STAGED_SYMLINK_DENIED")
                    if item.is_dir():
                        continue
                    if not item.is_file():
                        raise DeploymentError("HOST_ONLY_STAGED_SPECIAL_FILE_DENIED")
                    relative = item.relative_to(release_root).as_posix()
                    if relative not in allowed:
                        raise DeploymentError("HOST_ONLY_STAGED_UNDECLARED_FILE")
                    observed.add(relative)
                if observed != allowed:
                    raise DeploymentError("HOST_ONLY_STAGED_FILE_MISSING")
                for member in package.files:
                    path = release_root / member.path
                    if not path.is_file() or path.is_symlink() or path.stat().st_size != member.size:
                        raise DeploymentError("HOST_ONLY_STAGED_FILE_MISSING")
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                    if digest != member.sha256:
                        raise DeploymentError("HOST_ONLY_STAGED_SHA256_MISMATCH")

            def save_active(contents: bytes | None) -> None:
                active_path.parent.mkdir(parents=True, exist_ok=True)
                if active_path.is_symlink():
                    raise DeploymentError("HOST_ONLY_ACTIVE_SYMLINK_DENIED")
                if contents is None:
                    active_path.unlink(missing_ok=True)
                else:
                    temporary = active_path.with_name(active_path.name + ".new")
                    if temporary.is_symlink():
                        raise DeploymentError("HOST_ONLY_ACTIVE_TEMP_SYMLINK_DENIED")
                    with temporary.open("wb") as stream:
                        stream.write(contents)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.chmod(temporary, 0o600)
                    _replace(temporary, active_path)

            try:
                if active_path.is_symlink():
                    raise DeploymentError("HOST_ONLY_ACTIVE_SYMLINK_DENIED")
                if active_path.exists():
                    previous = active_path.read_bytes()
                    prior = json.loads(previous)
                    if (not isinstance(prior, dict) or prior.get("name") != package.name
                            or set(prior) != {"name", "kind", "release_id",
                                              "archive_sha256", "source_commit"}
                            or prior.get("kind") != contract.BUNDLE_KIND
                            or type(prior.get("release_id")) is not str
                            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", prior["release_id"])
                            or type(prior.get("archive_sha256")) is not str
                            or not _HEX64.fullmatch(prior["archive_sha256"])
                            or not prior["release_id"].endswith(prior["archive_sha256"][:16])):
                        raise DeploymentError("HOST_ONLY_PRIOR_RECEIPT_INVALID")
                    prior_root = store / "releases" / package.name / prior["release_id"]
                    if not prior_root.is_dir() or prior_root.is_symlink():
                        raise DeploymentError("HOST_ONLY_PRIOR_RELEASE_NOT_VERIFIED")
                    record.previous_release = prior["release_id"]
                self.journal.write(record, "staging")
                if not release_root.exists():
                    release_root.parent.mkdir(parents=True, exist_ok=True)
                    stage = Path(tempfile.mkdtemp(prefix=".host-only-", dir=release_root.parent))
                    try:
                        with zipfile.ZipFile(request.archive) as archive:
                            # Stage packages in dependency order, rather than
                            # iterating over ZIP/manifest declaration order.
                            for entry in ordered_members:
                                target = stage / entry.path
                                target.parent.mkdir(parents=True, exist_ok=True)
                                with archive.open(entry.path) as src, target.open("wb") as dest:
                                    shutil.copyfileobj(src, dest)
                                target.chmod(0o555 if entry.executable else 0o444)
                        _replace(stage, release_root)
                    finally:
                        if stage.exists():
                            shutil.rmtree(stage)
                verify_staged_files()
                self.journal.write(record, "staged")
                if inject_failure == "after_stage":
                    raise DeploymentError("HOST_ONLY_INJECTED_STAGE_FAILURE")
                if install_only:
                    self.journal.write(record, "installed")
                    return {
                        "result": "PASS", "transaction": asdict(record),
                        "operation": "install_only", "host_only": True,
                        "release_id": release_id,
                        "package_order": resolution["package_order"],
                        "active_pointer_unchanged": True,
                        "runtime_activation_executed": False,
                        "install_qualified": False,
                        "not_claimed": ["real Z2 install", "FPGA load", "DUT operation"],
                    }
                self.journal.write(record, "activating")
                receipt = json.dumps({
                    "name": package.name, "kind": package.kind, "release_id": release_id,
                    "archive_sha256": package.archive_sha256,
                    "source_commit": package.source_commit,
                }, sort_keys=True).encode()
                save_active(receipt)
                activated = True
                if inject_failure in ("after_activate", "rollback_unknown"):
                    raise DeploymentError("HOST_ONLY_INJECTED_ACTIVATION_FAILURE")
                self.journal.write(record, "health_check")
                verify_staged_files()
                if active_path.read_bytes() != receipt:
                    raise DeploymentError("HOST_ONLY_ACTIVATION_RECEIPT_MISMATCH")
            except Exception as exc:
                try:
                    if inject_failure == "rollback_unknown":
                        raise DeploymentError("HOST_ONLY_INJECTED_ROLLBACK_UNCERTAIN")
                    if activated:
                        save_active(previous)
                        if previous is None:
                            if active_path.exists():
                                raise DeploymentError("HOST_ONLY_ROLLBACK_NOT_VERIFIED")
                        elif active_path.read_bytes() != previous:
                            raise DeploymentError("HOST_ONLY_ROLLBACK_NOT_VERIFIED")
                    self.journal.write(record, "rolled_back",
                                       error_code="host_only_install_rolled_back", error_message=str(exc))
                except Exception as rollback_exc:
                    self.journal.write(record, "recovery_required",
                                       error_code="host_only_rollback_unknown",
                                       error_message=str(rollback_exc))
                raise DeploymentError(f"host-only package transaction failed: {exc}") from exc

            self.journal.write(record, "package_active")
            return {
                "result": "PASS", "transaction": asdict(record),
                **{("bundle" if getattr(package, "schema", None) == contract.BUNDLE_SCHEMA
                    else "package"): {"name": package.name, "kind": package.kind,
                            "version": package.version, "sha256": package.archive_sha256,
                            "purpose": getattr(package, "purpose", None),
                            **({("packages" if package.schema ==
                                 "plasma.ppu.bundle.v3" else "components"): [
                                dict(id=p.id, kind=p.kind, version=p.version,
                                     requires=list(p.requires))
                                for p in package.packages
                            ]} if hasattr(package, "packages") else {"components": []})}},
                "host_only": True, "install_qualified": False,
                "not_claimed": ["real engineering deployment", "FPGA load", "SWPC/Z2 rollout"],
            }

    # --- PR-B Full-Copy control plane -------------------------------------------------

    def _verify_control_plane(self, verified: Any,
                              engine_id: str | None = None) -> tuple[Any, dict[str, Any] | None]:
        """Release control plane + Adapter ABI against the engine the Worker
        will run after this deployment (the Kit-pinned one, else the current)."""
        verify = getattr(self.installer, "verify_control_plane", None)
        if verify is None:
            raise DeploymentError("RELEASE_CONTROL_PLANE_UNSUPPORTED_INSTALLER")
        plane = verify(verified)
        engine_plan = self._plan_engine_selection(plane, engine_id)
        record = self.paths.config_root / ENGINE_SELECTION_NAME
        if engine_plan is not None:
            selection = engine_plan["record"]
            driver, abi = selection["adapter_driver"], selection["driver_abi"]
            supported = plane.manifest["site_adapter"]["driver_abi"]
            if type(driver) is not str or type(abi) is not int or abi not in supported.get(driver, ()):
                raise DeploymentError(
                    f"SITE_ADAPTER_ABI_INCOMPATIBLE: Kit engine {driver!r} ABI {abi!r}; "
                    f"release supports {supported}")
        elif record.exists() or record.is_symlink():
            # The new Worker pins this selection at startup; an unsupported
            # driver ABI would leave every Site ENGINE_NOT_READY after restart.
            try:
                if record.is_symlink():
                    raise ValueError("symlink")
                selection = json.loads(record.read_text(encoding="utf-8"))
                driver, abi = selection["adapter_driver"], selection["driver_abi"]
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise DeploymentError("ENGINE_SELECTION_UNREADABLE") from exc
            supported = plane.manifest["site_adapter"]["driver_abi"]
            if type(driver) is not str or type(abi) is not int or abi not in supported.get(driver, ()):
                raise DeploymentError(
                    f"SITE_ADAPTER_ABI_INCOMPATIBLE: selected {driver!r} ABI {abi!r}; "
                    f"release supports {supported}")
        return plane, engine_plan

    # --- Unified OpenOCD engine selection (ADR-0011 / U2) -------------------------------

    @property
    def _engine_record(self) -> Path:
        return self.paths.config_root / ENGINE_SELECTION_NAME

    def _release_site_engine(self, plane: Any) -> ModuleType:
        """The release's own (same-commit) selection authority, from verified bytes."""
        source = plane.root / "ppu_site_engine.py"
        name = "plasma_ppu_release_site_engine"
        module = ModuleType(name)
        module.__file__ = str(source)
        sys.modules[name] = module
        try:
            exec(compile(source.read_bytes(), str(source), "exec"), module.__dict__)
        finally:
            sys.modules.pop(name, None)
        return module

    def _plan_engine_selection(self, plane: Any, engine_id: str | None) -> dict[str, Any] | None:
        """Verified selection of the Kit-pinned engine; never mutates.

        Only the one ``engine_id`` the Kit pins (and ``openocd-runtime.py``
        installed) is considered: no directory guess and no fallback.
        """
        if engine_id is None:
            return None
        engine = self._release_site_engine(plane)
        record = self._engine_record
        try:
            new = engine.selection_for_engine(
                engine_id, record=record,
                base=self.paths.product_root / "programming-engines" / "openocd",
                require_root=self.engine_require_root)
        except engine.EngineNotReady as exc:
            raise DeploymentError(f"ENGINE_SELECTION_REFUSED:{exc.code}") from exc
        if record.is_symlink():
            raise DeploymentError("ENGINE_SELECTION_UNREADABLE")
        previous = record.read_bytes() if record.exists() else None
        try:
            current = json.loads(previous) if previous is not None else None
        except ValueError:
            current = None
        payload = (json.dumps(new, indent=2, sort_keys=True) + "\n").encode()
        return {"engine_id": engine_id, "record": new, "bytes": payload,
                "previous": previous, "changed": current != new, "module": engine}

    def _write_engine_journal(self, entry: Mapping[str, Any]) -> None:
        path = self.paths.engine_selection_journal
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_private_atomic(path, (json.dumps(entry, indent=2, sort_keys=True) + "\n").encode(),
                              0o600)
        _fsync_directory(path.parent)

    def _read_engine_journal(self) -> dict[str, Any] | None:
        path = self.paths.engine_selection_journal
        if not path.exists():
            return None
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise DeploymentError(f"ENGINE_SELECTION_JOURNAL_UNREADABLE: {exc}") from exc
        if not isinstance(entry, dict) or entry.get("schema") != ENGINE_SELECTION_JOURNAL_SCHEMA:
            raise DeploymentError("ENGINE_SELECTION_JOURNAL_INVALID")
        return entry

    def _apply_engine_selection(self, transaction_id: str, plan: Mapping[str, Any]) -> dict[str, Any]:
        """Journal the previous record (full bytes + SHA-256), then switch."""
        previous = plan["previous"]
        entry: dict[str, Any] = {
            "schema": ENGINE_SELECTION_JOURNAL_SCHEMA,
            "transaction_id": transaction_id,
            "state": "applying",
            "record_path": str(self._engine_record),
            "engine_id": plan["engine_id"],
            "previous": {
                "existed": previous is not None,
                "content_b64": base64.b64encode(previous).decode() if previous is not None else None,
                "sha256": hashlib.sha256(previous).hexdigest() if previous is not None else None,
            },
            "selected": {"content_b64": base64.b64encode(plan["bytes"]).decode(),
                         "sha256": hashlib.sha256(plan["bytes"]).hexdigest()},
        }
        self._write_engine_journal(entry)
        record = self._engine_record
        record.parent.mkdir(parents=True, exist_ok=True)
        _write_private_atomic(record, plan["bytes"], 0o644)
        _fsync_directory(record.parent)
        engine = plan["module"]
        try:  # the Worker's own startup check, on exactly what was written
            selected = engine.load_engine(
                record, base=self.paths.product_root / "programming-engines" / "openocd",
                require_root=self.engine_require_root)
        except engine.EngineNotReady as exc:
            raise _EngineSelectionFailed(f"ENGINE_SELECTION_NOT_LOADABLE:{exc.code}") from exc
        if selected.record_sha256 != entry["selected"]["sha256"]:
            raise _EngineSelectionFailed("ENGINE_SELECTION_WRITE_UNVERIFIED")
        entry["state"] = "applied"
        self._write_engine_journal(entry)
        return entry

    def _restore_engine_selection(self, transaction_id: str, reason: str) -> dict[str, Any] | None:
        """Put back exactly the journaled previous record (idempotent)."""
        entry = self._read_engine_journal()
        if (entry is None or entry.get("transaction_id") != transaction_id
                or entry.get("state") not in {"applying", "applied"}):
            return None
        previous = entry.get("previous") or {}
        record = Path(str(entry.get("record_path")))
        if record != self._engine_record:
            raise DeploymentError("ENGINE_SELECTION_JOURNAL_RECORD_MISMATCH")
        if previous.get("existed") is True:
            payload = base64.b64decode(str(previous.get("content_b64")), validate=True)
            if hashlib.sha256(payload).hexdigest() != previous.get("sha256"):
                raise DeploymentError("ENGINE_SELECTION_PREVIOUS_DIGEST_MISMATCH")
            _write_private_atomic(record, payload, 0o644)
            if _file_sha256(record) != previous.get("sha256"):
                raise DeploymentError("ENGINE_SELECTION_RESTORE_UNVERIFIED")
        elif record.exists() or record.is_symlink():
            record.unlink()
        _fsync_directory(record.parent)
        entry["state"] = "restored"
        entry["restored_reason"] = reason
        self._write_engine_journal(entry)
        return entry

    def _finish_engine_selection(self, transaction_id: str) -> None:
        entry = self._read_engine_journal()
        if entry is not None and entry.get("transaction_id") == transaction_id \
                and entry.get("state") == "applied":
            entry["state"] = "committed"
            self._write_engine_journal(entry)

    def _engine_result(self, plan: Mapping[str, Any] | None, applied: bool) -> dict[str, Any]:
        if plan is None:
            return {"managed": False}
        previous = plan["previous"]
        return {
            "managed": True,
            "engine_id": plan["engine_id"],
            "changed": bool(plan["changed"]),
            "switched": applied,
            "record": str(self._engine_record),
            "previous_record_sha256": hashlib.sha256(previous).hexdigest() if previous is not None else None,
            "current_record_sha256": hashlib.sha256(plan["bytes"]).hexdigest()
            if plan["changed"] else (hashlib.sha256(previous).hexdigest() if previous is not None else None),
            "binary_sha256": plan["record"]["openocd_sha256"],
            "admission_sha256": plan["record"]["admission_sha256"],
            "adapter_driver": plan["record"]["adapter_driver"],
            "driver_abi": plan["record"]["driver_abi"],
            "adapter_khz": plan["record"]["adapter_khz"],
        }

    @staticmethod
    def _control_plane_mode(relative: str) -> int:
        # The installed modes used by the release's Bootstrap full copy.
        if "/" in relative:
            return 0o644 if relative.endswith((".py", ".c", ".h")) else 0o755
        if relative.endswith("-policy.json"):
            return 0o600
        return 0o644 if relative.endswith(".json") else 0o755

    def _control_plane_file_matches(self, base: Path, relative: str, digest: str, mode: int) -> bool:
        if sys.platform == "win32":
            return False
        path = base / relative
        try:
            uid, gid = os.geteuid(), os.getegid()
            for parent in path.parents:
                info = parent.lstat()
                if not stat.S_ISDIR(info.st_mode):
                    return False
                if parent == self.paths.product_root.parent:
                    break
                if info.st_uid != uid or info.st_mode & 0o022:
                    return False
            info = path.lstat()
            return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (uid, gid, mode)
                    and _file_sha256(path) == digest)
        except OSError:
            return False

    @staticmethod
    def _root_code_files(root: Path) -> set[str]:
        return {path.relative_to(root).as_posix() for path in root.rglob("*")
                if path.is_symlink() or not path.is_dir()}

    def _snapshot_control_plane(self, transaction_id: str, plane: Any, root_manifest: bytes, *,
                                python_state=None, units=None) -> tuple[Path, list[str], list[str]]:
        """Plan and durably capture activation under the Root and reload fences."""
        install_root = self.paths.bootstrap_install_root
        snapshots = self.paths.control_plane_snapshots
        try:
            if install_root.is_symlink() or snapshots.is_symlink():
                raise DeploymentError("CONTROL_PLANE_ROOT_SYMLINK")
            snapshots.mkdir(parents=True, exist_ok=True)
            os.chmod(snapshots, 0o700)
            # Retain snapshots referenced by failed/unknown or archived transactions.
            # Historical retention is not part of normal Update activation.
            target = snapshots / transaction_id
            target.mkdir(mode=0o700)
            def capture(base: Path, store: Path, names, retained=None) -> list[dict[str, Any]]:
                entries: list[dict[str, Any]] = []
                for relative in sorted(names):
                    path = base / relative
                    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
                        raise DeploymentError(f"CONTROL_PLANE_DESTINATION_SYMLINK:{relative}")
                    if not path.exists():
                        entries.append({"path": relative, "existed": False})
                        continue
                    if not path.is_file():
                        raise DeploymentError(f"CONTROL_PLANE_DESTINATION_NOT_FILE:{relative}")
                    info = path.stat()
                    entry = {"path": relative, "existed": True, "mode": stat.S_IMODE(info.st_mode),
                             "uid": info.st_uid, "gid": info.st_gid}
                    if retained is not None and relative in retained:
                        entry.update(retained=True, sha256=retained[relative])
                    else:
                        stored = store / relative
                        stored.parent.mkdir(parents=True, exist_ok=True)
                        _write_private_atomic(stored, path.read_bytes(), 0o600)
                        entry["sha256"] = _file_sha256(stored)
                    entries.append(entry)
                return entries

            changed = sorted(name for name, digest in plane.files.items()
                             if not self._control_plane_file_matches(
                                 install_root, name, digest, self._control_plane_mode(name)))
            entries = capture(install_root, target / "files", {*plane.files, CONTROL_PLANE_IDENTITY},
                              retained=plane.files if not changed else None)
            root_code = self.paths.root_code_root
            if root_code.is_symlink() or root_code.parent.is_symlink():
                raise DeploymentError("ROOT_CODE_ROOT_SYMLINK")
            expected = {**json.loads(root_manifest)["files"],
                        ROOT_CODE_MANIFEST: hashlib.sha256(root_manifest).hexdigest()}
            present = self._root_code_files(root_code)
            root_changes = (present - set(expected)) | {
                name for name, digest in expected.items()
                if not self._control_plane_file_matches(root_code, name, digest,
                                                       0o600 if name == ROOT_CODE_MANIFEST else 0o644)
            }
            # A replacement can drop previously installed files. Retain their
            # prior bytes too, excluding bytecode its own manifest did not pin.
            try:
                pinned = set(json.loads((root_code / ROOT_CODE_MANIFEST).read_bytes())["files"])
            except (OSError, ValueError, KeyError, TypeError):
                pinned = set()
            code_entries = capture(root_code, target / "root-code",
                                   set(expected) | {name for name in present
                                                    if "__pycache__" not in Path(name).parts
                                                    or name in pinned},
                                   retained=expected if not root_changes else None)
            index = {"schema": CONTROL_PLANE_SNAPSHOT_SCHEMA, "transaction_id": transaction_id,
                     "install_root": str(install_root), "entries": entries,
                     "root_code_root": str(root_code), "root_code": code_entries}
            if units is not None:
                # Existing activation targets only: no arbitrary snapshot paths.
                stage_c = self._stage_c_paths()
                index["activation"] = {
                    "product": capture(self.paths.product_root, target / "product",
                                        [str(PYTHON_EVIDENCE), "install/last-install.json"]),
                    "systemd": capture(self.paths.systemd_root, target / "systemd",
                        {*units, "plasma-server.service", "plasma-web.service",
                         "plasma-runtime-activation.service", *stage_c["systemd"]}),
                    "config": capture(self.paths.config_root, target / "config",
                                      ["ppu.yaml", "ppu-package-actions.json"]),
                    "tmpfiles": capture(self.paths.systemd_root.parent.parent / "tmpfiles.d",
                                        target / "tmpfiles", ["plasma-package.conf"]),
                    "unit_links": {},
                    "config_directory": ({"mode": stat.S_IMODE(self.paths.config_root.stat().st_mode),
                        "uid": self.paths.config_root.stat().st_uid,
                        "gid": self.paths.config_root.stat().st_gid} if self.paths.config_root.is_dir() else None),
                    "install_directory": ({"mode": stat.S_IMODE((self.paths.product_root / "install").stat().st_mode),
                        "uid": (self.paths.product_root / "install").stat().st_uid,
                        "gid": (self.paths.product_root / "install").stat().st_gid}
                        if (self.paths.product_root / "install").is_dir() else None),
                    "current": os.readlink(self.paths.product_root / "current")
                               if (self.paths.product_root / "current").is_symlink() else None,
                }
                for name in (*units, "plasma-server.service", "plasma-web.service",
                             "plasma-runtime-activation.service", "plasma-site-worker.service",
                             "plasma-package-control.service"):
                    link = self.paths.systemd_root / "multi-user.target.wants" / name
                    if link.parent.is_symlink() or link.exists() and not link.is_symlink():
                        raise DeploymentError("UNIT_ENABLEMENT_TARGET_INVALID")
                    index["activation"]["unit_links"][name] = os.readlink(link) if link.is_symlink() else None
                if python_state and python_state.get("repair") == "pending":
                    py = Path(python_state["target"])
                    index["activation"]["python"] = {
                        "target": str(py), "staging": str(python_state["staging"]),
                        "preserved": str(py.with_name(py.name + ".previous-" + transaction_id)),
                        "existed": py.exists(),
                        "action": python_state["tree"]["action"],
                        "candidate_sums": python_state["evidence"]["tree_sha256sums"],
                    }
            _write_private_atomic(target / "index.json",
                                  (json.dumps(index, indent=2, sort_keys=True) + "\n").encode(), 0o600)
            for folder, dirs, _files in os.walk(target, topdown=False):
                _fsync_directory(Path(folder))
            _fsync_directory(snapshots)
        except Exception as exc:
            raise _ControlPlaneNotMutated(f"CONTROL_PLANE_SNAPSHOT_FAILED: {exc}") from exc
        return target, changed, sorted(root_changes)

    @contextmanager
    def _root_code_fence(self, *, blocking: bool):
        """No Root operation or Site admission runs while the Root closure,
        its manifest and the Root entry are replaced or restored."""
        handles: list[int] = []
        try:
            for path in (self.paths.root_lock_dir / "supervisor.lock", self.paths.reload_fence):
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                handles.append(fd)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
                except BlockingIOError as exc:
                    # Before any file changed: a refusal, not a rollback.
                    raise _ControlPlaneNotMutated(f"ROOT_CODE_FENCE_BUSY:{path.name}") from exc
            yield
        finally:
            for fd in reversed(handles):
                os.close(fd)

    def _install_control_plane(self, plane: Any, verified: Any, transaction_id: str, *,
                               bootstrap_changed: bool, root_changed: bool,
                               root_manifest: bytes) -> dict[str, Any]:
        install_root = self.paths.bootstrap_install_root
        if bootstrap_changed:
            source = plane.root / "ppu-bootstrap-installer.py"
            # Compiled from the verified bytes without writing __pycache__ into
            # the verified release tree.
            name = "plasma_ppu_bootstrap_installer_full_copy"
            bootstrap_installer = ModuleType(name)
            bootstrap_installer.__file__ = str(source)
            sys.modules[name] = bootstrap_installer
            try:
                exec(compile(source.read_bytes(), str(source), "exec"), bootstrap_installer.__dict__)
                bootstrap_installer._copy_scripts(plane.root, install_root)
            finally:
                sys.modules.pop(name, None)
            mismatches = [
                observed for relative, digest in plane.files.items()
                if (observed := _installed_file_mismatch(install_root, relative, digest)) is not None
            ]
            if mismatches:
                # Every mismatch with its observed state, so the journal alone tells a
                # missing / symlinked / short-written file apart (issue #1603).
                details = "; ".join(mismatches[:_INSTALL_MISMATCH_DETAIL_LIMIT])
                more = len(mismatches) - _INSTALL_MISMATCH_DETAIL_LIMIT
                if more > 0:
                    details += f"; +{more} more"
                first = mismatches[0].split(" ", 1)[0]
                raise DeploymentError(
                    f"CONTROL_PLANE_INSTALL_UNVERIFIED:{first} "
                    f"(install_root={install_root} mismatched={len(mismatches)}/{len(plane.files)}: {details})")
        if root_changed:
            self._install_root_code(plane, verified, root_manifest)
        identity = {
            "schema": CONTROL_PLANE_IDENTITY_SCHEMA,
            "release_id": verified.release_id,
            "release_git_sha": verified.git_sha,
            "release_archive_sha256": verified.archive_sha256,
            "control_plane_manifest_sha256": plane.manifest_sha256,
            "site_worker_protocol": plane.site_worker_protocol,
            "site_adapter": plane.manifest["site_adapter"],
            "transaction_id": transaction_id,
        }
        _write_private_atomic(install_root / CONTROL_PLANE_IDENTITY,
                              (json.dumps(identity, indent=2, sort_keys=True) + "\n").encode(), 0o644)
        return identity

    @staticmethod
    def _release_root_manifest(plane: Any, verified: Any) -> bytes:
        verifier = _root_code_verifier(plane)
        files = sorted(verifier.CODE_FILES)
        source = verified.root / "runtime" / ROOT_CODE_RELEASE_DIR
        if source.is_symlink() or not source.is_dir():
            raise DeploymentError("ROOT_CODE_RELEASE_MISSING")
        shipped = DeploymentCoordinator._root_code_files(source)
        if shipped != set(files):
            raise DeploymentError(
                f"ROOT_CODE_RELEASE_INVALID: extra={sorted(shipped - set(files))} "
                f"missing={sorted(set(files) - shipped)}")
        for relative in files:
            path = source / relative
            if path.is_symlink() or not path.is_file():
                raise DeploymentError(f"ROOT_CODE_RELEASE_INVALID: {relative}")
        return verifier.manifest_bytes(source)

    def _install_root_code(self, plane: Any, verified: Any, root_manifest: bytes) -> None:
        """Replace the protected closure under both fences, manifest last."""
        verifier = _root_code_verifier(plane)
        expected = json.loads(root_manifest)["files"]
        source = verified.root / "runtime" / ROOT_CODE_RELEASE_DIR
        target = self.paths.root_code_root
        for directory in (target.parent, target):
            if directory.is_symlink():
                raise DeploymentError("ROOT_CODE_ROOT_SYMLINK")
            directory.mkdir(mode=0o755, parents=True, exist_ok=True)
            directory.chmod(0o755)
        manifest = target / ROOT_CODE_MANIFEST
        if manifest.is_symlink():
            raise DeploymentError("ROOT_CODE_ROOT_SYMLINK")
        if manifest.exists():
            manifest.unlink()
            _fsync_directory(target)
        for relative, digest in sorted(expected.items()):
            payload = (source / relative).read_bytes()
            if hashlib.sha256(payload).hexdigest() != digest:
                raise DeploymentError(f"ROOT_CODE_RELEASE_INVALID: {relative}")
            current = target
            for part in Path(relative).parts[:-1]:
                current = current / part
                if current.is_symlink():
                    raise DeploymentError("ROOT_CODE_ROOT_SYMLINK")
                current.mkdir(mode=0o755, exist_ok=True)
                current.chmod(0o755)
            _write_private_atomic(target / relative, payload, 0o644)
        # Anything not in this closure goes: a file an earlier closure had
        # (snapshotted) and bytecode it does not pin (the Root runs with -B).
        for path in sorted(target.rglob("*"), reverse=True):
            relative = path.relative_to(target).as_posix()
            if path.is_dir() and not path.is_symlink():
                if not any(path.iterdir()):
                    path.rmdir()
            elif relative not in expected and relative != ROOT_CODE_MANIFEST:
                path.unlink()
        # Root-private: the Site admission refuses a group/other-readable manifest.
        if verifier.manifest_bytes(target) != root_manifest:
            raise DeploymentError("ROOT_CODE_MANIFEST_NOT_RELEASE")
        _write_private_atomic(manifest, root_manifest, 0o600)
        _fsync_directory(target)

    def _restore_control_plane(self, snapshot: Path) -> None:
        """Put back exactly the snapshot (files absent before are removed)."""
        # Waits for a running Root operation; a restore is never skipped.
        with self._root_code_fence(blocking=True):
            self._restore_control_plane_fenced(snapshot)

    def _restore_control_plane_fenced(self, snapshot: Path) -> None:
        try:
            index_path = snapshot / "index.json"
            if snapshot.is_symlink() or index_path.is_symlink():
                raise ValueError("snapshot index symlink")
            index = json.loads(index_path.read_text(encoding="utf-8"))
            if (not isinstance(index, dict) or index.get("schema") != CONTROL_PLANE_SNAPSHOT_SCHEMA
                    or index.get("transaction_id") != snapshot.name
                    or index.get("install_root") != str(self.paths.bootstrap_install_root)
                    or not isinstance(index.get("entries"), list)
                    or index.get("root_code_root") != str(self.paths.root_code_root)
                    or not isinstance(index.get("root_code"), list)
                    or not any(isinstance(e, dict) and e.get("path") == CONTROL_PLANE_IDENTITY
                               for e in index["entries"])
                    or not any(isinstance(e, dict) and e.get("path") == ROOT_CODE_MANIFEST
                               for e in index["root_code"])):
                raise ValueError("snapshot index invalid")
        except (OSError, ValueError) as exc:
            raise DeploymentError(f"CONTROL_PLANE_RESTORE_FAILED: {exc}") from exc
        errors: list[str] = []

        def put_back(base: Path, store: Path, entries: list) -> None:
            for entry in entries:
                relative = entry.get("path") if isinstance(entry, dict) else None
                if not isinstance(relative, str) or relative.startswith("/") or ".." in Path(relative).parts:
                    errors.append(f"invalid entry {entry!r}")
                    continue
                path = base / relative
                try:
                    if any(p.is_symlink() for p in path.parents):
                        raise DeploymentError("snapshot restore destination parent symlink")
                    if entry.get("retained") is True:
                        if not self._control_plane_file_matches(base, relative, entry["sha256"], entry["mode"]):
                            raise DeploymentError("retained file changed")
                    elif entry.get("existed") is True:
                        payload = (store / relative).read_bytes()
                        if hashlib.sha256(payload).hexdigest() != entry.get("sha256"):
                            raise DeploymentError("snapshot copy digest mismatch")
                        if not path.parent.is_dir():
                            path.parent.mkdir(parents=True, exist_ok=True)
                            path.parent.chmod(0o755)  # the Root refuses a group-writable one
                        _write_private_atomic(path, payload, int(entry["mode"]) & 0o7777)
                        if sys.platform != "win32":
                            info = path.lstat()
                            if (info.st_uid, info.st_gid) != (entry["uid"], entry["gid"]):
                                os.chown(path, entry["uid"], entry["gid"])
                                path.chmod(int(entry["mode"]) & 0o7777)
                                info = path.lstat()
                            if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (
                                    entry["uid"], entry["gid"], entry["mode"]):
                                raise DeploymentError("snapshot restore metadata mismatch")
                        if _file_sha256(path) != entry["sha256"]:
                            raise DeploymentError("snapshot restore digest mismatch")
                    elif path.is_symlink() or path.exists():
                        path.unlink()
                except Exception as exc:  # collect every failure; never stop half way
                    errors.append(f"{relative}: {exc}")

        activation = index.get("activation")
        if activation is not None:
            self._stop_python_consumers()
            self._restore_python(activation.get("python"))
            for name, base in (("product", self.paths.product_root),
                               ("systemd", self.paths.systemd_root),
                               ("config", self.paths.config_root),
                               ("tmpfiles", self.paths.systemd_root.parent.parent / "tmpfiles.d")):
                put_back(base, snapshot / name, activation[name])
            directory = activation["config_directory"]
            if directory is not None:
                if sys.platform != "win32":
                    os.chown(self.paths.config_root, directory["uid"], directory["gid"])
                self.paths.config_root.chmod(directory["mode"])
            elif self.paths.config_root.is_dir():
                self.paths.config_root.rmdir()  # refuse unexpected remaining data
            install_directory = activation["install_directory"]
            install_root = self.paths.product_root / "install"
            if install_directory is not None and install_root.is_dir():
                if sys.platform != "win32":
                    os.chown(install_root, install_directory["uid"], install_directory["gid"])
                install_root.chmod(install_directory["mode"])
            elif install_root.is_dir():
                install_root.rmdir()  # refuse unexpected remaining data
            current = self.paths.product_root / "current"
            if activation["current"] is None:
                current.unlink(missing_ok=True)
            else:
                self.installer._atomic_symlink(current, Path(activation["current"]))
            for name, destination in activation["unit_links"].items():
                if name not in {"plasma-bootstrap.service", "plasma-enroll-boot.service",
                        "plasma-server.service", "plasma-web.service", "plasma-runtime-activation.service",
                        "plasma-site-worker.service", "plasma-package-control.service"}:
                    raise DeploymentError("UNIT_ENABLEMENT_SNAPSHOT_INVALID")
                link = self.paths.systemd_root / "multi-user.target.wants" / name
                if link.parent.is_symlink() or link.exists() and not link.is_symlink():
                    raise DeploymentError("UNIT_ENABLEMENT_TARGET_INVALID")
                if destination is None:
                    link.unlink(missing_ok=True)
                else:
                    link.parent.mkdir(parents=True, exist_ok=True)
                    temporary = link.with_name(name + ".new")
                    if temporary.is_symlink():
                        if os.readlink(temporary) != destination:
                            raise DeploymentError("UNIT_ENABLEMENT_RECOVERY_UNKNOWN")
                    elif temporary.exists():
                        raise DeploymentError("UNIT_ENABLEMENT_RECOVERY_UNKNOWN")
                    else:
                        temporary.symlink_to(destination)
                    _replace(temporary, link)
                if link.parent.exists():
                    _fsync_directory(link.parent)
            self.installer._systemctl("daemon-reload")
            if any(e["existed"] for e in activation["product"] if e["path"] == str(PYTHON_EVIDENCE)):
                previous_python = _python_tree_state(self.paths.product_root,
                    lambda root: self.installer._verify_internal_hashes(root))
                if previous_python["integrity"] != "VERIFIED":
                    errors.append("previous Python binding did not verify")
        put_back(self.paths.bootstrap_install_root, snapshot / "files", index["entries"])
        code_root = self.paths.root_code_root
        root_entries = index["root_code"]
        if any(e.get("retained") is True for e in root_entries):
            if (not all(e.get("retained") is True for e in root_entries)
                    or self._root_code_files(code_root) != {e["path"] for e in root_entries}):
                errors.append("retained Root inventory changed")
            else:
                put_back(code_root, snapshot / "root-code", root_entries)
        else:
            # Root code: the manifest goes first and comes back last, so a restore
            # that stops half way leaves a tree that never verifies.
            manifest = code_root / ROOT_CODE_MANIFEST
            if any(parent.is_symlink() for parent in manifest.parents):
                raise DeploymentError("CONTROL_PLANE_RESTORE_FAILED: Root manifest parent symlink")
            try:
                manifest.unlink(missing_ok=True)
            except OSError as exc:
                raise DeploymentError(f"CONTROL_PLANE_RESTORE_FAILED: {manifest.name}: {exc}") from exc
            code = [e for e in root_entries
                    if not (isinstance(e, dict) and e.get("path") == ROOT_CODE_MANIFEST)]
            pinned = [e for e in root_entries if e not in code]
            before = len(errors)
            put_back(code_root, snapshot / "root-code", code)
            if len(errors) == before:
                # Only a fully restored closure gets its manifest back; otherwise
                # the tree stays unpinned and refused until a new transaction.
                put_back(code_root, snapshot / "root-code", pinned)
        if errors:
            raise DeploymentError("CONTROL_PLANE_RESTORE_FAILED: " + "; ".join(errors[:8]))

    def _restart_control_plane_services(self) -> None:
        systemctl = self.installer._systemctl
        for unit in CONTROL_PLANE_SERVICES:
            if (self.paths.systemd_root / unit).is_file():
                systemctl("restart", unit)

    def _rollback_control_plane(self, snapshot: Path, *, restart_runtime: bool = False) -> None:
        """Runtime-activation rollback hook: old files back, Worker on them."""
        self._restore_control_plane(snapshot)
        self._restart_control_plane_services()
        if restart_runtime:
            for unit in ("plasma-server.service", "plasma-web.service"):
                if (self.paths.systemd_root / unit).is_file():
                    self.installer._systemctl("restart", unit)

    def _remove_legacy_root_tree(self, plane: Any) -> None:
        """After a committed release: delete the retired standalone Root
        upgrade state, the old Root entry and the Root-closure copies the
        Bootstrap tree used to carry. Never the active Root tree, never the
        Root FPGA journal (/var/lib/plasma-privileged); never fails a commit."""
        root_code = self.paths.root_code_root
        install_root = self.paths.bootstrap_install_root
        retired = [root_code.parent / name for name in LEGACY_ROOT_SIBLINGS]
        retired.append(self.paths.legacy_root_entry)
        for relative in RETIRED_BOOTSTRAP_PATHS:
            # Never a path the current control plane installs.
            if not any(name == relative or name.startswith(relative + "/") for name in plane.files):
                retired.append(install_root / relative)
        for path in retired:
            try:
                if path.is_symlink() or path.is_file():
                    path.unlink()
                elif path.is_dir():
                    shutil.rmtree(path)
            except OSError as exc:
                print(f"plasma-legacy-root-cleanup {path}: {type(exc).__name__}", file=sys.stderr)
        try:
            (install_root / "software/python").rmdir()
        except OSError:
            pass

    def _execute_locked(self, request: DeploymentRequest) -> Mapping[str, Any]:
        now = self.clock()
        record = DeploymentRecord(
            schema_version=SCHEMA_VERSION,
            transaction_id=self.transaction_id_factory(),
            state="received",
            sequence=0,
            started_at_epoch_s=now,
            updated_at_epoch_s=now,
            release_artifact=str(request.release_artifact),
            api_transaction_id=request.api_transaction_id,
        )
        self.journal.write(record, "received")

        with tempfile.TemporaryDirectory(prefix="plasma-bootstrap-deploy-") as temporary:
            self.journal.write(record, "verifying")
            try:
                stage_started = time.monotonic()
                verified = self.installer.verify_release(
                    request.release_artifact,
                    sidecar=request.sidecar,
                    extract_to=Path(temporary) / "verified",
                )
                self.journal.phase_durations_ms["kit_verification"] = round((time.monotonic() - stage_started) * 1000, 3)
                stage_started = time.monotonic()
                candidate = None
                if request.python_artifact is not None:
                    tool = _load_installer(Path(__file__).with_name("z2-python-runtime.py"))
                    candidate = tool.install_artifact(
                        request.python_artifact, sidecar=request.python_sidecar,
                        product_root=self.paths.product_root)
                pending = _python_tree_state(
                    self.paths.product_root, lambda root: self.installer._verify_internal_hashes(root), candidate)
                python_path = Path(candidate["python_path"]) if candidate else Path(request.plasma_python)
                probed = python_path
                if pending.get("repair") == "pending":
                    # The in-use tree is the damaged one: probe the proven staged
                    # copy that replaces it after the quiesce, bound to the target path.
                    probed = pending["staging"] / probed.relative_to(pending["target"])
                python_runtime = self.installer.validate_plasma_python(
                    probed,
                    product_root=self.paths.product_root,
                )
                if probed != python_path:
                    python_runtime = type(python_runtime)(
                        **{**vars(python_runtime), "path": python_path})
                self.journal.phase_durations_ms["python_verification"] = round((time.monotonic() - stage_started) * 1000, 3)
                stage_started = time.monotonic()
                plane, engine_plan = self._verify_control_plane(
                    verified, request.openocd_engine_id)
                root_manifest = self._release_root_manifest(plane, verified)
                self.journal.phase_durations_ms["engine_control_plane_verification"] = round((time.monotonic() - stage_started) * 1000, 3)
            except Exception as exc:
                self.journal.write(
                    record,
                    "verify_failed",
                    error_code="verification_failed",
                    error_message=str(exc),
                )
                raise DeploymentError(f"release verification failed: {exc}") from exc

            self.journal.write(
                record,
                "verified",
                release_id=verified.release_id,
                artifact_sha256=verified.archive_sha256,
                source_commit=verified.git_sha,
            )
            installer_paths = self._installer_paths()
            snapshot: Path | None = None
            release_proofs: dict = {}
            quiesce = None
            engine_applied = False
            engine_rollback: dict[str, Any] = {}

            def restore_engine(reason: str) -> None:
                if engine_applied and "entry" not in engine_rollback:
                    engine_rollback["entry"] = self._restore_engine_selection(
                        record.transaction_id, reason)

            def rollback_hooks(restore: Path) -> None:
                # The previous selection is back BEFORE the control plane
                # rollback restarts the Worker on the previous files.
                restore_engine("activation_rolled_back")
                self._rollback_control_plane(restore, restart_runtime=True)

            try:
                self.installer._require_target_baseline()
                previous = self.installer._previous_current(installer_paths.current)
                os_dependencies = None
                if request.require_os_dependencies:
                    try:
                        os_dependencies = _os_dependency_evidence()
                    except (DeploymentError, OSError, subprocess.SubprocessError) as exc:
                        raise _ReleaseStagingRefused(str(exc)) from exc
                self.journal.write(
                    record,
                    "staging",
                    previous_release=str(previous) if previous is not None else None,
                )
                target = installer_paths.releases_root / verified.release_id
                installer_paths.releases_root.mkdir(parents=True, exist_ok=True)
                try:
                    # A damaged copy of the release the Runtime runs now is
                    # repaired only after the quiesce (install_release).
                    self.installer._copy_release(
                        verified, target,
                        in_use=previous is not None and previous.resolve() == target.resolve(),
                        proofs=release_proofs)
                except Exception as exc:
                    raise _ReleaseStagingRefused(str(exc)) from exc
                python_tree = _python_tree_state(self.paths.product_root, lambda root: self.installer._verify_internal_hashes(root), candidate)
                if python_tree["integrity"] == "FAILED" and python_tree.get("repair") != "pending":
                    raise _PythonRuntimeRefused(
                        f"Plasma Python tree integrity failed: {python_tree.get('detail')}")
                self.journal.write(record, "staged")

                def health_check(host: str):
                    readiness_started = time.monotonic()
                    self.journal.write(record, "health_check")
                    if request.qualification_fail_health_check:
                        raise RuntimeError(QUALIFICATION_HEALTH_FAILURE)
                    try:
                        return self.installer._health_ready(host)
                    finally:
                        self.journal.phase_durations_ms["service_readiness"] = round((time.monotonic() - readiness_started) * 1000, 3)

                if previous is not None and not self._runtime_down_under_force():
                    # The upgrade restarts the running Runtime: take its bounded
                    # quiesce (refused while any Site executes) right before
                    # activation so no Job/Package is admitted and then killed.
                    try:
                        quiesce = (self.runtime_restart_quiesce or quiesce_runtime_for_restart)()
                    except Exception as exc:
                        raise _RuntimeQuiesceDenied(str(exc)) from exc
                    # A release replaces the Site Worker, and another version may
                    # not know this seal: only the Worker that set it, or a
                    # reboot, ends it. No Job can add one now. Force as before.
                    if not self._force_repair_authorized() and (sealed := [
                            code for code in runtime_down_hardware_blockers()
                            if code.startswith("SITE_SEALED")]):
                        if quiesce.get("token"):
                            quiesce_runtime_for_restart(self.runtime_control_socket,
                                                        release_token=quiesce["token"])
                        raise _RuntimeQuiesceDenied(sealed[0])
                units = self._plan_bootstrap_units(plane, request.gateway_host)
                with self._root_code_fence(blocking=False):
                    snapshot, changed, root_changes = self._snapshot_control_plane(
                        record.transaction_id, plane, root_manifest, python_state=python_tree, units=units)
                    self.journal.write(record, "control_plane_installing", activation_snapshot=True)
                    if python_tree.get("repair") == "pending":
                        python_tree = self._complete_python_repair(python_tree, snapshot)
                    elif candidate is not None:
                        self._write_python_selection(candidate)
                    try:
                        identity = self._install_control_plane(
                            plane, verified, record.transaction_id, bootstrap_changed=bool(changed),
                            root_changed=bool(root_changes), root_manifest=root_manifest)
                    except Exception as exc:
                        raise _ControlPlaneInstallFailed(str(exc)) from exc
                changed.extend(f"root-code/{name}" for name in root_changes)
                try:
                    changed.extend(self._install_bootstrap_units(units))
                except Exception as exc:
                    raise _ControlPlaneInstallFailed(str(exc)) from exc
                restore = snapshot
                if engine_plan is not None and engine_plan["changed"]:
                    # Same transaction, before the Runtime/Worker restart: the
                    # Kit-pinned engine becomes the Worker's selection.
                    engine_applied = True
                    try:
                        self._apply_engine_selection(record.transaction_id, engine_plan)
                    except Exception as exc:
                        raise _EngineSelectionFailed(str(exc)) from exc
                self.journal.write(record, "activating")
                evidence = self.installer.install_release(
                    verified,
                    python_runtime=python_runtime,
                    gateway_host=request.gateway_host,
                    paths=installer_paths,
                    ppu_id=request.ppu_id,
                    facility_id=request.facility_id,
                    display_name=request.display_name,
                    site_count=request.site_count,
                    health_check=health_check,
                    # Restore the previous control plane and restart the Worker
                    # on it BEFORE the previous Runtime is restarted.
                    on_rollback=lambda: rollback_hooks(restore),
                    release_proofs=release_proofs,
                    activation_inputs={"coordinator_snapshot": True,
                                       "control_plane_changed": bool(changed),
                                       "engine_changed": bool(engine_plan and engine_plan["changed"]),
                                       "python_action": python_tree.get("tree", {}).get("action"),
                                       "os_dependencies": os_dependencies},
                )
            except _RuntimeQuiesceDenied as exc:
                self.journal.write(
                    record, "verify_failed", error_code="runtime_quiesce_denied", error_message=str(exc),
                )
                raise DeploymentError(f"runtime upgrade quiesce denied: {exc}") from exc
            except _PythonRuntimeRefused as exc:
                # Pre-quiesce refusal, or a swap undone under the quiesce: the
                # Runtime still runs its previous tree and release.
                self.journal.write(
                    record, "verify_failed",
                    error_code="python_runtime_integrity_refused",
                    error_message=str(exc),
                )
                raise DeploymentError(f"Plasma Python runtime refused: {exc}") from exc
            except _ReleaseStagingRefused as exc:
                # Before the quiesce: current release, control plane, engine
                # selection and Runtime are untouched, so this is a refusal,
                # not an uncertain state that fences every later deployment.
                self.journal.write(
                    record, "verify_failed", error_code="release_staging_refused", error_message=str(exc),
                )
                raise DeploymentError(f"release staging refused: {exc}") from exc
            except _ControlPlaneNotMutated as exc:
                self.journal.write(
                    record, "verify_failed", error_code="control_plane_snapshot_failed", error_message=str(exc),
                )
                raise DeploymentError(f"control plane snapshot failed: {exc}") from exc
            except (_ControlPlaneInstallFailed, _EngineSelectionFailed) as exc:
                # The Runtime and running Worker were never restarted: putting
                # the previous files (and engine selection) back restores the
                # previous consistent set.
                try:
                    restore_engine("engine_selection_failed")
                    self._rollback_control_plane(snapshot, restart_runtime=True)
                except Exception as restore_exc:
                    self.journal.write(
                        record, "recovery_required", error_code="control_plane_rollback_failed",
                        error_message=f"{exc}; {restore_exc}",
                    )
                    raise DeploymentError(
                        f"control plane install failed and restore failed: {restore_exc}") from exc
                self.journal.write(
                    record, "rolled_back", error_code="control_plane_install_failed_rolled_back",
                    error_message=str(exc),
                )
                raise DeploymentError(f"control plane install failed; previous restored: {exc}") from exc
            except Exception as exc:
                message = str(exc)
                # Runtime and engine selection move together: whatever the
                # Runtime outcome, a non-active deployment never leaves the
                # Kit engine selected without its Runtime.
                try:
                    restore_engine("deployment_failed")
                except Exception as restore_exc:
                    self.journal.write(
                        record, "recovery_required", error_code="engine_selection_restore_failed",
                        error_message=f"{message}; {restore_exc}")
                    raise DeploymentError(
                        f"deployment failed and engine selection restore failed: {restore_exc}") from exc
                if snapshot is not None and "restored" not in message and "rollback also failed" not in message:
                    try:
                        self._rollback_control_plane(snapshot)
                    except Exception as restore_exc:
                        message += f"; rollback also failed: {restore_exc}"
                if "rollback also failed" in message:
                    state = "recovery_required"
                    code = "rollback_failed"
                elif "restored" in message:
                    state = "rolled_back"
                    code = "activation_failed_rolled_back"
                else:
                    state = "recovery_required"
                    code = "deployment_failed"
                self.journal.write(record, state, error_code=code, error_message=message)
                raise DeploymentError(f"deployment failed: {message}") from exc

        if (isinstance(quiesce, dict) and quiesce.get("token")
                and "plasma-server.service" in evidence.get("activation", {}).get("reused", [])):
            quiesce_runtime_for_restart(self.runtime_control_socket, release_token=quiesce["token"])
        self._finish_engine_selection(record.transaction_id)
        self.journal.write(record, "runtime_active")
        self._remove_legacy_root_tree(plane)
        # Evidence only: the Kit tool copies this line into the API record result.
        print("plasma-deployment-phases " + json.dumps(self.journal.phase_durations_ms, sort_keys=True),
              file=sys.stderr)
        return {
            "schema_version": SCHEMA_VERSION,
            "result": "PASS",
            "transaction": asdict(record),
            "installer_evidence": dict(evidence),
            "phase_durations_ms": dict(self.journal.phase_durations_ms),
            "control_plane": {
                "identity": identity,
                "changed_files": changed,
                "snapshot": str(snapshot),
                # The running Bootstrap service keeps its in-memory code until
                # its own (operator) restart; this transaction never restarts it.
                "bootstrap_service_restart_required": bool(changed),
            },
            "engine_selection": self._engine_result(engine_plan, engine_applied),
            "component_plan": _component_plan(evidence, changed, engine_plan, python_tree),
            "capabilities": {"fpga_update": False},
            "not_claimed": [
                "FPGA bitstream deployment",
                "PS-to-PL qualification",
                "Site I/O",
                "target power",
                "real IC programming",
                "physical multi-Site concurrency",
            ],
        }


def _component_plan(evidence: Mapping[str, Any], changed: Sequence[str],
                    engine_plan: Mapping[str, Any] | None,
                    python_tree: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """DEP-B B06-02: what this Update actually did per managed component.

    Derived from the decisions the transaction already made (no second
    planner): identical components are reused, damaged ones repaired, only
    differing ones replaced. Incompatible input never reaches this point; it
    ends verify_failed before any mutation.
    """
    tree = evidence.get("release_tree") if isinstance(evidence, Mapping) else None
    release_action = tree.get("action") if isinstance(tree, Mapping) else "unknown"
    python_action = ((python_tree or {}).get("tree") or {}).get("action")
    return [
        {"component": "runtime-release", "action": {"installed": "install", "reused": "reuse",
                                                    "repaired": "repair"}.get(release_action, "unknown")},
        {"component": "bootstrap-control-plane",
         "action": "update" if changed else "reuse", "changed_files": len(changed)},
        {"component": "openocd-engine",
         "action": "not_managed" if engine_plan is None else ("update" if engine_plan["changed"] else "reuse")},
        {"component": "plasma-python",
         "action": {"installed": "install", "reused": "reuse",
                    "repaired": "repair", "replaced": "replace"}.get(python_action, "unknown"),
         "integrity": (python_tree or {}).get("integrity", "NOT_VERIFIED")},
        {"component": "services",
         "action": ("start" if evidence.get("activation", {}).get("started")
                    else "reuse" if evidence.get("activation", {}).get("restarted") == [] else "restart"),
         **evidence.get("activation", {})},
    ]


def run_root_bundle_load(asset_set_sha256: str) -> Mapping[str, Any]:
    """Invoke the fixed protected Root Entry: bundle-load <set sha>.

    The Bootstrap service runs with ProtectHome, so the Root Entry and its
    /root tree are invisible here. systemd-run starts the Root Entry as a
    transient root unit outside this sandbox; it receives only the Set SHA.
    Anything that cannot be proven to have stopped before the PL write is
    ``recovery_required``.
    """
    if not _HEX64.fullmatch(asset_set_sha256):
        return {"result": "fpga_load_denied", "code": "ASSET_SET_SHA_INVALID"}
    try:
        entry = ROOT_ENTRY.lstat()
        runner = SYSTEMD_RUN.lstat()
    except OSError:
        return {"result": "fpga_load_denied", "code": "ROOT_ENTRY_NOT_INSTALLED"}
    if (not stat.S_ISREG(entry.st_mode) or entry.st_uid != 0 or entry.st_mode & 0o022
            or not stat.S_ISREG(runner.st_mode) or runner.st_uid != 0):
        return {"result": "fpga_load_denied", "code": "ROOT_ENTRY_NOT_INSTALLED"}
    try:
        completed = subprocess.run(
            root_bundle_load_argv(asset_set_sha256),
            check=False, capture_output=True, text=True,
            timeout=ROOT_BUNDLE_LOAD_TIMEOUT_S + 60,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C"},
        )
    except subprocess.TimeoutExpired:
        return {"result": "recovery_required", "code": "ROOT_ENTRY_TIMEOUT"}
    except OSError as exc:
        return {"result": "fpga_load_denied", "code": "ROOT_ENTRY_EXEC_FAILED:" + type(exc).__name__}
    return classify_root_bundle_load(completed.returncode, completed.stdout, completed.stderr)


def root_bundle_load_argv(asset_set_sha256: str) -> list[str]:
    return [
        str(SYSTEMD_RUN), "--wait", "--pipe", "--collect", "--quiet",
        "--service-type=exec",
        "--property=RuntimeMaxSec=%d" % ROOT_BUNDLE_LOAD_TIMEOUT_S,
        str(ROOT_ENTRY), "bundle-load", asset_set_sha256,
    ]


def classify_root_bundle_load(returncode: int, stdout: str, stderr: str) -> Mapping[str, Any]:
    """Map Root Entry output to a B3 outcome; unknown is never 'denied'."""
    receipts = [line[len("PLASMA_BUNDLE_LOAD="):] for line in stdout.splitlines()
                if line.startswith("PLASMA_BUNDLE_LOAD=")]
    if len(receipts) == 1:
        try:
            outcome = json.loads(receipts[0])
        except ValueError:
            outcome = None
        if (isinstance(outcome, dict)
                and outcome.get("result") in _BUNDLE_LOAD_OUTCOMES
                and (returncode == 0) == (outcome["result"] == "fpga_loaded")
                and returncode in (0, 3)):
            return outcome
        return {"result": "recovery_required", "code": "ROOT_ENTRY_RECEIPT_INVALID"}
    lines = stderr.strip().splitlines()
    if (not receipts and returncode == 2 and lines
            and _PATH2_DENIAL.fullmatch(lines[-1].strip())):
        # The shell Root Entry refused before starting Python: no PL access.
        return {"result": "fpga_load_denied", "code": lines[-1].strip()}
    return {"result": "recovery_required", "code": "ROOT_ENTRY_OUTCOME_UNKNOWN"}


def _load_installer(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "plasma_ppu_deployment_" + path.stem.replace("-", "_"), path)
    if spec is None or spec.loader is None:
        raise DeploymentError(f"cannot load PPU installer: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# --- Bootstrap service restart after a Runtime deployment (Gate 1 #1582) ---------------

BOOTSTRAP_SERVICE_UNIT = "plasma-bootstrap.service"
# Modules plasma-bootstrap loads once at startup. Everything else (this file,
# owner authorization, ...) is re-read per request and needs no restart.
BOOTSTRAP_RESIDENT_FILES = (
    "ppu-bootstrap-service.py", "ppu-bootstrap.py", "ppu_controller.py",
    "ppu_local_enrollment.py", "ppu_bootstrap_request_auth.py",
)
BOOTSTRAP_RESTART_RECEIPT_SCHEMA = "plasma.ppu.bootstrap-restart-receipt.v1"
BOOTSTRAP_RUNNING_CODE_SCHEMA = "plasma.ppu.bootstrap-running-code.v1"
BOOTSTRAP_RESTART_DELAY_S = 15
BOOTSTRAP_RESTART_DEADLINE_S = 120.0
BOOTSTRAP_RESTART_STATES = ("not_required", "scheduled", "restarted", "skipped", "failed")
_RESTART_HISTORY_MAX = 20


def resident_code_identity(install_root: Path) -> dict[str, str | None]:
    """SHA-256 of every Bootstrap resident module present in ``install_root``."""
    identity: dict[str, str | None] = {}
    for name in BOOTSTRAP_RESIDENT_FILES:
        path = install_root / name
        identity[name] = (_file_sha256(path)
                          if path.is_file() and not path.is_symlink() else None)
    return identity


def bootstrap_unit_identity(systemd_root: Path) -> dict[str, str | None]:
    return {name: (_file_sha256(systemd_root / name)
                   if (systemd_root / name).is_file() and not (systemd_root / name).is_symlink() else None)
            for name in ("plasma-bootstrap.service", "plasma-enroll-boot.service")}


def write_running_code(state_root: Path, install_root: Path, *, pid: int,
                       now: Callable[[], float] = time.time,
                       systemd_root: Path = Path("/etc/systemd/system")) -> dict[str, Any]:
    """Record the code the starting Bootstrap process loaded (its own evidence)."""
    payload = {
        "schema": BOOTSTRAP_RUNNING_CODE_SCHEMA,
        "pid": pid,
        "started_at_epoch_s": now(),
        "install_root": str(install_root),
        "resident": resident_code_identity(install_root),
        "unit_files": bootstrap_unit_identity(systemd_root),
    }
    state_root.mkdir(parents=True, exist_ok=True)
    _write_private_atomic(state_root / "bootstrap-running-code.json",
                          (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode(), 0o600)
    return payload


def read_restart_receipt(path: Path) -> dict[str, Any] | None:
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"schema": BOOTSTRAP_RESTART_RECEIPT_SCHEMA, "state": "failed",
                "reason": "RECEIPT_UNREADABLE"}
    if not isinstance(receipt, dict) or receipt.get("schema") != BOOTSTRAP_RESTART_RECEIPT_SCHEMA:
        return {"schema": BOOTSTRAP_RESTART_RECEIPT_SCHEMA, "state": "failed",
                "reason": "RECEIPT_UNREADABLE"}
    return receipt


def _default_http_get(url: str) -> tuple[int, Any]:
    import urllib.error
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=3.0) as response:
            return int(response.status), json.loads(response.read(65536).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return int(exc.code), None


class _Busy(Exception):
    """A lock or an in-flight record: release everything and retry later."""


class BootstrapRestart:
    """Guarded restart of plasma-bootstrap after a successful Runtime deployment.

    Local deployments restart synchronously. HTTP deployments run inside the
    Bootstrap service's own cgroup, so they schedule a transient systemd timer
    that runs ``restart-bootstrap`` outside it. The delay is never the safety
    argument: the guard holds the Bootstrap restart fence (exclusive against
    every Bootstrap POST and deployment worker) and the Coordinator lock, and
    re-proves the transaction and release identity before restarting. It never
    waits while holding a lock. Any failure only updates the receipt; the
    deployment result is unchanged.
    """

    def __init__(self, paths: DeploymentPaths, *, run: Callable[..., Any] = subprocess.run,
                 sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic,
                 now: Callable[[], float] = time.time,
                 http_get: Callable[[str], tuple[int, Any]] = _default_http_get,
                 python: str = sys.executable,
                 log: Callable[[str], None] = lambda line: print(line, file=sys.stderr)) -> None:
        self.paths = paths
        self.run = run
        self.sleep = sleep
        self.monotonic = monotonic
        self.now = now
        self.http_get = http_get
        self.python = python
        self.log = log

    # -- receipt ---------------------------------------------------------------------
    def read_receipt(self) -> dict[str, Any] | None:
        return read_restart_receipt(self.paths.restart_receipt)

    def _record(self, receipt: dict[str, Any], state: str, reason: str | None = None,
                **fields: Any) -> dict[str, Any]:
        if state not in BOOTSTRAP_RESTART_STATES:
            raise ValueError(state)
        at = self.now()
        receipt.update(fields, state=state, reason=reason, updated_at_epoch_s=at)
        history = list(receipt.get("history") or [])
        history.append({"state": state, "reason": reason, "at_epoch_s": at})
        receipt["history"] = history[-_RESTART_HISTORY_MAX:]
        self.paths.bootstrap_state_root.mkdir(parents=True, exist_ok=True)
        _write_private_atomic(self.paths.restart_receipt,
                              (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode(), 0o600)
        self.log(f"plasma-bootstrap restart: {state}"
                 + (f" ({reason})" if reason else "")
                 + f" coordinator_transaction_id={receipt.get('coordinator_transaction_id')}")
        return receipt

    # -- facts -----------------------------------------------------------------------
    def _systemctl(self, *args: str, timeout: float = 30.0) -> Any:
        return self.run(["systemctl", *args], check=False, capture_output=True, text=True,
                        timeout=timeout)

    def main_pid(self) -> int | None:
        try:
            done = self._systemctl("show", "-p", "MainPID", "--value", BOOTSTRAP_SERVICE_UNIT)
            pid = int(str(done.stdout).strip() or "0")
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        return pid if pid > 0 else None

    def is_active(self) -> bool:
        try:
            return self._systemctl("is-active", "--quiet", BOOTSTRAP_SERVICE_UNIT).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def health_url(self) -> str | None:
        unit = self.paths.systemd_root / BOOTSTRAP_SERVICE_UNIT
        try:
            text = unit.read_text(encoding="utf-8")
        except OSError:
            return None
        match = re.search(r"--host\s+(\S+)", text)
        if match is None:
            return None
        port = re.search(r"--port\s+(\d+)", text)
        return f"http://{match.group(1)}:{port.group(1) if port else 18081}/v1/health"

    def running_code(self) -> dict[str, Any] | None:
        try:
            payload = json.loads(self.paths.running_code.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if (not isinstance(payload, dict) or payload.get("schema") != BOOTSTRAP_RUNNING_CODE_SCHEMA
                or type(payload.get("pid")) is not int or not isinstance(payload.get("resident"), dict)):
            return None
        return payload

    def decide(self, changed_files: Sequence[str]) -> tuple[bool, str]:
        """Restart only when the code the service actually runs differs."""
        if self.main_pid() is None and not self.is_active():
            # SSH rescue with the Bootstrap stopped: it must end running the
            # installed code whatever changed (the local guard starts it).
            return True, "not_running"
        installed = resident_code_identity(self.paths.bootstrap_install_root)
        running = self.running_code()
        if running is not None and running["pid"] == self.main_pid():
            return (running["resident"] != installed or running.get("unit_files") !=
                    bootstrap_unit_identity(self.paths.systemd_root)), "running_code"
        # The running process predates running-code evidence: use the change set.
        return any(name in BOOTSTRAP_RESIDENT_FILES or name.startswith("systemd/")
                   for name in changed_files), "changed_files"

    # -- trigger ---------------------------------------------------------------------
    def after_deploy(self, result: Mapping[str, Any], *, api_transaction_id: str | None,
                     delay_s: int = BOOTSTRAP_RESTART_DELAY_S,
                     deadline_s: float = BOOTSTRAP_RESTART_DEADLINE_S) -> dict[str, Any]:
        """Only for a successful (``runtime_active``) Runtime deployment result."""
        transaction = result.get("transaction") or {}
        plane = result.get("control_plane") or {}
        identity = plane.get("identity") or {}
        coordinator_tx = transaction.get("transaction_id")
        release_id = identity.get("release_id")
        if (result.get("result") != "PASS" or transaction.get("state") != "runtime_active"
                or not isinstance(coordinator_tx, str) or not isinstance(release_id, str)
                or identity.get("transaction_id") != coordinator_tx):
            raise DeploymentError("BOOTSTRAP_RESTART_REQUIRES_SUCCESSFUL_DEPLOYMENT")
        existing = self.read_receipt()
        if (existing is not None and existing.get("coordinator_transaction_id") == coordinator_tx
                and existing.get("state") in {"scheduled", "restarted"}):
            return existing  # never a second timer or restart for one transaction
        needed, basis = self.decide(list(plane.get("changed_files") or ()))
        receipt: dict[str, Any] = {
            "schema": BOOTSTRAP_RESTART_RECEIPT_SCHEMA,
            "coordinator_transaction_id": coordinator_tx,
            "api_transaction_id": api_transaction_id,
            "release_id": release_id,
            "control_plane_manifest_sha256": identity.get("control_plane_manifest_sha256"),
            "mode": "http" if api_transaction_id else "local",
            "basis": basis,
            "before_pid": self.main_pid(),
            "unit_files": bootstrap_unit_identity(self.paths.systemd_root),
            "created_at_epoch_s": self.now(),
        }
        if not needed:
            return self._record(receipt, "not_required")
        if api_transaction_id is None:
            return self.guard(coordinator_transaction_id=coordinator_tx, api_transaction_id=None,
                              release_id=release_id, deadline_s=deadline_s, receipt=receipt)
        unit = "plasma-bootstrap-restart-" + re.sub(r"[^A-Za-z0-9]", "", coordinator_tx)[:40]
        argv = [
            "systemd-run", "--unit", unit, "--collect",
            f"--on-active={int(delay_s)}s", "--timer-property=AccuracySec=1s",
            "--description", "Plasma Bootstrap restart after Runtime deployment",
            self.python, str(self.paths.bootstrap_install_root / "ppu-bootstrap-deployment.py"),
            "--bootstrap-state-root", str(self.paths.bootstrap_state_root),
            "--product-root", str(self.paths.product_root),
            "--systemd-root", str(self.paths.systemd_root),
            "restart-bootstrap",
            "--coordinator-transaction-id", coordinator_tx,
            "--api-transaction-id", api_transaction_id,
            "--release-id", release_id,
            "--deadline-s", str(int(deadline_s)),
        ]
        receipt = self._record(receipt, "scheduled", unit=unit, fire_after_s=int(delay_s))
        try:
            done = self.run(argv, check=False, capture_output=True, text=True, timeout=30)
            ok = done.returncode == 0
            detail = (str(done.stderr or "")[-300:]).strip()
        except (OSError, subprocess.SubprocessError) as exc:
            ok, detail = False, type(exc).__name__
        if not ok:
            return self._record(receipt, "failed", "SCHEDULE_FAILED", detail=detail)
        return receipt

    # -- guard -----------------------------------------------------------------------
    def guard(self, *, coordinator_transaction_id: str, api_transaction_id: str | None,
              release_id: str, deadline_s: float = BOOTSTRAP_RESTART_DEADLINE_S,
              receipt: dict[str, Any] | None = None) -> dict[str, Any]:
        existing = self.read_receipt()
        if receipt is None:
            if (existing is not None
                    and existing.get("coordinator_transaction_id") == coordinator_transaction_id):
                receipt = dict(existing)
            elif existing is None:
                receipt = {"schema": BOOTSTRAP_RESTART_RECEIPT_SCHEMA,
                           "coordinator_transaction_id": coordinator_transaction_id,
                           "api_transaction_id": api_transaction_id, "release_id": release_id,
                           "mode": "http" if api_transaction_id else "local",
                           "before_pid": self.main_pid(),
                           "unit_files": bootstrap_unit_identity(self.paths.systemd_root),
                           "created_at_epoch_s": self.now()}
            else:
                # A stale or foreign timer never overwrites the current receipt.
                receipt = None
        deadline = self.monotonic() + max(0.0, float(deadline_s))
        busy = "RESTART_FENCE_BUSY"
        while True:
            try:
                return self._attempt(coordinator_transaction_id, api_transaction_id,
                                     release_id, receipt)
            except _Busy as exc:
                busy = str(exc)
            if self.monotonic() >= deadline:
                return self._finish(receipt, "skipped", busy, coordinator_transaction_id)
            self.sleep(1.0)

    def _finish(self, receipt: dict[str, Any] | None, state: str, reason: str,
                coordinator_tx: str, **fields: Any) -> dict[str, Any]:
        if receipt is None:
            self.log(f"plasma-bootstrap restart: {state} ({reason}) "
                     f"coordinator_transaction_id={coordinator_tx} (receipt not owned)")
            return {"schema": BOOTSTRAP_RESTART_RECEIPT_SCHEMA, "state": state, "reason": reason,
                    "coordinator_transaction_id": coordinator_tx, "receipt_written": False, **fields}
        return self._record(receipt, state, reason, **fields)

    @staticmethod
    def _read_json(path: Path) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _attempt(self, coordinator_tx: str, api_tx: str | None, release_id: str,
                 receipt: dict[str, Any] | None) -> dict[str, Any]:
        self.paths.bootstrap_state_root.mkdir(parents=True, exist_ok=True)
        with ExitStack() as locks:
            for path, code in ((self.paths.restart_fence, "RESTART_FENCE_BUSY"),
                               (self.paths.lock, "DEPLOYMENT_LOCK_BUSY")):
                stream = locks.enter_context(path.open("a+b"))
                os.chmod(path, 0o600)
                try:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise _Busy(code) from None
                locks.callback(fcntl.flock, stream.fileno(), fcntl.LOCK_UN)
            # Both held: no Bootstrap POST, deployment worker or Coordinator
            # transaction can start until the restart is proven.
            journal = self._read_json(self.paths.journal)
            if not isinstance(journal, dict) or journal.get("transaction_id") != coordinator_tx:
                return self._finish(receipt, "skipped", "STALE_TRANSACTION", coordinator_tx)
            if journal.get("state") != "runtime_active":
                return self._finish(receipt, "skipped", "NOT_SUCCESSFUL", coordinator_tx)
            identity = self._read_json(self.paths.bootstrap_install_root / CONTROL_PLANE_IDENTITY)
            current = self.paths.product_root / "current"
            try:
                current_release = os.readlink(current).rstrip("/").rsplit("/", 1)[-1]
            except OSError:
                current_release = None
            if (not isinstance(identity, dict) or identity.get("transaction_id") != coordinator_tx
                    or identity.get("release_id") != release_id or current_release != release_id):
                return self._finish(receipt, "skipped", "RELEASE_IDENTITY_MISMATCH", coordinator_tx)
            if api_tx is not None:
                record = self._read_json(self.paths.bootstrap_state_root / "deployment-api.json")
                if not isinstance(record, dict) or record.get("transaction_id") != api_tx:
                    return self._finish(receipt, "skipped", "STALE_TRANSACTION", coordinator_tx)
                if record.get("state") in {"queued", "running"}:
                    raise _Busy("API_RECORD_IN_FLIGHT")  # worker still writing its receipt
                if record.get("state") != "succeeded":
                    return self._finish(receipt, "skipped", "NOT_SUCCESSFUL", coordinator_tx)
            if (receipt is not None and receipt.get("state") == "restarted"
                    and receipt.get("coordinator_transaction_id") == coordinator_tx):
                self.log("plasma-bootstrap restart: duplicate ignored "
                         f"coordinator_transaction_id={coordinator_tx}")
                return receipt
            return self._restart(receipt, coordinator_tx)

    def _poll(self, seconds: float, probe: Callable[[], Any]) -> Any:
        end = self.monotonic() + seconds
        while True:
            value = probe()
            if value:
                return value
            if self.monotonic() >= end:
                return None
            self.sleep(0.5)

    def loaded_units(self):
        evidence = {}
        for name, digest in bootstrap_unit_identity(self.paths.systemd_root).items():
            if digest is None:
                continue
            done = self._systemctl("show", name,
                "--property=FragmentPath,NeedDaemonReload,ExecStart,Before,After")
            fields = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
            command = re.search(r"argv\[\]=(.*?) ;", fields.get("ExecStart", ""))
            expected = [line[10:] for line in (self.paths.systemd_root / name).read_text().splitlines()
                        if line.startswith("ExecStart=")]
            if (done.returncode != 0 or fields.get("NeedDaemonReload") != "no"
                    or fields.get("FragmentPath") != str(self.paths.systemd_root / name)
                    or len(expected) != 1 or command is None
                    or shlex.split(command[1]) != shlex.split(expected[0])
                    or name == "plasma-enroll-boot.service" and
                       "plasma-bootstrap.service" not in fields.get("Before", "").split()):
                raise DeploymentError("BOOTSTRAP_LOADED_UNIT_UNVERIFIED:" + name)
            evidence[name] = {"sha256": digest, "loaded": fields}
        return evidence

    def reconcile_started(self):
        # A reboot or interruption can lose a transient timer after publication.
        # Observe the already-started process through the existing guard/receipt;
        # never create a new deployment or restart an old process from this read.
        receipt = self.read_receipt()
        running = self.running_code()
        if (receipt and receipt.get("state") == "scheduled" and running
                and receipt.get("before_pid") != self.main_pid()
                and running.get("pid") == self.main_pid()
                and running.get("resident") == resident_code_identity(self.paths.bootstrap_install_root)
                and running.get("unit_files") == receipt.get("unit_files")):
            return self.guard(coordinator_transaction_id=receipt["coordinator_transaction_id"],
                api_transaction_id=receipt.get("api_transaction_id"), release_id=receipt["release_id"],
                deadline_s=0)
        return receipt

    def _restart(self, receipt: dict[str, Any] | None, coordinator_tx: str) -> dict[str, Any]:
        before = self.main_pid()
        code = self.running_code()
        already_started = bool(receipt and before != receipt.get("before_pid") and code
            and code.get("pid") == before
            and code.get("resident") == resident_code_identity(self.paths.bootstrap_install_root)
            and code.get("unit_files") == receipt.get("unit_files"))
        try:
            done = (None if already_started else
                    self._systemctl("restart", BOOTSTRAP_SERVICE_UNIT, timeout=60.0))
            restarted = already_started or done.returncode == 0
        except (OSError, subprocess.SubprocessError):
            restarted = False
        if not restarted:
            return self._finish(receipt, "failed", "SYSTEMCTL_RESTART_FAILED", coordinator_tx,
                                before_pid=before)

        def new_pid() -> int | None:
            pid = self.main_pid()
            return pid if pid is not None and (already_started or pid != before) and self.is_active() else None

        after = self._poll(30.0, new_pid)
        if after is None:
            return self._finish(receipt, "failed", "SERVICE_NOT_ACTIVE_WITH_NEW_PID", coordinator_tx,
                                before_pid=before, after_pid=self.main_pid())
        url = self.health_url()

        def healthy() -> dict[str, Any] | None:
            if url is None:
                return None
            try:
                status, payload = self.http_get(url)
            except Exception:  # noqa: BLE001 - any transport failure is "not yet"
                return None
            ok = (status == 200 and isinstance(payload, dict)
                  and payload.get("service") == "plasma-ppu-bootstrap")
            return {"url": url, "status": status} if ok else None

        health = self._poll(20.0, healthy)
        if health is None:
            return self._finish(receipt, "failed", "HEALTH_FAILED", coordinator_tx,
                                before_pid=before, after_pid=after, health_url=url)
        installed = resident_code_identity(self.paths.bootstrap_install_root)

        def running() -> dict[str, Any] | None:
            code = self.running_code()
            return code if code is not None and code["pid"] == after and code["resident"] == installed \
                else None

        code = self._poll(10.0, running)
        if code is None:
            return self._finish(receipt, "failed", "RUNNING_CODE_UNVERIFIED", coordinator_tx,
                                before_pid=before, after_pid=after, health=health)
        try:
            units = self.loaded_units()
            if receipt and receipt.get("unit_files") != bootstrap_unit_identity(self.paths.systemd_root):
                raise DeploymentError("BOOTSTRAP_UNIT_CHANGED_DURING_RESTART")
        except Exception as exc:
            return self._finish(receipt, "failed", "RUNNING_UNIT_UNVERIFIED", coordinator_tx,
                                detail=str(exc), after_pid=after)
        return self._finish(receipt, "restarted", None, coordinator_tx,
                            unit_evidence=units, recovered=already_started,
                            before_pid=before, after_pid=after, health=health,
                            running_code={"pid": code["pid"], "resident": code["resident"],
                                          "started_at_epoch_s": code.get("started_at_epoch_s")})


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Plasma PPU Bootstrap local deployment engine")
    parser.add_argument(
        "--installer",
        type=Path,
        default=Path(__file__).with_name("ppu-z2-installer.py"),
    )
    parser.add_argument("--bootstrap-state-root", type=Path, default=Path("/var/lib/plasma-bootstrap"))
    parser.add_argument("--product-root", type=Path, default=Path("/opt/plasma"))
    parser.add_argument("--config-root", type=Path, default=Path("/etc/plasma"))
    parser.add_argument("--runtime-state-root", type=Path, default=Path("/var/lib/plasma"))
    parser.add_argument("--log-root", type=Path, default=Path("/var/log/plasma"))
    parser.add_argument("--systemd-root", type=Path, default=Path("/etc/systemd/system"))
    parser.add_argument(
        "--runtime-control-socket", type=Path, default=None,
        help=("Runtime control socket that grants the Active Set Job-admission lease "
              "(default: the Runtime's fixed /run/plasma-server/control.sock)"),
    )
    parser.add_argument("--mock-windows-instance")
    sub = parser.add_subparsers(dest="command", required=True)

    os_provision = sub.add_parser("provision-os", help="turn off automatic APT updates and NTP clients")
    os_provision.add_argument("--packages", type=Path, required=True)
    os_provision.add_argument("--api-transaction-id", help="Bootstrap API correlation ID; not authority")

    deploy = sub.add_parser("deploy", help="verify, stage, activate and health-check one PPU release")
    deploy.add_argument("--release-artifact", type=Path, required=True)
    deploy.add_argument("--sidecar", type=Path)
    deploy.add_argument("--plasma-python", type=Path)
    deploy.add_argument("--python-artifact", type=Path)
    deploy.add_argument("--python-sidecar", type=Path)
    deploy.add_argument("--gateway-host", required=True)
    deploy.add_argument("--ppu-id")
    deploy.add_argument("--facility-id")
    deploy.add_argument("--display-name")
    deploy.add_argument("--site-count", type=int, default=8,
                        help="Site count for fresh PPU configuration (1..8); upgrades preserve existing YAML")
    deploy.add_argument("--api-transaction-id", help="optional Bootstrap API correlation ID; not authority")
    deploy.add_argument(
        "--openocd-engine-id",
        help=("Kit-pinned Unified OpenOCD engine (installed by openocd-runtime.py) that this "
              "transaction selects for the Site Worker; omitted = selection unchanged"))
    b3 = sub.add_parser("install-bundle", help="B3 canonical v3 Install/Activate or explicit stage_only")
    b3.add_argument("--release-artifact", type=Path, required=True)
    b3.add_argument("--artifact-sha256", required=True)
    b3.add_argument("--platform", required=True)
    b3.add_argument("--board", required=True)
    b3.add_argument("--fpga-part", required=True)
    b3.add_argument("--api-transaction-id", required=True)
    b3.add_argument("--mode", required=True, choices=("activate", "stage_only"))
    b3.add_argument("--fpga-load", action="store_true",
                    help="also load the Bundle's FPGA Image via the protected Root Entry")

    fpga = sub.add_parser(
        "resolve-fpga",
        help="ADR-0004 Job FPGA resolution: plan (read-only), or the authorized switch")
    fpga.add_argument("--site", type=int, action="append", required=True)
    fpga.add_argument("--operation", action="append", required=True)
    fpga.add_argument("--board", required=True)
    fpga.add_argument("--fpga-part", required=True)
    fpga.add_argument("--switch-to", help="Library Set SHA-256 of the authorized plan")
    fpga.add_argument("--api-transaction-id")

    restart = sub.add_parser(
        "restart-bootstrap",
        help="guarded plasma-bootstrap restart for one successful Runtime deployment")
    restart.add_argument("--coordinator-transaction-id", required=True)
    restart.add_argument("--api-transaction-id")
    restart.add_argument("--release-id", required=True)
    restart.add_argument("--deadline-s", type=float, default=BOOTSTRAP_RESTART_DEADLINE_S)

    deploy.add_argument(
        "--qualification-fail-health-check",
        action="store_true",
        help=(
            "HIL only: fail the post-activation health check so the real installer must restore "
            "an existing previous release"
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if sys.platform == "win32":
        if args.command != "install-bundle" or args.platform != "mock" or args.fpga_load:
            parser.error("native Windows Coordinator accepts Mock Bundle installation only")
        try:
            pipe_address(args.mock_windows_instance, "runtime")
        except ValueError as exc:
            parser.error(str(exc))
    elif args.mock_windows_instance is not None:
        parser.error("Windows Mock pipe instances require Windows")
    paths = DeploymentPaths(
        bootstrap_state_root=args.bootstrap_state_root,
        product_root=args.product_root,
        config_root=args.config_root,
        runtime_state_root=args.runtime_state_root,
        log_root=args.log_root,
        systemd_root=args.systemd_root,
    )
    local = (args.command in {"deploy", "provision-os"} and not args.api_transaction_id) or (
        args.command == "resolve-fpga" and args.switch_to is not None and not args.api_transaction_id)
    if not local:
        return _main_locked(args, paths)
    # DPS-01: the explicit device-local Coordinator (factory, maintenance, SSH
    # rescue) takes the same PPU Operation State gate as the Bootstrap API. It
    # needs no PLASMA service: no Bootstrap, Runtime or Gateway must run.
    gate = OperationGate(paths.operation_state)
    owner = operation_owner("local", "local-" + uuid.uuid4().hex)
    try:
        gate.claim_deployment(owner, runtime_control_socket=args.runtime_control_socket, local=True)
    except OperationRefused as exc:
        print(f"ppu-bootstrap-deployment: operation refused: {exc}", file=sys.stderr)
        return 2
    code = 2
    try:
        code = _main_locked(args, paths)
    finally:
        # Success rechecks the PPU (BOOTING; the Bootstrap POST decides IDLE);
        # anything else is RECOVERY. Never IDLE without a POST.
        gate.transition("BOOTING" if code == 0 else "RECOVERY",
                        reason="local deployment " + ("succeeded" if code == 0 else "failed"),
                        owner_id=owner["id"])
    return code


def _main_locked(args: argparse.Namespace, paths: DeploymentPaths) -> int:
    if args.command == "restart-bootstrap":
        receipt = BootstrapRestart(paths).guard(
            coordinator_transaction_id=args.coordinator_transaction_id,
            api_transaction_id=args.api_transaction_id, release_id=args.release_id,
            deadline_s=args.deadline_s)
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 1 if receipt.get("state") == "failed" else 0
    installer = _load_installer(args.installer)
    if args.command == "provision-os":
        try:
            result = DeploymentCoordinator(paths=paths, installer=installer,
                                            runtime_control_socket=args.runtime_control_socket).provision_os(
                                                args.packages, api_transaction_id=args.api_transaction_id)
        except (DeploymentError, OSError, subprocess.SubprocessError, installer.Z2InstallerError) as exc:
            print(f"ppu-bootstrap-deployment: OS provisioning failed: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    if args.command == "resolve-fpga":
        coordinator = DeploymentCoordinator(paths=paths, installer=installer,
                                            runtime_control_socket=args.runtime_control_socket)
        requirement = {"site_ids": args.site, "operations": args.operation}
        target = {"board": args.board, "fpga_part": args.fpga_part}
        try:
            result = (coordinator.plan_job_fpga(requirement, target=target)
                      if args.switch_to is None else
                      coordinator.switch_job_fpga(args.switch_to, requirement, target=target,
                                                  api_transaction_id=args.api_transaction_id or ""))
        except DeploymentError as exc:
            print("ppu-bootstrap-deployment: FPGA resolution denied: " + str(exc), file=sys.stderr)
            return 2
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    if args.command == "install-bundle":
        request = BundleV3InstallRequest(
            archive=args.release_artifact,
            artifact_sha256=args.artifact_sha256,
            target_profile={
                "platform": args.platform, "board": args.board,
                "fpga_part": args.fpga_part,
            },
            api_transaction_id=args.api_transaction_id,
            mode=args.mode, fpga_load=bool(args.fpga_load),
        )
        try:
            result = DeploymentCoordinator(
                paths=paths, installer=installer,
                runtime_control_socket=args.runtime_control_socket,
                mock_windows_instance=args.mock_windows_instance,
            ).execute_bundle_v3_install(request, require_live_api_record=True)
        except DeploymentLockBusy as exc:
            print(PREINSTALL_REFUSAL_PREFIX + json.dumps({
                "component": "deployment-coordinator", "code": "DEPLOYMENT_LOCK_BUSY",
                "mutation": False, "api_transaction_id": args.api_transaction_id}, sort_keys=True))
            print(f"ppu-bootstrap-deployment: B3 install not started: {exc}", file=sys.stderr)
            return EXIT_PREINSTALL_REFUSED
        except DeploymentError as exc:
            print("ppu-bootstrap-deployment: B3 install denied: " + str(exc), file=sys.stderr)
            return 2
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    release_artifact = args.release_artifact.resolve()
    sidecar = (args.sidecar or Path(str(release_artifact) + ".sha256")).resolve()
    request = DeploymentRequest(
        release_artifact=release_artifact,
        sidecar=sidecar,
        plasma_python=(args.plasma_python.resolve() if args.plasma_python else paths.product_root / "python"),
        python_artifact=args.python_artifact, python_sidecar=args.python_sidecar,
        gateway_host=args.gateway_host,
        ppu_id=args.ppu_id,
        facility_id=args.facility_id,
        display_name=args.display_name,
        site_count=args.site_count,
        qualification_fail_health_check=bool(args.qualification_fail_health_check),
        api_transaction_id=args.api_transaction_id,
        openocd_engine_id=args.openocd_engine_id,
        require_os_dependencies=True,
    )
    try:
        result = DeploymentCoordinator(
            paths=paths, installer=installer,
            runtime_control_socket=args.runtime_control_socket,
        ).execute(request)
    except DeploymentError as exc:
        print(f"ppu-bootstrap-deployment: {exc}", file=sys.stderr)
        return 2
    # The deployment already succeeded; a restart problem only lands in the
    # receipt and never changes this result.
    result = dict(result)
    plane = dict(result.get("control_plane") or {})
    try:
        plane["bootstrap_service_restart"] = BootstrapRestart(paths).after_deploy(
            result, api_transaction_id=request.api_transaction_id)
    except Exception as exc:  # noqa: BLE001
        plane["bootstrap_service_restart"] = {
            "schema": BOOTSTRAP_RESTART_RECEIPT_SCHEMA, "state": "failed",
            "reason": f"RESTART_TRIGGER_ERROR:{type(exc).__name__}"}
    result["control_plane"] = plane
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
