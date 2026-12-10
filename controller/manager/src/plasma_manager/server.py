from __future__ import annotations

import argparse
import importlib
import json
import hmac
import os
import re
import socketserver
from dataclasses import asdict, dataclass, replace
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import RLock, Thread
from typing import Any
from urllib.parse import unquote, urlparse

from .client import PPUHTTPError, PPUTransportError, PPUHttpClient
from .config import ManagerConfig, PPURegistryEntry, load_manager_config
from .fleet import MANAGER_CONTRACT_VERSION, MANAGER_SERVICE_NAME, FleetAggregator
from .network_commissioning import (
    DEFAULT_ROLLBACK_TIMEOUT_S,
    NetworkCommissioningCoordinator,
    NetworkCommissioningError,
    NetworkCommissioningStore,
)
from .observation import FleetObservationStore, FleetSnapshotSource
from .persistence import SQLiteObservationPersistence
from .poller import FleetPoller, InvalidationBroker
from .registry import (
    REGISTRY_LIFECYCLE_COMMISSIONED,
    REGISTRY_LIFECYCLE_DISABLED,
    PPURegistryStore,
    RegistryConflictError,
    RegistryEntryNotFound,
    RegistryMutationDisabled,
    RegistryStateError,
    RegistryValidationError,
)


PS_LOOPBACK_ROUTE_PREFIX = "/api/ppus/"
PS_LOOPBACK_ROUTE_SUFFIX = "/diagnostics/loopback"
MANAGED_PPU_ROUTE_PREFIX = "/api/ppus/"
MANAGED_PPU_ROUTE_MARKER = "/gateway"
# Manager owns the Catalog-only Device Selector (OPF S5 / PR-C2). It is served
# in-process from Catalog data available to this Manager, never relayed to a
# PPU (a Catalog-free PPU answers 503). Absent module/data => explicit 503.
DEVICE_SEARCH_ROUTE = "/api/devices/search"
CATALOG_MANAGEMENT_ROUTE = "/api/catalog/management"
DEVICE_SELECTOR_MODULE = "plasma_web.legacy_device_selector"


def _device_selector() -> Any | None:
    try:
        return importlib.import_module(DEVICE_SELECTOR_MODULE)
    except ImportError:
        return None


def warm_device_selector() -> bool:
    """Best-effort Selector warm-up; never a Manager startup dependency."""
    selector = _device_selector()
    if selector is None:
        print("Manager Device Selector unavailable: Catalog modules are not installed")
        return False
    try:
        counts = selector.warm()
    except Exception as exc:  # Selector must never block fleet management.
        print(f"Manager Device Selector unavailable: {type(exc).__name__}: {exc}")
        return False
    print("Manager Device Selector ready: " + " ".join(f"L{k}={v}" for k, v in counts.items()))
    return True
REGISTRY_ROUTE = "/api/registry"
REGISTRY_ROUTE_PREFIX = "/api/registry/"
NETWORK_COMMISSIONING_SUFFIX = "/network-commissioning"
MAX_MANAGER_REQUEST_BYTES = 24 * 1024 * 1024
MAX_MANAGER_RESPONSE_BYTES = 32 * 1024 * 1024
FORWARDED_REQUEST_HEADERS = frozenset({"authorization", "idempotency-key", "content-type", "accept", "if-match"})
ACTIVE_SITE_STATES = frozenset({"queued", "submitting", "running", "stopping", "erase", "program", "verify", "read"})

_SEGMENT = r"[^/]+"
_MANAGED_GET_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"^/api/health/live$",
        r"^/api/health/ready$",
        r"^/api/node$",
        r"^/api/status$",
        r"^/api/settings/gateway$",
        r"^/api/settings/ppu-network$",
        r"^/api/settings/sites$",
        r"^/api/mock/runtime$",
        r"^/api/engineering/targets$",
        rf"^/api/jobs/{_SEGMENT}/files/{_SEGMENT}$",
        rf"^/api/jobs/{_SEGMENT}/receipt$",
        rf"^/api/engineering/targets/{_SEGMENT}/{_SEGMENT}/api/status$",
        rf"^/api/engineering/targets/{_SEGMENT}/{_SEGMENT}/api/jobs/{_SEGMENT}/files/{_SEGMENT}$",
    )
)
_MANAGED_POST_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"^/api/settings/gateway$",
        r"^/api/settings/ppu-network$",
        r"^/api/settings/sites/activation$",
        r"^/api/settings/sites/[1-9][0-9]*$",
        r"^/api/mock/runtime$",
        r"^/api/engineering/diagnostics/loopback$",
        r"^/api/engineering/diagnostics/openocd-control-plane$",
        # The PPU no longer runs Batches (U10) and admits a Programming Job
        # only under a Manager Batch Resource Reservation (U7): no /api/batches
        # and no direct Job, Job cancel, Engineering session or Programming
        # Asset route is relayed. Programming starts only at /api/programming/batches.
    )
)


# Derived from M1: two 45 s request attempts + 30 s margin; 512 MiB
# at 2.69 s/chunk fits 1800 s. Observation timeout never releases ownership.
UPDATE_UPLOAD_IDLE_S = 120.0
UPDATE_UPLOAD_MAX_S = 1800.0
UPDATE_DEPLOY_OBSERVE_S = 900.0


@dataclass
class UpdateLease:
    size: int
    sha256: str
    started: float
    progress: float
    phase: str = "CREATING"
    upload_id: str | None = None
    next_offset: int = 0
    last_offset: int | None = None
    last_sha256: str | None = None
    transaction_id: str | None = None
    submitted: float | None = None


def runtime_update_completion(record: dict) -> str:
    """The complete Update includes Bootstrap's correlated restart/readiness."""
    tx, result, restart = record.get("transaction_id"), record.get("result"), record.get("bootstrap_restart")
    receipt = result.get("coordinator_receipt") if isinstance(result, dict) else None
    if (not isinstance(result, dict) or result.get("result") != "PASS"
            or not isinstance(restart, dict) or not isinstance(receipt, dict)
            or restart.get("api_transaction_id") != tx
            or restart.get("coordinator_transaction_id") != receipt.get("coordinator_transaction_id")
            or restart.get("release_id") != result.get("kit_release_id")):
        return "OUTCOME_UNKNOWN"
    if restart.get("state") in {"not_required", "restarted"}:
        return "COMPLETED"
    return "DEPLOYING" if restart.get("state") == "scheduled" else "RECOVERY_REQUIRED"


class PPUOperationGate:
    """One gate for managed writes, launches and complete Update ownership.

    Upload ownership is process-local. After Manager restart the PPU's durable
    deployment record still fences activation; ownerless chunks are refused.
    """

    def __init__(self, *, clock=time.monotonic) -> None:
        self._lock = RLock()
        self._clock = clock
        self._managed_writes: dict[str, int] = {}
        self._platform_launching: set[str] = set()
        self._updates: dict[str, UpdateLease] = {}

    def update_owner(self, alias: str) -> UpdateLease | None:
        with self._lock:
            owner = self._updates.get(alias)
            if owner is None:
                return None
            now = self._clock()
            if alias not in self._platform_launching:
                if owner.phase in {"CREATING", "UPLOADING", "COMMITTING", "COMMITTED"}:
                    if now - owner.progress >= UPDATE_UPLOAD_IDLE_S or now - owner.started >= UPDATE_UPLOAD_MAX_S:
                        owner.phase = "ABORTING"
                elif owner.phase == "DEPLOYING" and owner.submitted is not None:
                    if now - owner.submitted >= UPDATE_DEPLOY_OBSERVE_S:
                        owner.phase = "OUTCOME_UNKNOWN"
            return replace(owner)

    def try_begin_update(self, alias: str, size: int, sha256: str) -> bool:
        with self._lock:
            if (alias in self._updates or alias in self._platform_launching
                    or self._managed_writes.get(alias, 0)):
                return False
            now = self._clock()
            self._updates[alias] = UpdateLease(size, sha256, now, now)
            self._platform_launching.add(alias)
            return True

    def change_update(self, alias: str, **changes) -> None:
        with self._lock:
            owner = self._updates[alias]
            for key, value in changes.items():
                setattr(owner, key, value)

    def update_progress(self, alias: str, *, offset: int, size: int, sha256: str, replayed: bool = False) -> None:
        with self._lock:
            owner = self._updates[alias]
            # Only a MACed receipt for the exact next range extends progress.
            if offset == owner.next_offset:
                owner.next_offset += size
                owner.last_offset, owner.last_sha256 = offset, sha256
                if not replayed:
                    owner.progress = self._clock()

    def release_update(self, alias: str) -> None:
        with self._lock:
            self._updates.pop(alias, None)

    def observe_update(self, alias: str, record: dict | None) -> None:
        """Consume only a paired-device MACed deployment record."""
        with self._lock:
            owner = self._updates.get(alias)
            if owner is None or alias in self._platform_launching:
                return
            if owner.submitted is None:
                # Never release an expired upload while the device is unknown
                # or has an unresolved mutation, even if we never submitted one.
                if owner.phase in {"ABORTING", "OUTCOME_UNKNOWN"}:
                    if record is None or record.get("state") in {"succeeded", "failed", "admitted", "reconciled"}:
                        self._updates.pop(alias)
                return
            if (not isinstance(record, dict) or record.get("upload_id") != owner.upload_id
                    or (owner.transaction_id is not None
                        and record.get("transaction_id") != owner.transaction_id)):
                owner.phase = "OUTCOME_UNKNOWN"
                return
            tx = record.get("transaction_id")
            if not isinstance(tx, str) or not re.fullmatch(r"[0-9a-f]{32}", tx):
                owner.phase = "OUTCOME_UNKNOWN"
                return
            owner.transaction_id = tx
            state, result = record.get("state"), record.get("result")
            if state == "succeeded":
                current = record.get("runtime_deployment")
                old_receipt = result.get("coordinator_receipt") if isinstance(result, dict) else None
                # A later verified local maintenance transaction supersedes
                # this terminal API result as the active release. Release only
                # the process-local lease; retain the historical API record.
                if (isinstance(current, dict)
                        and current.get("schema") == "plasma.ppu.runtime-deployment-state.v1"
                        and current.get("state") == "succeeded" and current.get("source") == "local"
                        and current.get("api_transaction_id") is None
                        and isinstance(current.get("coordinator_transaction_id"), str)
                        and isinstance(old_receipt, dict)
                        and old_receipt.get("api_transaction_id") == tx
                        and isinstance(old_receipt.get("coordinator_transaction_id"), str)
                        and bool(old_receipt["coordinator_transaction_id"])
                        and old_receipt.get("coordinator_transaction_id") != current["coordinator_transaction_id"]
                        and result.get("result") == "PASS"
                        and isinstance(result.get("kit_release_id"), str)
                        and isinstance(result.get("install_evidence"), dict)
                        and result["install_evidence"].get("result") == "PASS"
                        and result["install_evidence"].get("release_id") == result["kit_release_id"]):
                    self._updates.pop(alias)
                    return
                completion = runtime_update_completion(record)
                if completion == "COMPLETED":
                    self._updates.pop(alias)
                else:
                    owner.phase = completion
            elif state in {"failed", "reconciled"}:
                # Bootstrap reports failed only after unchanged preinstall or
                # an exact verify_failed/rolled_back Coordinator receipt.
                self._updates.pop(alias)
            elif state == "recovery_required":
                owner.phase = "RECOVERY_REQUIRED"
            elif state not in {"queued", "running"}:
                owner.phase = "OUTCOME_UNKNOWN"

    def try_begin_managed_write(self, alias: str) -> bool:
        with self._lock:
            if alias in self._platform_launching or alias in self._updates:
                return False
            self._managed_writes[alias] = self._managed_writes.get(alias, 0) + 1
            return True

    def end_managed_write(self, alias: str) -> None:
        with self._lock:
            count = self._managed_writes.get(alias, 0)
            if count <= 1:
                self._managed_writes.pop(alias, None)
            else:
                self._managed_writes[alias] = count - 1

    def try_begin_platform_launch(self, alias: str, *, owner_upload_id: str | None = None,
                                  recovery: bool = False) -> bool:
        with self._lock:
            owner = self._updates.get(alias)
            if owner is not None:
                matching = owner_upload_id is not None and owner.upload_id == owner_upload_id
                recovering = recovery and owner.phase in {"RECOVERY_REQUIRED", "OUTCOME_UNKNOWN"}
                if not (matching or recovering):
                    return False
            if alias in self._platform_launching or self._managed_writes.get(alias, 0) > 0:
                return False
            self._platform_launching.add(alias)
            return True

    def end_platform_launch(self, alias: str) -> None:
        with self._lock:
            self._platform_launching.discard(alias)

    def platform_launching(self, alias: str) -> bool:
        with self._lock:
            return alias in self._platform_launching or alias in self._updates

class PlasmaManagerHTTPServer(ThreadingHTTPServer):
    """Threaded Manager HTTP server whose bind path never depends on DNS."""

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


class ManagerRequest:
    """Shared Manager request policy, independent of the HTTP socket transport."""
    aggregator: FleetAggregator | None = None
    poller: FleetPoller | None = None
    config: ManagerConfig | None = None
    registry_store: PPURegistryStore | None = None
    network_commissioning: NetworkCommissioningCoordinator | None = None
    operation_gate: PPUOperationGate = PPUOperationGate()

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        self._raw_response(
            status,
            {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"},
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        )

    def _raw_response(self, status: int, headers: dict[str, str], body: bytes) -> None:
        raise NotImplementedError("Manager HTTP transport must implement response emission")

    def _aggregator(self) -> FleetAggregator:
        if self.aggregator is None:
            raise RuntimeError("Plasma Manager aggregator is not configured")
        return self.aggregator

    def _poller(self) -> FleetPoller:
        if self.poller is None:
            raise RuntimeError("Plasma Manager fleet poller is not configured")
        return self.poller

    def _config(self) -> ManagerConfig:
        if self.config is None:
            raise RuntimeError("Plasma Manager configuration is not configured")
        return self.config

    def _ppu_client(self, alias: str, endpoint: str) -> PPUHttpClient:
        """PPU Gateway client; the Bootstrap-enabled Manager attaches the
        enrolled controller write signer (LOM-P2A-2 G13)."""
        return PPUHttpClient(endpoint, self._config().request_timeout_s)

    def _ppu_write_error(self, exc: Exception) -> bool:
        """Map a controller-signing failure to a response; False = not handled."""
        return False

    def _operation_gate(self) -> PPUOperationGate:
        return type(self).operation_gate

    def _refresh_platform_owner(self, alias: str) -> None:
        """Bootstrap-enabled Manager observes expired/terminal Update owners."""

    def _platform_write_block(self, alias: str) -> tuple[str, str] | None:
        """Subclass hook for durable Platform-deployment admission state."""
        return None

    def _network_commissioning(self) -> NetworkCommissioningCoordinator:
        if self.network_commissioning is None:
            raise NetworkCommissioningError(
                "Manager network commissioning is unavailable",
                code="network_commissioning_unavailable",
                http_status=503,
            )
        return self.network_commissioning

    def _read_raw_body(self) -> bytes:
        raw_length = self.headers.get("Content-Length")
        try:
            content_length = int(raw_length or "0")
        except ValueError as exc:
            raise ValueError("invalid Content-Length") from exc
        if content_length <= 0 or content_length > MAX_MANAGER_REQUEST_BYTES:
            raise ValueError("request body size is invalid")
        return self.rfile.read(content_length)

    def _read_json_object(self) -> dict[str, Any]:
        try:
            payload = json.loads(self._read_raw_body())
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("request body must be valid JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("request JSON must be an object")
        return payload

    def _registry_entries(self) -> tuple[PPURegistryEntry, ...]:
        if self.registry_store is not None:
            return self.registry_store.entries()
        return self._config().ppus

    def _resolve_ppu_alias(self, alias: str) -> PPURegistryEntry | None:
        matches = [entry for entry in self._registry_entries() if entry.alias == alias]
        return matches[0] if len(matches) == 1 else None

    def _registry_lifecycle(self, alias: str) -> str:
        if self.registry_store is None:
            return REGISTRY_LIFECYCLE_COMMISSIONED
        record = self.registry_store.record_by_alias(alias)
        return record.lifecycle if record is not None else "missing"

    def _registry_snapshot(self) -> dict[str, Any]:
        if self.registry_store is None:
            return self._aggregator().registry_snapshot()
        snapshot = self.registry_store.snapshot()
        return {
            "ok": True,
            "service": MANAGER_SERVICE_NAME,
            "contract_version": MANAGER_CONTRACT_VERSION,
            **snapshot,
        }

    @staticmethod
    def _valid_alias(encoded: str) -> str | None:
        if not encoded or "/" in encoded:
            return None
        alias = unquote(encoded)
        if not alias or alias in {".", ".."} or "/" in alias or "\\" in alias:
            return None
        return alias

    @classmethod
    def _parse_registry_alias(cls, path: str) -> str | None:
        if not path.startswith(REGISTRY_ROUTE_PREFIX):
            return None
        encoded = path[len(REGISTRY_ROUTE_PREFIX) :]
        if not encoded or "/" in encoded:
            return None
        return cls._valid_alias(encoded)

    @classmethod
    def _parse_network_commissioning_alias(cls, path: str) -> str | None:
        if not path.startswith(REGISTRY_ROUTE_PREFIX) or not path.endswith(NETWORK_COMMISSIONING_SUFFIX):
            return None
        encoded = path[len(REGISTRY_ROUTE_PREFIX) : -len(NETWORK_COMMISSIONING_SUFFIX)]
        if not encoded or "/" in encoded:
            return None
        return cls._valid_alias(encoded)

    @classmethod
    def _parse_ps_loopback_alias(cls, path: str) -> str | None:
        if not path.startswith(PS_LOOPBACK_ROUTE_PREFIX) or not path.endswith(PS_LOOPBACK_ROUTE_SUFFIX):
            return None
        encoded = path[len(PS_LOOPBACK_ROUTE_PREFIX) : -len(PS_LOOPBACK_ROUTE_SUFFIX)]
        return cls._valid_alias(encoded)

    @classmethod
    def _parse_managed_ppu_route(cls, path: str) -> tuple[str, str] | None:
        if not path.startswith(MANAGED_PPU_ROUTE_PREFIX):
            return None
        remainder = path[len(MANAGED_PPU_ROUTE_PREFIX) :]
        encoded_alias, separator, after_alias = remainder.partition("/")
        if not separator:
            return None
        alias = cls._valid_alias(encoded_alias)
        if alias is None:
            return None
        marker = MANAGED_PPU_ROUTE_MARKER.lstrip("/")
        if after_alias == marker or not after_alias.startswith(f"{marker}/"):
            return None
        target_path = "/" + after_alias[len(marker) + 1 :]
        if not target_path.startswith("/api/") and target_path != "/api":
            return None
        return alias, target_path

    @staticmethod
    def _managed_route_allowed(method: str, target_path: str) -> bool:
        patterns = _MANAGED_GET_PATTERNS if method == "GET" else _MANAGED_POST_PATTERNS if method == "POST" else ()
        return any(pattern.fullmatch(target_path) for pattern in patterns)

    def _fleet_item_for_alias(self, alias: str) -> dict[str, Any] | None:
        try:
            snapshot = self._poller().snapshot()
        except RuntimeError:
            return None
        ppus = snapshot.get("ppus")
        if not isinstance(ppus, list):
            return None
        matches = [item for item in ppus if isinstance(item, dict) and item.get("alias") == alias]
        return matches[0] if len(matches) == 1 else None

    def _alias_has_active_execution(self, alias: str) -> bool:
        item = self._fleet_item_for_alias(alias)
        if item is None:
            return False
        sites = item.get("sites")
        if not isinstance(sites, list):
            return False
        for site in sites:
            if not isinstance(site, dict):
                continue
            state = str(site.get("state", "")).strip().lower()
            if state in ACTIVE_SITE_STATES or site.get("current_job_id"):
                return True
        return False

    def _alias_is_trusted_for_enable(self, alias: str) -> bool:
        item = self._fleet_item_for_alias(alias)
        if item is None:
            return False
        observation = item.get("observation")
        return (
            item.get("gateway_live") is True
            and item.get("execution_ready") is True
            and item.get("contract_compatible") is True
            and item.get("identity_conflict") is False
            and isinstance(item.get("ppu"), dict)
            and isinstance(item.get("sites"), list)
            and not item.get("errors")
            and (not isinstance(observation, dict) or observation.get("state") == "current")
        )

    def _registry_error(self, exc: Exception) -> None:
        if isinstance(exc, RegistryMutationDisabled):
            status = HTTPStatus.SERVICE_UNAVAILABLE
            code = "registry_mutation_disabled"
        elif isinstance(exc, RegistryConflictError):
            status = HTTPStatus.CONFLICT
            code = "registry_conflict"
        elif isinstance(exc, RegistryEntryNotFound):
            status = HTTPStatus.NOT_FOUND
            code = "ppu_not_found"
        elif isinstance(exc, RegistryValidationError):
            status = HTTPStatus.BAD_REQUEST
            code = "invalid_registry_request"
        elif isinstance(exc, RegistryStateError):
            status = HTTPStatus.INTERNAL_SERVER_ERROR
            code = "registry_state_error"
        else:
            raise exc
        self._json(status, {"ok": False, "error": {"code": code, "message": str(exc)}})

    def _handle_registry_add(self) -> None:
        if self.registry_store is None:
            self._registry_error(RegistryMutationDisabled("Manager runtime PPU registry is unavailable"))
            return
        try:
            body = self._read_json_object()
            unexpected = set(body) - {"alias", "endpoint"}
            if unexpected:
                raise RegistryValidationError(f"unsupported registry fields: {', '.join(sorted(unexpected))}")
            record = self.registry_store.add(alias=body.get("alias"), endpoint=body.get("endpoint"))
        except (ValueError, RegistryStateError) as exc:
            if isinstance(exc, RegistryStateError):
                self._registry_error(exc)
            else:
                self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": "invalid_request", "message": str(exc)}})
            return
        self._json(
            HTTPStatus.CREATED,
            {"ok": True, "entry": record.as_dict(), "registry": self._registry_snapshot()},
        )

    def _handle_registry_lifecycle(self, alias: str) -> None:
        self._refresh_platform_owner(alias)
        gate = self._operation_gate()
        if not gate.try_begin_managed_write(alias):
            self._json(
                HTTPStatus.CONFLICT,
                {
                    "ok": False,
                    "error": {
                        "code": "ppu_platform_maintenance_starting",
                        "message": "Platform maintenance is starting; Registration changes are temporarily blocked",
                    },
                },
            )
            return
        try:
            blocked = self._platform_write_block(alias)
            if blocked is not None:
                code, message = blocked
                self._json(
                    HTTPStatus.CONFLICT,
                    {"ok": False, "error": {"code": code, "message": message}},
                )
                return
            self._handle_registry_lifecycle_unlocked(alias)
        finally:
            gate.end_managed_write(alias)

    def _handle_registry_lifecycle_unlocked(self, alias: str) -> None:
        if self.registry_store is None:
            self._registry_error(RegistryMutationDisabled("Manager runtime PPU registry is unavailable"))
            return
        try:
            body = self._read_json_object()
        except ValueError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": "invalid_request", "message": str(exc)}})
            return
        if set(body) != {"lifecycle"}:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": {"code": "invalid_request", "message": "registry lifecycle request requires only lifecycle"}},
            )
            return
        lifecycle = body.get("lifecycle")
        if lifecycle == REGISTRY_LIFECYCLE_COMMISSIONED and not self._alias_is_trusted_for_enable(alias):
            self._json(
                HTTPStatus.CONFLICT,
                {
                    "ok": False,
                    "error": {
                        "code": "ppu_validation_incomplete",
                        "message": "PPU must have a current trusted identity/topology observation before Validate & Enable",
                    },
                },
            )
            return
        if lifecycle == REGISTRY_LIFECYCLE_DISABLED and self._alias_has_active_execution(alias):
            self._json(
                HTTPStatus.CONFLICT,
                {"ok": False, "error": {"code": "ppu_busy", "message": "active PPU Jobs must finish or be cancelled before disabling this PPU"}},
            )
            return
        try:
            record = self.registry_store.set_lifecycle(alias, lifecycle)
        except RegistryStateError as exc:
            self._registry_error(exc)
            return
        self._json(HTTPStatus.OK, {"ok": True, "entry": record.as_dict(), "registry": self._registry_snapshot()})

    def _handle_registry_remove(self, alias: str) -> None:
        self._refresh_platform_owner(alias)
        gate = self._operation_gate()
        if not gate.try_begin_managed_write(alias):
            self._json(
                HTTPStatus.CONFLICT,
                {
                    "ok": False,
                    "error": {
                        "code": "ppu_platform_maintenance_starting",
                        "message": "Platform maintenance is starting; PPU removal are temporarily blocked",
                    },
                },
            )
            return
        try:
            blocked = self._platform_write_block(alias)
            if blocked is not None:
                code, message = blocked
                self._json(
                    HTTPStatus.CONFLICT,
                    {"ok": False, "error": {"code": code, "message": message}},
                )
                return
            self._handle_registry_remove_unlocked(alias)
        finally:
            gate.end_managed_write(alias)

    def _handle_registry_remove_unlocked(self, alias: str) -> None:
        if self.registry_store is None:
            self._registry_error(RegistryMutationDisabled("Manager runtime PPU registry is unavailable"))
            return
        if self._alias_has_active_execution(alias):
            self._json(
                HTTPStatus.CONFLICT,
                {"ok": False, "error": {"code": "ppu_busy", "message": "active PPU Jobs must finish or be cancelled before removing this PPU"}},
            )
            return
        try:
            removed = self.registry_store.remove(alias)
        except RegistryStateError as exc:
            self._registry_error(exc)
            return
        self._json(HTTPStatus.OK, {"ok": True, "removed": removed.as_dict(), "registry": self._registry_snapshot()})

    def _handle_network_commissioning_get(self, alias: str) -> None:
        try:
            record = self._network_commissioning().get(alias)
        except NetworkCommissioningError as exc:
            self._json(exc.http_status, {"ok": False, "error": {"code": exc.code, "message": exc.message}})
            return
        if record is None:
            self._json(
                HTTPStatus.NOT_FOUND,
                {"ok": False, "error": {"code": "network_commissioning_not_found", "message": "No network commissioning transaction exists for this PPU"}},
            )
            return
        self._json(HTTPStatus.OK, {"ok": True, "commissioning": record.as_dict()})

    def _handle_network_commissioning_post(self, alias: str) -> None:
        if self.registry_store is None or self._registry_lifecycle(alias) != REGISTRY_LIFECYCLE_COMMISSIONED:
            self._handle_network_commissioning_post_unlocked(alias)
            return
        self._refresh_platform_owner(alias)
        gate = self._operation_gate()
        if not gate.try_begin_managed_write(alias):
            self._json(
                HTTPStatus.CONFLICT,
                {
                    "ok": False,
                    "error": {
                        "code": "ppu_platform_maintenance_starting",
                        "message": "Platform maintenance is starting; network commissioning is temporarily blocked",
                    },
                },
            )
            return
        try:
            blocked = self._platform_write_block(alias)
            if blocked is not None:
                code, message = blocked
                self._json(
                    HTTPStatus.CONFLICT,
                    {"ok": False, "error": {"code": code, "message": message}},
                )
                return
            self._handle_network_commissioning_post_unlocked(alias)
        finally:
            gate.end_managed_write(alias)

    def _handle_network_commissioning_post_unlocked(self, alias: str) -> None:
        if self.registry_store is None:
            self._registry_error(RegistryMutationDisabled("Manager runtime PPU registry is unavailable"))
            return
        if self._registry_lifecycle(alias) != REGISTRY_LIFECYCLE_COMMISSIONED:
            self._json(
                HTTPStatus.CONFLICT,
                {"ok": False, "error": {"code": "ppu_not_enabled", "message": "PPU must complete Validate & Enable before network commissioning"}},
            )
            return
        if self._alias_has_active_execution(alias):
            self._json(
                HTTPStatus.CONFLICT,
                {"ok": False, "error": {"code": "ppu_busy", "message": "active PPU Jobs must finish or be cancelled before network commissioning"}},
            )
            return
        if not self._alias_is_trusted_for_enable(alias):
            self._json(
                HTTPStatus.CONFLICT,
                {"ok": False, "error": {"code": "ppu_validation_incomplete", "message": "A current trusted PPU identity/topology observation is required before network commissioning"}},
            )
            return
        try:
            body = self._read_json_object()
        except ValueError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": "invalid_request", "message": str(exc)}})
            return
        if set(body) - {"desired", "rollback_timeout_s"} or "desired" not in body:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": {"code": "invalid_network_commissioning_request", "message": "commissioning request accepts only desired and optional rollback_timeout_s"}},
            )
            return
        request_key = self.headers.get("Idempotency-Key", "")
        authorization = self.headers.get("Authorization")
        try:
            record = self._network_commissioning().start(
                alias,
                body.get("desired"),
                rollback_timeout_s=body.get("rollback_timeout_s", DEFAULT_ROLLBACK_TIMEOUT_S),
                request_key=request_key,
                authorization=authorization,
            )
        except NetworkCommissioningError as exc:
            payload: dict[str, Any] = {
                "ok": False,
                "error": {"code": exc.code, "message": exc.message},
            }
            if exc.record is not None:
                payload["commissioning"] = exc.record.as_dict()
            self._json(exc.http_status, payload)
            return
        self._json(
            HTTPStatus.OK,
            {
                "ok": True,
                "commissioning": record.as_dict(),
                "registry": self._registry_snapshot(),
            },
        )

    @staticmethod
    def _log_ps_loopback_relay(
        *,
        alias: str,
        body: dict[str, Any],
        result: str,
        http_status: int,
        manager_rtt_ms: float | None = None,
    ) -> None:
        event: dict[str, Any] = {
            "event": "manager_ps_loopback_relay",
            "ppu_alias": alias,
            "test_id": body.get("test_id"),
            "sequence": body.get("sequence"),
            "result": result,
            "http_status": int(http_status),
        }
        if manager_rtt_ms is not None:
            event["manager_rtt_ms"] = manager_rtt_ms
        print(json.dumps(event, ensure_ascii=False, sort_keys=True), flush=True)

    @staticmethod
    def _log_managed_relay(*, alias: str, method: str, target_path: str, result: str, http_status: int) -> None:
        print(
            json.dumps(
                {
                    "event": "manager_managed_ppu_relay",
                    "ppu_alias": alias,
                    "method": method,
                    "path": target_path,
                    "result": result,
                    "http_status": int(http_status),
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            flush=True,
        )

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == CATALOG_MANAGEMENT_ROUTE or parsed.path.startswith(CATALOG_MANAGEMENT_ROUTE + "/"):
            self._handle_catalog_management(parsed.path, parsed.query)
            return
        if parsed.path == "/api/health/live":
            self._json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "service": MANAGER_SERVICE_NAME,
                    "contract_version": MANAGER_CONTRACT_VERSION,
                    "manager": "alive",
                },
            )
            return
        if parsed.path == REGISTRY_ROUTE:
            self._json(HTTPStatus.OK, self._registry_snapshot())
            return
        commissioning_alias = self._parse_network_commissioning_alias(parsed.path)
        if commissioning_alias is not None:
            self._handle_network_commissioning_get(commissioning_alias)
            return
        if parsed.path == "/api/fleet":
            self._json(HTTPStatus.OK, self._poller().snapshot())
            return
        if parsed.path == DEVICE_SEARCH_ROUTE:
            self._handle_device_search(parsed.query)
            return
        managed = self._parse_managed_ppu_route(parsed.path)
        if managed is not None:
            alias, target_path = managed
            self._relay_managed_ppu_request(alias, target_path, parsed.query)
            return
        self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": {"message": "not found"}})

    def _handle_device_search(self, raw_query: str) -> None:
        selector = _device_selector()
        if selector is None:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "ok": False,
                    "error": {
                        "error_type": "DEVICE_SELECTOR_UNAVAILABLE",
                        "message": "Device Selector Catalog modules are not installed on this Manager",
                        "recoverable": True,
                    },
                },
            )
            return
        try:
            status, payload = selector.search_response(raw_query)
        except Exception as exc:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                selector.unavailable_payload(f"Device Selector failed: {type(exc).__name__}: {exc}"),
            )
            return
        self._json(status, payload)

    def _handle_catalog_management(self, path: str, raw_query: str = "") -> None:
        from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository
        from plasma_web.device_catalog import DeviceCatalogIntegrityError
        from plasma_web.catalog_sqlite_selector import resolve_catalog_icpn, search_official_management
        from urllib.parse import parse_qs

        configured = os.environ.get("PLASMA_CATALOG_SQLITE_DB", "")
        if not configured:
            self._json(503, {"ok": False, "error": {"message": "SQLite Catalog is not configured"}})
            return
        write = self.command != "GET"
        if write:
            expected = os.environ.get("PLASMA_CATALOG_PUBLISH_TOKEN", "")
            provided = self.headers.get("X-Plasma-Catalog-Publisher", "")
            if not expected or not hmac.compare_digest(expected, provided):
                self._json(403, {"ok": False, "error": {"message": "trusted Catalog publisher required"}})
                return
        repo = CatalogSqliteShadowRepository(Path(configured))
        action = path.removeprefix(CATALOG_MANAGEMENT_ROUTE).strip("/")
        try:
            repo.is_product_database()
            # Official publication, source Evidence and revision activation are
            # Research Publisher operations; the Product Manager never performs them.
            if write and action in ("stage", "validate-official", "evidence", "publish", "rollback"):
                self._json(403, {"ok": False, "error": {"message": "official Catalog changes require the trusted engineering Publisher"}})
                return
            body = self._read_json_object() if write else {}
            actor = "control-station-publisher"
            if self.command == "GET" and action == "":
                result = {"local": repo.local_records(), "linked_profiles": repo.linked_customer_profiles(),
                          "history": repo.history(), "engineering_publication_available": False}
            elif self.command == "GET" and action == "official":
                params = parse_qs(raw_query)
                vendor, icpn = params.get("vendor", [""])[0], params.get("icpn", [""])[0]
                match = resolve_catalog_icpn(configured, vendor, icpn)
                if match is None:
                    raise DeviceCatalogIntegrityError("official exact ICPN not found")
                revision, record, qualification = match
                result = {"record": asdict(record), "qualification": qualification, "revision": revision}
            elif self.command == "GET" and action == "search":
                query = parse_qs(raw_query).get("q", [""])[0].strip().casefold()
                if len(query) < 2 or len(query) > 128:
                    raise DeviceCatalogIntegrityError("search requires 2-128 characters")
                result = search_official_management(configured, query)
            elif self.command == "GET" and action == "export":
                snapshot = repo.read_active()
                result = {"local": repo.local_records(), "official": [{"record": asdict(record), "qualification": snapshot.qualifications.get((record.vendor.casefold(), record.identifier.casefold()))} for record in snapshot.catalog.records]}
            elif self.command == "GET" and action == "diff":
                revision = parse_qs(raw_query).get("revision", [""])[0]
                result = {"changes": repo.diff_revision(revision)}
            elif self.command == "POST" and action in ("validate", "local"):
                entries = body.get("entries")
                if not isinstance(entries, list):
                    raise DeviceCatalogIntegrityError("entries must be an array")
                result = {"changes": repo.save_local_records(entries, actor=actor, dry_run=action == "validate")}
            elif self.command == "POST" and action == "link-local-official":
                result = {"link": repo.link_local_to_official(
                    body.get("vendor", ""), body.get("icpn", ""),
                    expected_local_revision=body.get("expected_local_revision"),
                    confirmed_same_ic=body.get("confirmed_same_ic"),
                    actor=actor,
                )}
            elif self.command == "POST" and action == "delete-local":
                repo.delete_local_record(body.get("vendor", ""), body.get("icpn", ""), actor=actor)
                result = {"deleted": True}
            else:
                self._json(404, {"ok": False, "error": {"message": "unknown Catalog management action"}})
                return
            self._json(200, {"ok": True, **result})
        except (DeviceCatalogIntegrityError, ValueError, TypeError, KeyError, OSError) as exc:
            self._json(400, {"ok": False, "error": {"message": str(exc)}})

    def _relay_ps_loopback(self, alias: str) -> None:
        entry = self._resolve_ppu_alias(alias)
        if entry is None:
            self._json(
                HTTPStatus.NOT_FOUND,
                {"ok": False, "error": {"code": "ppu_not_found", "message": "configured PPU alias was not found"}},
            )
            return
        if self._registry_lifecycle(alias) != REGISTRY_LIFECYCLE_COMMISSIONED:
            self._json(
                HTTPStatus.CONFLICT,
                {"ok": False, "error": {"code": "ppu_not_enabled", "message": "PPU must complete Validate & Enable before Manager write operations"}},
            )
            return
        try:
            body = self._read_json_object()
        except ValueError as exc:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": {"code": "invalid_request", "message": str(exc)}},
            )
            return

        if body.get("endpoint") != "ps":
            self._json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": {"code": "unsupported_endpoint", "message": "Manager Phase 0 relays PS loopback only"}},
            )
            return
        timeout_ms = body.get("timeout_ms")
        if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": {"code": "invalid_request", "message": "timeout_ms must be a positive integer"}},
            )
            return

        client = self._ppu_client(alias, entry.endpoint)
        relay_timeout_s = min(max(timeout_ms / 1000.0 + 1.0, self._config().request_timeout_s), 121.0)
        started = time.monotonic()
        try:
            try:
                status, payload = client.ps_loopback(body, timeout_s=relay_timeout_s)
            except (PPUTransportError, PPUHTTPError):
                raise
            except Exception as exc:
                if self._ppu_write_error(exc):
                    return
                raise
        except PPUTransportError:
            manager_rtt_ms = round((time.monotonic() - started) * 1000, 3)
            self._log_ps_loopback_relay(
                alias=alias,
                body=body,
                result="transport_error",
                http_status=HTTPStatus.GATEWAY_TIMEOUT,
                manager_rtt_ms=manager_rtt_ms,
            )
            self._json(
                HTTPStatus.GATEWAY_TIMEOUT,
                {"ok": False, "error": {"code": "ppu_transport_error", "message": "PPU loopback transport failed"}},
            )
            return
        except PPUHTTPError:
            manager_rtt_ms = round((time.monotonic() - started) * 1000, 3)
            self._log_ps_loopback_relay(
                alias=alias,
                body=body,
                result="protocol_error",
                http_status=HTTPStatus.BAD_GATEWAY,
                manager_rtt_ms=manager_rtt_ms,
            )
            self._json(
                HTTPStatus.BAD_GATEWAY,
                {"ok": False, "error": {"code": "ppu_protocol_error", "message": "PPU loopback response was invalid"}},
            )
            return

        manager_rtt_ms = round((time.monotonic() - started) * 1000, 3)
        result = "pass" if status == HTTPStatus.OK and payload.get("ok") is True else "ppu_error"
        self._log_ps_loopback_relay(
            alias=alias,
            body=body,
            result=result,
            http_status=status,
            manager_rtt_ms=manager_rtt_ms,
        )
        if result == "pass":
            payload = dict(payload)
            payload["manager"] = {
                "relay": "pass-through",
                "ppu_alias": alias,
                "manager_rtt_ms": manager_rtt_ms,
            }
        self._json(status, payload)

    def _relay_managed_ppu_request(self, alias: str, target_path: str, query: str) -> None:
        if self.command != "POST":
            self._relay_managed_ppu_request_unlocked(alias, target_path, query)
            return

        # Perform the cheap static admission checks before taking the operation
        # gate. The unlocked implementation repeats them so there is only one
        # authoritative error contract.
        if not self._managed_route_allowed(self.command, target_path):
            self._relay_managed_ppu_request_unlocked(alias, target_path, query)
            return
        if self._resolve_ppu_alias(alias) is None:
            self._relay_managed_ppu_request_unlocked(alias, target_path, query)
            return
        if self._registry_lifecycle(alias) != REGISTRY_LIFECYCLE_COMMISSIONED:
            self._relay_managed_ppu_request_unlocked(alias, target_path, query)
            return

        self._refresh_platform_owner(alias)
        gate = self._operation_gate()
        if not gate.try_begin_managed_write(alias):
            self._json(
                HTTPStatus.CONFLICT,
                {
                    "ok": False,
                    "error": {
                        "code": "ppu_platform_maintenance_starting",
                        "message": "Platform maintenance is starting; managed PPU writes are temporarily blocked",
                    },
                },
            )
            return
        try:
            blocked = self._platform_write_block(alias)
            if blocked is not None:
                code, message = blocked
                self._json(
                    HTTPStatus.CONFLICT,
                    {"ok": False, "error": {"code": code, "message": message}},
                )
                return
            self._relay_managed_ppu_request_unlocked(alias, target_path, query)
        finally:
            gate.end_managed_write(alias)

    def _relay_managed_ppu_request_unlocked(self, alias: str, target_path: str, query: str) -> None:
        if not self._managed_route_allowed(self.command, target_path):
            self._json(
                HTTPStatus.NOT_FOUND,
                {"ok": False, "error": {"code": "managed_route_not_allowed", "message": "Manager PPU route is not allowlisted"}},
            )
            return
        entry = self._resolve_ppu_alias(alias)
        if entry is None:
            self._json(
                HTTPStatus.NOT_FOUND,
                {"ok": False, "error": {"code": "ppu_not_found", "message": "configured PPU alias was not found"}},
            )
            return
        if self.command == "POST" and self._registry_lifecycle(alias) != REGISTRY_LIFECYCLE_COMMISSIONED:
            self._json(
                HTTPStatus.CONFLICT,
                {"ok": False, "error": {"code": "ppu_not_enabled", "message": "PPU must complete Validate & Enable before Manager write operations"}},
            )
            return

        body: bytes | None = None
        if self.command == "POST":
            try:
                body = self._read_raw_body()
            except ValueError as exc:
                self._json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": {"code": "invalid_request", "message": str(exc)}},
                )
                return

        forwarded_headers = {
            key: value
            for key, value in self.headers.items()
            if key.lower() in FORWARDED_REQUEST_HEADERS
        }
        target = target_path + (f"?{query}" if query else "")
        client = self._ppu_client(alias, entry.endpoint)
        started = time.monotonic()
        try:
            status, response_headers, response_body = client.relay(
                self.command,
                target,
                headers=forwarded_headers,
                body=body,
                timeout_s=max(125.0, self._config().request_timeout_s),
                max_response_bytes=MAX_MANAGER_RESPONSE_BYTES,
            )
        except PPUTransportError:
            self._log_managed_relay(
                alias=alias,
                method=self.command,
                target_path=target_path,
                result="transport_error",
                http_status=HTTPStatus.GATEWAY_TIMEOUT,
            )
            self._json(
                HTTPStatus.GATEWAY_TIMEOUT,
                {"ok": False, "error": {"code": "ppu_transport_error", "message": "PPU transport failed"}},
            )
            return
        except PPUHTTPError:
            self._log_managed_relay(
                alias=alias,
                method=self.command,
                target_path=target_path,
                result="protocol_error",
                http_status=HTTPStatus.BAD_GATEWAY,
            )
            self._json(
                HTTPStatus.BAD_GATEWAY,
                {"ok": False, "error": {"code": "ppu_protocol_error", "message": "PPU response exceeded Manager relay contract"}},
            )
            return
        except Exception as exc:
            if not self._ppu_write_error(exc):
                raise
            self._log_managed_relay(
                alias=alias,
                method=self.command,
                target_path=target_path,
                result="controller_write_refused",
                http_status=HTTPStatus.CONFLICT,
            )
            return

        manager_rtt_ms = round((time.monotonic() - started) * 1000, 3)
        if target_path in {"/api/engineering/diagnostics/loopback", "/api/engineering/diagnostics/openocd-control-plane"} and status == HTTPStatus.OK:
            try:
                payload = json.loads(response_body)
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = None
            if isinstance(payload, dict) and payload.get("ok") is True:
                payload = dict(payload)
                payload["manager"] = {
                    "relay": "pass-through",
                    "ppu_alias": alias,
                    "manager_rtt_ms": manager_rtt_ms,
                }
                response_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                response_headers["Content-Type"] = "application/json; charset=utf-8"

        self._log_managed_relay(
            alias=alias,
            method=self.command,
            target_path=target_path,
            result="pass-through",
            http_status=status,
        )
        self._raw_response(status, response_headers, response_body)

    def _read_only(self) -> None:
        self._json(
            HTTPStatus.METHOD_NOT_ALLOWED,
            {
                "ok": False,
                "error": {"message": "Plasma Manager is read-only outside the explicit runtime registry, network commissioning, and allowlisted Managed PPU routes"},
            },
        )

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path.startswith(CATALOG_MANAGEMENT_ROUTE + "/"):
            self._handle_catalog_management(parsed.path)
            return
        if parsed.path == REGISTRY_ROUTE:
            self._handle_registry_add()
            return
        commissioning_alias = self._parse_network_commissioning_alias(parsed.path)
        if commissioning_alias is not None:
            self._handle_network_commissioning_post(commissioning_alias)
            return
        managed = self._parse_managed_ppu_route(parsed.path)
        if managed is not None:
            alias, target_path = managed
            self._relay_managed_ppu_request(alias, target_path, parsed.query)
            return
        alias = self._parse_ps_loopback_alias(parsed.path)
        if alias is not None:
            self._relay_ps_loopback(alias)
            return
        self._read_only()

    def do_PUT(self) -> None:
        self._read_only()

    def do_PATCH(self) -> None:
        parsed = urlparse(self.path)
        alias = self._parse_registry_alias(parsed.path)
        if alias is not None:
            self._handle_registry_lifecycle(alias)
            return
        self._read_only()

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        alias = self._parse_registry_alias(parsed.path)
        if alias is not None:
            self._handle_registry_remove(alias)
            return
        self._read_only()


class PlasmaManagerHandler(ManagerRequest, BaseHTTPRequestHandler):
    """Legacy socket adapter retained on the draft branch during migration."""

    def log_message(self, format: str, *args: Any) -> None:
        return

    def end_headers(self) -> None:
        # HTTP/1.0: every connection carries exactly one exchange. Say so
        # explicitly, so a pooling client never reuses a closed connection.
        self.send_header("Connection", "close")
        super().end_headers()

    def _raw_response(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        if not any(key.lower() == "cache-control" for key in headers):
            self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _build_observation_store(
    config: ManagerConfig,
    source: FleetSnapshotSource,
) -> FleetObservationStore:
    persistence = (
        SQLiteObservationPersistence(config.observation_db_path)
        if config.observation_db_path is not None
        else None
    )
    return FleetObservationStore(source, persistence=persistence)


def configure_manager_request(config: ManagerConfig, request_type: type[ManagerRequest]) -> FleetPoller:
    """Configure the single Manager owner and its observation lifecycle."""
    registry = PPURegistryStore(config.ppus, config.registry_state_path)
    commissioning_store = NetworkCommissioningStore(
        NetworkCommissioningCoordinator.state_path_for_registry(config.registry_state_path)
    )
    commissioning = NetworkCommissioningCoordinator(
        registry,
        commissioning_store,
        config.request_timeout_s,
    )
    commissioning.recover()
    aggregator = FleetAggregator(config, registry_provider=registry.entries)
    observations = _build_observation_store(config, aggregator)
    poller = FleetPoller(observations, config.poll_interval_s, invalidations=InvalidationBroker())
    request_type.aggregator = aggregator
    request_type.poller = poller
    request_type.config = config
    request_type.registry_store = registry
    request_type.network_commissioning = commissioning
    return poller


def serve_legacy_fixture(config: ManagerConfig) -> None:
    """Test-only historical socket adapter; production uses ASGI."""
    poller = configure_manager_request(config, PlasmaManagerHandler)
    server = PlasmaManagerHTTPServer((config.host, config.port), PlasmaManagerHandler)
    poller.start(prime_cache=False)
    Thread(target=warm_device_selector, name="plasma-device-selector-warm", daemon=True).start()
    print(f"Plasma Manager listening on http://{config.host}:{config.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        poller.stop(timeout_s=max(5.0, config.request_timeout_s * 4 + 1.0))


def legacy_fixture_main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Plasma Manager fleet control plane")
    parser.add_argument(
        "--config",
        type=Path,
        required=True,
        help="Path to an explicit Plasma Manager registry configuration",
    )
    args = parser.parse_args(argv)
    serve_legacy_fixture(load_manager_config(args.config))


def serve(config: ManagerConfig) -> None:
    from .asgi import serve as asgi_serve
    asgi_serve(config)


def main(argv: list[str] | None = None) -> None:
    from .asgi import main as asgi_main
    asgi_main(argv)


if __name__ == "__main__":
    main()
