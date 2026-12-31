"""Deployment/maintenance profile routing to the EXISTING platform backends.

The portable CLI core never calls systemd, sudo, SSH or a Z2 directly. Every
install/deploy/verify/status/logs/restart operation is executed by the
platform backend that already owns it (installer, Bundle v3/Bootstrap,
Deployment Coordinator, Root Guard and rollback live there, not here).

Backends are found in ``PLASMA_CLI_BACKEND_DIR`` (set by the repository
launcher ``scripts/plasmactl``). A standalone wheel without a checkout has no
backends and refuses these commands instead of guessing.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

PROFILES = ("integration", "local-control-station", "z2-ps")
# Overrides keep the existing test/operator hooks of the former Bash router.
_BACKENDS = {
    "integration": ("PLASMACTL_INTEGRATION_BACKEND", "plasmactl-integration"),
    "local-control-station": ("PLASMA_LOCAL_CONTROL_STATION_BACKEND",
                              "plasmactl-local-control-station"),
    "z2-ps": ("PLASMA_Z2_PS_BACKEND", "plasmactl-z2-ps"),
    "integration-verify": ("PLASMACTL_VERIFY_BACKEND", "plasmactl-verify"),
}
# Which profile backend implements which maintenance command.
SUPPORTED = {
    "install": PROFILES, "deploy": PROFILES, "verify": PROFILES, "status": PROFILES,
    "logs": ("integration", "local-control-station", "z2-ps"),
    "restart": ("integration", "local-control-station"),
}
INTEGRATION_ONLY = {
    "update": "update_code", "test": "run_tests", "web-restart": "restart_web_console",
    "restart-web": "restart_web_console", "start": "start_services",
    "stop": "stop_services", "ports": "show_ports", "update-and-restart": "deploy",
}
_INTEGRATION_FUNCTION = {"install": "install_services", "deploy": "deploy",
                         "status": "show_status", "restart": "restart_services",
                         "logs": "show_logs"}
# Load the integration backend as a library, then re-exec deploy through the
# operator launcher so an updated checkout keeps using the unified CLI.
_INTEGRATION_SHIM = (
    'PLASMACTL_LIB_ONLY=1; source "$0"; unset PLASMACTL_LIB_ONLY; '
    'script_path="${PLASMACTL_WRAPPER:-$script_path}"; '
    '"$@"'
)


class OperationError(RuntimeError):
    pass


def backend(name: str) -> Path:
    env, filename = _BACKENDS[name]
    override = os.environ.get(env)
    if override:
        path = Path(override)
    else:
        root = os.environ.get("PLASMA_CLI_BACKEND_DIR")
        if not root:
            raise OperationError(
                f"{name} backend is not available on this host: deployment operations run "
                "through a PLASMA checkout launcher (scripts/plasmactl)")
        path = Path(root) / filename
    if not path.is_file():
        raise OperationError(f"{name} backend is missing: {path}")
    return path


def _run(argv: list[str]) -> int:
    return subprocess.run(argv, check=False).returncode


def run_profile(command: str, profile: str, args: list[str]) -> int:
    """Delegate one maintenance command to its existing profile backend."""
    if profile not in PROFILES:
        raise OperationError(f"unknown deployment profile: {profile}")
    if profile not in SUPPORTED.get(command, ()):
        raise OperationError(f"{command} is not provided by the {profile} backend")
    if profile == "integration":
        if command == "logs":
            if len(args) > 1:
                raise OperationError("logs accepts at most one integration log target")
            args = [args[0] if args else "all"]
        elif command == "verify":
            if len(args) > 1:
                raise OperationError("integration verify accepts at most one target")
        elif args:
            raise OperationError(f"integration {command} does not accept profile options")
        if command == "verify":
            return _run(["bash", str(backend("integration-verify")), *args])
        return integration(_INTEGRATION_FUNCTION[command], args)
    if command in ("status", "logs", "restart") and args:
        raise OperationError(f"{command} accepts one deployment profile only")
    return _run(["bash", str(backend(profile)), command, *args])


def integration(function: str, args: list[str] | None = None) -> int:
    return _run(["bash", "-c", _INTEGRATION_SHIM, str(backend("integration")),
                 function, *(args or [])])


HIL_HARNESS = "tools/engineering/diagnostics/plasma_engineering_hil.py"


def hil_programming(args: list[str]) -> int:
    """SWPC engineering Blue Pill A/B + USB CDC harness (retained, separate)."""
    # The harness is a checkout engineering tool resolved from the launcher's
    # repository root (scripts/plasmactl), not a backend and not shipped in kits.
    launcher = os.environ.get("PLASMACTL_WRAPPER")
    if not launcher:
        raise OperationError("hil programming requires a PLASMA checkout launcher")
    script = Path(launcher).parent.parent / HIL_HARNESS
    if not script.is_file():
        raise OperationError(f"hil programming harness is missing: {script}")
    os.execvp("python3", ["python3", str(script), *args])
    return 1  # pragma: no cover - exec does not return


# DPS-01: remote Update/Bundle goes straight to the PPU Bootstrap, which alone
# admits (PPU Operation State), owns and completes a deployment. The CLI signs
# with the controller's own enrolled credential through the existing Controller
# library (HMAC, generation, response MAC) in-process: no Manager service is
# needed. The local profile backends above remain the factory/SSH rescue path.
UPDATE_JOURNAL_SCHEMA = "plasma.utility.ppu-update-journal.v2"
MANAGER_CONFIG_ENV = "PLASMA_MANAGER_CONFIG"


def _alias(alias: str) -> str:
    from .api import FleetError
    if (not isinstance(alias, str) or not 1 <= len(alias) <= 128
            or alias != alias.strip() or alias in (".", "..")
            or "/" in alias or "\\" in alias
            or any(ord(c) < 32 or ord(c) == 127 for c in alias)):
        raise FleetError("invalid PPU alias")
    return alias


class PPUBootstrap:
    """One registered PPU's Bootstrap API, signed with this controller's
    enrolled credential (the same store and library the Console's Manager
    uses). Answers map onto the CLI's refused/unknown outcome contract."""

    def __init__(self, manager_config: Path, alias: str, *, timeout: float = 30.0) -> None:
        from .api import FleetError
        self.alias = _alias(alias)
        try:
            from plasma_manager.bootstrap import BootstrapCredentialStore
            from plasma_manager.config import load_manager_config
            from plasma_manager.registry import PPURegistryStore
            from plasma_manager.verified_bootstrap import VerifiedManagerBootstrapCoordinator
        except ImportError as exc:
            raise FleetError("the Controller Bootstrap library (plasma_manager) is unavailable") from exc
        try:
            config = load_manager_config(manager_config)
        except Exception as exc:  # noqa: BLE001 - any config failure is a usage error
            raise FleetError(f"controller configuration is unreadable: {type(exc).__name__}") from exc
        if config.registry_state_path is None or not config.registry_state_path.is_file():
            raise FleetError("controller registry state is required for an enrolled PPU credential")
        registry = PPURegistryStore(config.ppus, config.registry_state_path)
        credentials = BootstrapCredentialStore(
            BootstrapCredentialStore.path_for_registry(config.registry_state_path))
        self.coordinator = VerifiedManagerBootstrapCoordinator(registry, credentials, timeout)

    def status(self) -> dict:
        from .api import FleetError
        try:
            body = self.coordinator.status(self.alias)
        except Exception as exc:  # noqa: BLE001 - a read never mutates
            raise FleetError(f"PPU Bootstrap status failed: {type(exc).__name__}") from exc
        if body.get("ppu_alias") != self.alias or not isinstance(body.get("bootstrap"), dict):
            raise FleetError("PPU Bootstrap status identity or contract mismatch")
        return body

    def post(self, action: str, body: dict | None = None, *, upload_id: str | None = None) -> dict:
        from .api import ManagerRefused, ManagerUnknown
        coordinator, alias = self.coordinator, self.alias
        try:
            if action == "uploads":
                status, payload = coordinator.create_upload(alias, body)
            elif action == "chunks":
                status, payload = coordinator.append_chunk(alias, upload_id, body)
            elif action == "commit":
                status, payload = coordinator.commit_upload(alias, upload_id)
            elif action == "deployments":
                status, payload = coordinator.start_deployment(alias, body)
            else:
                raise ValueError(action)
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001 - transport, MAC or credential: unknown
            raise ManagerUnknown(f"PPU Bootstrap {action} answer unknown: {type(exc).__name__}",
                                 retryable_chunk=action == "chunks") from exc
        if isinstance(payload, dict) and payload.get("ok") is False and 400 <= status < 500:
            error = payload.get("error")
            code = (error.get("code") if isinstance(error, dict)
                    else payload.get("code") or error)
            message = error.get("message") if isinstance(error, dict) else payload.get("message")
            raise ManagerRefused(status, code if isinstance(code, str) else None,
                                 message if isinstance(message, str) else None)
        if status >= 300 or not isinstance(payload, dict) or payload.get("ok") is not True:
            raise ManagerUnknown(f"PPU Bootstrap {action} answer unknown: HTTP {status}",
                                 retryable_chunk=action == "chunks" and status in (502, 503, 504))
        return payload


def manager_config_path(value: Path | None) -> Path:
    from .api import FleetError
    value = value or (Path(os.environ[MANAGER_CONFIG_ENV]) if os.environ.get(MANAGER_CONFIG_ENV) else None)
    if value is None:
        raise FleetError(f"--manager-config or {MANAGER_CONFIG_ENV} names the controller configuration")
    return value.resolve()


def fpga_image(manager_config: Path, action: str, value: Path | str | None) -> dict:
    """FPGA Images of the Controller on this host, for its Projects (#2052)."""
    from .api import FleetError
    try:
        from plasma_manager.config import load_manager_config
        from plasma_manager.fpga_images import FpgaImages
    except ImportError as exc:
        raise FleetError(f"a Controller library is unavailable: {exc.name or exc}") from exc
    try:
        images = FpgaImages(load_manager_config(manager_config).registry_state_path)
        if action == "add":
            value = images.add(value)
        elif action == "remove":
            images.remove(value)
        return {"ok": True, **({"fpga_images": images.list()} if action == "list"
                               else {"fpga_package_sha256": value, "action": action})}
    except (ValueError, OSError, RuntimeError) as exc:
        raise FleetError(f"refused: {exc}") from exc


def programmer_package(manager_config: Path, action: str, value: Path | str | None) -> dict:
    """Programmer Packages of the Controller on this host, for exported Projects (#2052)."""
    from .api import FleetError
    try:
        from plasma_manager.config import load_manager_config
        from plasma_manager.programmer_packages import ProgrammerPackages
    except ImportError as exc:
        raise FleetError(f"a Controller library is unavailable: {exc.name or exc}") from exc
    try:
        packages = ProgrammerPackages(load_manager_config(manager_config).registry_state_path)
        if action == "add":
            value = packages.add(value)
        elif action == "remove":
            packages.remove(value)
        return {"ok": True, **({"programmer_packages": packages.list()} if action == "list"
                               else {"component": value, "action": action})}
    except (ValueError, OSError, RuntimeError) as exc:
        raise FleetError(f"refused: {exc}") from exc


def customer_route(manager_config: Path, action: str, value: Path | str | None) -> dict:
    """Customer Programming Routes of the Controller on this host (#2012)."""
    from .api import FleetError
    try:
        from plasma_manager.config import load_manager_config
        from plasma_manager.customer_routes import CustomerRoutes
    except ImportError as exc:
        raise FleetError(f"a Controller library is unavailable: {exc.name or exc}") from exc
    try:
        routes = CustomerRoutes(load_manager_config(manager_config).registry_state_path)
        if action == "add":
            value = routes.add(value)
        elif action == "remove":
            routes.remove(value)
        return {"ok": True, **({"routes": routes.list()} if action == "list"
                               else {"route_id": value, "action": action})}
    except (ValueError, OSError, RuntimeError) as exc:
        raise FleetError(f"refused: {exc}") from exc


def ppu_status(manager_config: Path, alias: str, *, timeout: float = 30.0) -> dict:
    return PPUBootstrap(manager_config, alias, timeout=timeout).status()


def _update_observation(journal, body: dict) -> tuple[dict, int]:
    """Correlate the exact upload/transaction; a newer result cannot stand in.

    Completion is the PPU's own: the transaction is terminal AND the one PPU
    Operation State has settled (BOOTING -> IDLE after a deployment). Only a
    MACed status from the enrolled device is evidence.
    """
    from .programming import EXIT_IN_PROGRESS, EXIT_NOT_PASS, EXIT_PASS, EXIT_UNKNOWN
    pairing = body.get("pairing") if isinstance(body.get("pairing"), dict) else {}
    if pairing.get("authentication") != "PROVEN":
        return dict(journal.data), EXIT_IN_PROGRESS   # unproven read: observe again
    operation = body["bootstrap"].get("operation")
    operation_state = operation.get("operation_state") if isinstance(operation, dict) else None
    record = body["bootstrap"].get("deployment")
    expected = journal.data.get("transaction_id")
    if (isinstance(record, dict) and journal.data.get("upload_id") is not None
            and record.get("upload_id") == journal.data["upload_id"]
            and (expected is None or record.get("transaction_id") == expected)):
        if (journal.data.get("stage") == "activation"
                and record.get("transaction_id") == journal.data.get("admission_transaction_id")):
            journal.save(submission="OUTCOME_UNKNOWN")
            return dict(journal.data), EXIT_UNKNOWN
        journal.save(transaction_id=record.get("transaction_id"), deployment=record,
                     operation_state=operation_state)
        state = record.get("state")
        if state == "admitted":
            journal.save(submission="ADMITTED")
            return dict(journal.data), EXIT_PASS
        if state in ("succeeded", "reconciled"):
            if operation_state == "RECOVERY":
                journal.save(submission="RECOVERY_REQUIRED")
                return dict(journal.data), EXIT_NOT_PASS
            if operation_state not in ("IDLE", "PROGRAMMING"):
                return dict(journal.data), EXIT_IN_PROGRESS   # BOOTING: POST has not passed yet
            if state == "reconciled":
                runtime = body["bootstrap"].get("runtime_deployment")
                if not (isinstance(runtime, dict)
                        and runtime.get("schema") == "plasma.ppu.runtime-deployment-state.v1"
                        and runtime.get("state") == "succeeded" and runtime.get("source") == "api"
                        and runtime.get("api_transaction_id") == record.get("transaction_id")):
                    journal.save(submission="OUTCOME_UNKNOWN")
                    return dict(journal.data), EXIT_UNKNOWN
            journal.save(submission="SUCCEEDED")
            return dict(journal.data), EXIT_PASS
        if state in ("failed", "recovery_required"):
            journal.save(submission=state.upper())
            return dict(journal.data), EXIT_NOT_PASS
        if state in ("queued", "running"):
            journal.save(submission="ACCEPTED")
            return dict(journal.data), EXIT_IN_PROGRESS
    journal.save(submission="OUTCOME_UNKNOWN")
    return dict(journal.data), EXIT_UNKNOWN


def ppu_reconcile(journal_path: Path, *, timeout: float = 30.0,
                  manager_config: Path | None = None) -> tuple[dict, int]:
    from .api import FleetError
    from .programming import Journal
    journal = Journal.load(journal_path, schema=UPDATE_JOURNAL_SCHEMA)
    if (not isinstance(journal.data.get("manager_config"), str)
            or not isinstance(journal.data.get("ppu_alias"), str)
            or journal.data.get("kind") not in {"ppu-runtime", "bundle"}
            or journal.data.get("stage") not in {"upload_create", "chunk", "commit", "deployment", "activation"}):
        raise FleetError("Update journal identity or stage is invalid")
    if manager_config is not None and str(manager_config.resolve()) != journal.data["manager_config"]:
        raise FleetError("reconciliation controller differs from the submission journal")
    body = ppu_status(Path(journal.data["manager_config"]), journal.data["ppu_alias"], timeout=timeout)
    return _update_observation(journal, body)


def ppu_submit(manager_config: Path, alias: str, artifact: Path | None, digest: str,
               journal_path: Path, *, kind: str = "ppu-runtime", timeout: float = 30.0,
               wait_timeout: float = 900.0, no_wait: bool = False,
               source_sha: str | None = None, first_install: dict | None = None,
               admit_only: bool = False, fpga_load: bool = False, force: bool = False,
               sleep=None, clock=None, bootstrap: PPUBootstrap | None = None) -> tuple[dict, int]:
    """Upload once, submit once, observe read-only; no second deployment path.

    ``force``: an explicit Force Deployment of a Runtime Kit, admitted by the
    PPU only from RECOVERY (same engine, same authentication and integrity)."""
    import base64
    import hashlib
    import re
    import stat
    import time
    from .api import FleetError, ManagerRefused, ManagerUnknown, require_id
    from .programming import (Journal, EXIT_IN_PROGRESS, EXIT_NOT_ACCEPTED,
                              EXIT_NOT_PASS, EXIT_PASS, EXIT_UNKNOWN)
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    if not re.fullmatch(r"[0-9a-f]{64}", digest or "") or not 0 < timeout <= 60 \
            or not 0 < wait_timeout <= 1800:
        raise FleetError("bounded timeouts and an exact artifact SHA-256 are required")
    if source_sha is not None and not re.fullmatch(r"[0-9a-f]{40}", source_sha):
        raise FleetError("source SHA must be 40 lowercase hexadecimal characters")
    if kind not in ("ppu-runtime", "bundle") or (kind != "bundle" and (admit_only or fpga_load)):
        raise FleetError("invalid deployment kind or Bundle options")
    if admit_only and fpga_load:
        raise FleetError("admission cannot load an FPGA")
    if force and kind != "ppu-runtime":
        raise FleetError("Force Deployment repairs the Runtime from a Runtime Kit only")
    if artifact is None:
        delivered = os.environ.get("PLASMA_Z2_KIT_ARTIFACT_PATH", "")
        if (kind != "ppu-runtime" or not delivered or not os.path.isabs(delivered)
                or source_sha is None or os.environ.get("PLASMA_Z2_KIT_SOURCE_SHA") != source_sha):
            raise FleetError("trusted Runtime Kit delivery and exact source SHA are required")
        artifact = Path(delivered)
    if first_install and (kind != "ppu-runtime" or set(first_install) != {
            "ppu_id", "facility_id", "display_name"} or not all(first_install.values())):
        raise FleetError("first installation requires all three identity fields")
    try:
        info = artifact.lstat()
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 512 * 1024 * 1024:
            raise FleetError("artifact must be a regular bounded non-empty file")
        stream = artifact.open("rb")
    except OSError as exc:
        raise FleetError("artifact is unreadable") from exc
    with stream:
        actual = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            actual.update(chunk)
        if actual.hexdigest() != digest:
            raise FleetError("artifact SHA-256 mismatch")
        stream.seek(0)
        manager_config = Path(manager_config).resolve()
        ppu = bootstrap or PPUBootstrap(manager_config, alias, timeout=timeout)
        journal = Journal.create(journal_path, {
            "schema": UPDATE_JOURNAL_SCHEMA, "manager_config": str(manager_config),
            "ppu_alias": alias, "force": force,
            "kind": kind, "artifact": {"name": artifact.name, "size": info.st_size, "sha256": digest},
            "source_sha": source_sha, "upload_id": None, "transaction_id": None,
            "submission": "UPLOAD_CREATE_UNKNOWN", "stage": "upload_create", "next_offset": 0,
            "started_monotonic": clock(), "deployment_post_count": 0})
        try:
            created = ppu.post("uploads", {"size": info.st_size, "sha256": digest,
                                           **({"force": True} if force else {})})
            upload_id = require_id((created.get("upload") or {}).get("upload_id"), "upload_id")
            journal.save(upload_id=upload_id, submission="UPLOADING")
            transferred = hashlib.sha256()
            offset = 0
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                transferred.update(chunk)
                payload = {"offset": offset, "data_base64": base64.b64encode(chunk).decode("ascii"),
                           "sha256": hashlib.sha256(chunk).hexdigest()}
                journal.save(stage="chunk", pending_offset=offset, pending_sha256=payload["sha256"])
                for attempt in range(3):
                    try:
                        response = ppu.post("chunks", payload, upload_id=upload_id)
                        break
                    except ManagerUnknown as exc:
                        # The exact last chunk has explicit replay semantics.
                        # Never extend this retry to create, commit or deployment.
                        if attempt == 2 or not exc.retryable_chunk:
                            raise
                        sleep(2.5)
                upload = response.get("upload")
                if (not isinstance(upload, dict) or upload.get("upload_id") != upload_id
                        or upload.get("received_bytes") != offset + len(chunk)):
                    raise ManagerUnknown("chunk receipt identity/offset mismatch")
                offset += len(chunk)
                journal.save(next_offset=offset)
            if transferred.hexdigest() != digest or offset != info.st_size:
                raise ManagerUnknown("artifact changed during upload; commit was not submitted")
            journal.save(stage="commit", submission="COMMIT_UNKNOWN")
            committed = ppu.post("commit", upload_id=upload_id).get("upload")
            if (not isinstance(committed, dict) or committed.get("upload_id") != upload_id
                    or committed.get("state") != "committed" or committed.get("sha256") != digest):
                raise ManagerUnknown("commit receipt identity mismatch")
            payload = ({"upload_id": upload_id, "archive_sha256": digest, **(first_install or {}),
                        **({"force": True} if force else {})} if kind == "ppu-runtime" else
                       {"kind": "bundle", "upload_id": upload_id, "archive_sha256": digest})
            journal.save(stage="deployment", submission="OUTCOME_UNKNOWN", deployment_post_count=1)
            record = ppu.post("deployments", payload).get("deployment")
            if not isinstance(record, dict) or record.get("upload_id") != upload_id:
                raise ManagerUnknown("deployment receipt upload identity mismatch")
            transaction_id = require_id(record.get("transaction_id"), "transaction_id")
            if kind == "bundle":
                result = record.get("result") or {}
                plan = result.get("plan") or {}
                owner = plan.get("owner_authorization") or {}
                if (record.get("state") != "admitted" or result.get("stage") != "package_admission_only"
                        or result.get("install_qualified") is not False or result.get("owner_authorized") is not True
                        or plan.get("kind") != "bundle" or plan.get("execution_permitted") is not False
                        or plan.get("archive_sha256") != digest or owner.get("status") != "OWNER_AUTHORIZED"
                        or owner.get("action") != "bundle.admit" or owner.get("subject_sha256") != digest):
                    raise ManagerUnknown("Bundle admission lacks exact owner authorization/non-execution receipt")
                journal.save(admission_transaction_id=transaction_id, deployment=record)
                if admit_only:
                    journal.save(submission="ADMITTED", elapsed_s=clock()-journal.data["started_monotonic"])
                    return dict(journal.data), EXIT_PASS
                journal.save(stage="activation", deployment_post_count=2)
                record = ppu.post("deployments", {
                    **payload, "admission_transaction_id": transaction_id,
                    "mode": "activate", "fpga_load": fpga_load}).get("deployment")
                if not isinstance(record, dict) or record.get("upload_id") != upload_id:
                    raise ManagerUnknown("Bundle activation receipt upload identity mismatch")
                transaction_id = require_id(record.get("transaction_id"), "transaction_id")
            if record.get("state") not in ("queued", "running"):
                raise ManagerUnknown("deployment was not accepted")
            journal.save(transaction_id=transaction_id, submission="ACCEPTED", deployment=record)
        except ManagerRefused as exc:
            if journal.data.get("stage") != "upload_create":
                journal.save(submission="OUTCOME_UNKNOWN", reason=str(exc))
                return dict(journal.data), EXIT_UNKNOWN
            journal.save(submission="REFUSED", reason=str(exc),
                         **({"message": exc.message} if exc.message else {}))
            return dict(journal.data), EXIT_NOT_ACCEPTED
        except (ManagerUnknown, FleetError, KeyError, TypeError, OSError) as exc:
            journal.save(submission="OUTCOME_UNKNOWN", reason=type(exc).__name__)
            return dict(journal.data), EXIT_UNKNOWN
    if no_wait:
        return dict(journal.data), EXIT_IN_PROGRESS
    deadline = clock() + wait_timeout
    while clock() < deadline:
        try:
            body = ppu.status()
            response, code = _update_observation(journal, body)
            if code in (EXIT_PASS, EXIT_NOT_PASS):
                journal.save(elapsed_s=clock()-journal.data["started_monotonic"])
                return dict(journal.data), code
        except FleetError:
            pass  # Read-only observation may reconnect; it cannot resubmit.
        sleep(2.5)
    journal.save(submission="OUTCOME_UNKNOWN", reason="OBSERVATION_TIMEOUT",
                 elapsed_s=clock()-journal.data["started_monotonic"])
    return dict(journal.data), EXIT_UNKNOWN
