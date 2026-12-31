from __future__ import annotations

import asyncio
import errno
import json
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple

from plasma_core.config import PlasmaConfig, SiteConfig
from plasma_core.enums import JobState, Operation, SiteState
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.job_logging import (STORAGE_FLOOR_BYTES, STORAGE_WARNING_BYTES, OutputManager,
                                     ReceiptUse, ServerEventLogger, atomic_write_json)
from plasma_core.models import JobRequest, JobResult, iso_now, job_id_timestamp, validate_site_id
from plasma_core.protocol import PROTOCOL_VERSION
from plasma_opf.site_safety import site_safety_class
from plasma_interfaces.base import BaseInterface
from plasma_interfaces.fpga import FPGAInterface
from plasma_interfaces.mock import MockActivityTracker, MockInterface
from plasma_interfaces.openocd import OpenOCDInterface
from plasma_interfaces.package_provider import PackageProviderInterface, TrustedProviderAction
from plasma_opf import bundle_v3, profile_v2

from .execution_router import RoutedProgrammingHandler, SiteExecutionRouter
from .job_manager import JobRegistry, JobRuntime
from .runtime_control import RuntimeQuiesceGate
from .site_worker import SiteWorker
from .time_sync import SystemClock

InterfaceFactory = Callable[[SiteConfig], BaseInterface]
# OFE-1B Job Image source (Gateway-validated, PPU re-verified at admission).
JOB_BINDING_KEYS = frozenset({"job_binding", "job_image_asset"})


def _m0_timing(event: str, **fields: Any) -> None:
    """Optional PPU-side diagnostic, never a safety or Job decision."""
    if os.environ.get("PLASMA_M0_TIMING") != "1":
        return
    try:
        sys.stderr.write("PLASMA_M0 " + json.dumps(
            {"event": event, "pid": os.getpid(),
             "thread_id": threading.get_ident(), "monotonic_ns": time.monotonic_ns(),
             **fields},
            sort_keys=True, separators=(",", ":"),
        ) + "\n")
    except (OSError, TypeError, ValueError):
        pass


@dataclass(slots=True)
class PPUExecutionLease:
    """Active execution ownership for one physical PPU.

    A logical owner may run multiple Site Jobs concurrently. A different owner
    is rejected until every Job currently owned by the lease is terminal.
    """

    owner_kind: str
    owner_id: str
    job_ids: set[str] = field(default_factory=set)

    def snapshot(self) -> dict[str, Any]:
        return {
            "busy": True,
            "owner_kind": self.owner_kind,
            "owner_id": self.owner_id,
            "active_job_count": len(self.job_ids),
            # The local Site Worker (C-3) admits a Runtime Site Job session
            # only for a Job that currently holds this lease.
            "job_ids": sorted(self.job_ids),
        }


def _storage_error(exc: BaseException) -> str:
    """Error type and errno name; ``atomic_write_json`` wraps the ``OSError``."""
    cause = exc if isinstance(exc, OSError) else exc.__cause__ or exc
    code = errno.errorcode.get(getattr(cause, "errno", None) or 0)
    return type(cause).__name__ + (f":{code}" if code else "")


RESERVATION_FILE = "ppu-resource-reservation.json"
RESERVATION_TTL_S = 90
# Retention (#1870): the next round at once, a look for an idle PPU, no round
# after somebody needed the PPU, and the longest wait for a round to end.
RETENTION_NEXT_S = 0.02
RETENTION_RETRY_S = 1.0
RETENTION_PAUSE_S = 5.0
RETENTION_WAIT_S = 3.0
# Added to two intervals before a look at the free space counts as overdue.
STORAGE_LOOK_S = 30.0
#: A verification takes about 2 s. A longer one goes on in the Worker, and the
#: next round reads its outcome from the Worker's status.
SITE_VERIFY_TIMEOUT_S = 10.0
SITE_PROOF_TIMEOUT_S = 1.0  # the Worker's status; within the Manager's 2 s wait for a release
#: U8: a Batch Reservation pins the loaded-image identity the root Site Worker
#: reports from the Root journal (status, image, session, boot and image digest
#: fields); the Runtime user cannot read the journal. Only the journal file's
#: own digest is left out: it is not part of the loaded image's identity.
FPGA_IDENTITY_VOLATILE = frozenset({"journal_sha256"})


#: How long an admission or an ACK waits for the Receipt storage. Below the
#: Controller's 18 s submission limit, so it gets a refusal, not a lost answer.
RECEIPT_WAIT_S = 10.0


class ReceiptScan(NamedTuple):
    task: asyncio.Task[ReceiptUse]
    deadline: float


class _EvidencePage:
    """Terminal evidence for one Status: 16 per Site, 32 and 512 KiB in all."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self.overflow = self._bytes = 0
        self._per_site: dict[int, int] = {}

    def add(self, site_id: int, read: Callable[[], dict[str, Any]]) -> None:
        count = self._per_site.get(site_id, 0)
        if count >= 16 or len(self.items) >= 32:
            self.overflow += 1
            return
        evidence = read()
        size = len(json.dumps(evidence, separators=(",", ":")).encode("utf-8"))
        if self._bytes + size > 512 * 1024:
            self.overflow += 1
            return
        self.items.append(evidence)
        self._bytes += size
        self._per_site[site_id] = count + 1


class SiteManager:
    """Own the Programming Sites local to exactly one physical PPU."""

    def __init__(
        self,
        config: PlasmaConfig,
        interface_factory: InterfaceFactory | None = None,
        mock_tracker: MockActivityTracker | None = None,
        active_asset_set_reader: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        config.validate()
        self.config = config
        self._observe_mock_status = (os.name == "nt" and bool(config.sites)
                                     and all(site.interface == "mock" for site in config.sites))
        self.output = OutputManager(config.server.output_root,
            abnormal_ttl_days=config.server.receipt_abnormal_ttl_days,
            max_receipts=config.server.receipt_max_count,
            max_storage_bytes=config.server.receipt_max_storage_bytes,
            on_diagnostics_error=lambda name, exc: self._storage_event(
                "ppu_job_diagnostics_unreadable", exc, level="WARNING", directory=name),
            on_unrecovered=lambda name, reason: self.server_log.event(
                "WARNING", "ppu_job_state_unrecovered", job_id=name, reason=reason))
        self.server_log = ServerEventLogger(config.server.log_root)
        self._log_limits = {"max_days": config.server.server_log_max_days,
                            "max_bytes": config.server.server_log_max_bytes}
        self.registry = JobRegistry()
        self._active_asset_set_reader = active_asset_set_reader
        # Wired by the trusted PPU PackageActionRuntime, never from a Job or ZIP.
        # OFE-1B: PPU-derived Resource identity of the Active Set (same wiring rule).
        self._active_resource_resolver: Callable[[], dict[str, Any]] | None = None
        self._semaphore = asyncio.Semaphore(config.server.max_concurrent_jobs)
        self._site_configs = {site.id: site for site in config.sites}
        self.interfaces: dict[int, BaseInterface] = {}
        self.provider_interfaces: dict[int, PackageProviderInterface] = {}
        self.execution_routers: dict[int, SiteExecutionRouter] = {}
        self.workers: dict[int, SiteWorker] = {}
        # Jobs of the current Reservation whose own result already proved
        # SAFE_OFF; the Job registry only retains recent terminal Jobs.
        self._safe_off_settled: set[str] = set()
        # The last Job admitted to each Site; the next one waits for its proof.
        self._site_jobs: dict[int, str] = {}
        self._execution_lock = threading.RLock()
        self._receipt_end = asyncio.Lock()  # never held by, or waited for in, STATUS
        self._execution_lease: PPUExecutionLease | None = None
        # The record whose owner writes or deletes the file without the lock.
        # Until that ends _reservation is never None and nobody else writes.
        self._reservation_claim: dict[str, Any] | None = None
        # Admitted under the lease, but refused if its Receipt look finds damage:
        # these have run nothing, so an isolation needs no proof for them.
        self._receipts_unchecked: set[str] = set()
        self._clock_correction = False  # who holds the Runtime quiesce now
        self._runtime_epoch = uuid.uuid4().hex
        # Batch Resource Reservation: one record, guarded by _execution_lock,
        # and a file for the Root FPGA loader while it is ACTIVE. A host with a
        # control socket puts the file beside it (/run on a PPU).
        self.reservation_path = config.server.output_root / RESERVATION_FILE
        self._reservation: dict[str, Any] | None = None
        # Unreadable Receipts that already isolated this PPU (until restart).
        self._isolated_receipts: set[str] = set()
        self._delegated_package_jobs: set[str] = set()
        self._runtime_quiesce = RuntimeQuiesceGate()
        self._retention_ended = threading.Condition(self._execution_lock)
        self._retention_not_before = 0.0
        # OK, LOW, FULL or UNKNOWN, the time of that look, and what the log says.
        self._storage_state, self._storage_seen, self._storage_logged = "UNKNOWN", 0.0, "OK"
        # The state last told, and how often that changed: a number only goes up.
        self._storage_told, self._storage_changes = "UNKNOWN", 0
        self._log_task: asyncio.Task[None] | None = None
        # DPS-01: Bootstrap's published PPU Operation State (None: no Bootstrap
        # authority wired, e.g. an in-process host test Runtime).
        self.operation_state_path: Path | None = None
        self._time_sync = SystemClock()
        # Production Stage C wiring supplies the root Site Worker status.
        self._site_worker_status_reader: Callable[[float], dict[str, Any]] | None = None
        self._site_worker_verifier: Callable[[int, float], Any] | None = None
        self._site_faults: dict[int, str] = {}  # sealed Site -> why it is still sealed
        self._started = False
        self._retention_task: asyncio.Task | None = None

        for site in config.sites:
            if not site.enabled:
                continue
            interface = (
                interface_factory(site)
                if interface_factory
                else self._default_interface(site, mock_tracker)
            )
            self.interfaces[site.id] = interface
            package_interface = None
            if site.interface != "mock":
                package_interface = PackageProviderInterface()
                self.provider_interfaces[site.id] = package_interface
            router = SiteExecutionRouter(site, interface, package_interface)
            self.execution_routers[site.id] = router
            handler = RoutedProgrammingHandler(interface, router)
            self.workers[site.id] = SiteWorker(
                site,
                handler,
                self.output,
                self._semaphore,
                config.server.max_queue_depth_per_site,
            )

    @staticmethod
    def _default_interface(
        site: SiteConfig,
        tracker: MockActivityTracker | None,
    ) -> BaseInterface:
        if site.interface == "mock":
            return MockInterface.from_options(site.mock, tracker=tracker)
        if site.interface == "openocd":
            return OpenOCDInterface(site.openocd)
        if site.interface == "fpga":
            return FPGAInterface(site.id, site.register_base)
        raise PlasmaError(ErrorCode.CONFIG_INVALID, f"unsupported interface: {site.interface}")

    async def start(self) -> list[str]:
        if self._started:
            return []
        self._write_reservation(None)  # of a killed Runtime: its token died with it
        recovered = self.output.recover_incomplete()
        self.output.maintain_receipts()
        for worker in self.workers.values():
            worker.start()
        self._started = True
        self._retention_task = asyncio.create_task(self._maintain_receipts(), name="ppu-receipt-retention")
        self._log_task = asyncio.create_task(self._keep_logs(), name="ppu-log-retention")
        self.server_log.event(
            "INFO",
            "site_manager_started",
            ppu_id=self.config.ppu.id,
            facility_id=self.config.ppu.facility_id,
            enabled_sites=sorted(self.workers),
            recovered_jobs=recovered,
        )
        return recovered

    async def _maintain_receipts(self) -> None:
        while True:
            await asyncio.to_thread(self.verify_sealed_sites)
            try:  # on its own: neither step may stop the other; first at start-up
                await asyncio.to_thread(self.settle_expired_reservation)
            except Exception as exc:  # noqa: BLE001 - still BUSY; the next round retries
                self._storage_event("ppu_resource_reservation_settle_failed", exc)
            await asyncio.sleep(self.config.server.receipt_maintenance_interval_s)
            try:
                async with self._receipt_end:
                    await asyncio.to_thread(self.output.maintain_receipts)
                self.resource_reservation_snapshot()  # isolates on damage just found
            except (OSError, PlasmaError) as exc:
                # A full disk can refuse this line too; maintenance must outlive it.
                with suppress(OSError, PlasmaError):
                    self.server_log.event("ERROR", "receipt_retention_failed", error=str(exc))

    async def _keep_logs(self) -> None:
        """Logs and free space, on their own: they never stop the Receipt task."""
        while True:
            interval = self.config.server.receipt_maintenance_interval_s
            try:  # on its own: a log that cannot be cleaned hides no full disk
                await asyncio.to_thread(self._watch_storage)
            except Exception:  # noqa: BLE001 - only the line is missing; written next time
                pass
            try:
                cleaned = await asyncio.to_thread(self._maintain_logs)
            except Exception as exc:  # noqa: BLE001 - the next round retries
                cleaned = None
                with suppress(OSError, PlasmaError):
                    self.server_log.event("ERROR", "log_retention_failed", error=str(exc))
            # Work waits for an idle PPU: look often, the pause may be short.
            await asyncio.sleep(interval if cleaned is None else min(
                interval, RETENTION_NEXT_S if cleaned else RETENTION_RETRY_S))

    def _maintain_logs(self) -> bool | None:
        """One round, only while every Site is idle. None: nothing to do;
        False: the PPU is busy; True: files left, look again."""
        now = self.output.retention_now()
        paths = (self.server_log.expired(**self._log_limits, now=now)
                 + self.output.expired_evidence_acks(now))
        if not paths:
            return None
        stop = threading.Event()
        try:
            token = self.hold_for_retention(stop.set)["token"]
        except PlasmaError:
            return False
        try:
            for path in paths:
                if stop.is_set():
                    break
                self.server_log.remove(path)
        finally:
            self.release_runtime_quiesce(token)
        return True

    def _watch_storage(self) -> None:
        try:
            free = self.output.free_bytes()
        except OSError:
            free, state = None, "UNKNOWN"
        else:
            state = ("OK" if free is None or free >= STORAGE_WARNING_BYTES
                     else "LOW" if free >= STORAGE_FLOOR_BYTES else "FULL")
        with self._execution_lock:
            self._storage_state, self._storage_seen = state, time.monotonic()
            self._storage_now()
        if state == self._storage_logged:
            return
        self.server_log.event(
            {"OK": "INFO", "LOW": "WARNING", "FULL": "ERROR", "UNKNOWN": "WARNING"}[state],
            "ppu_storage_" + ("recovered" if state == "OK" else state.lower()), ppu_id=self.config.ppu.id,
            free_bytes=free, warning_bytes=STORAGE_WARNING_BYTES, floor_bytes=STORAGE_FLOOR_BYTES,
            new_jobs_refused=state == "FULL")
        self._storage_logged = state

    def _storage_now(self) -> tuple[str, int] | None:
        """The state to tell and its number, which is new after every change, also
        back to an earlier state. The caller holds the execution lock.

        For display: a Job admission measures the disk itself. In memory, so no
        reader waits for the disk; a look that is overdue is UNKNOWN, not OK.
        None where no Site Worker keeps evidence, so that no limit applies."""
        if self.output.evidence_acks is None:
            return None
        overdue = 2 * self.config.server.receipt_maintenance_interval_s + STORAGE_LOOK_S
        state = self._storage_state if time.monotonic() - self._storage_seen < overdue else "UNKNOWN"
        if state != self._storage_told:
            self._storage_told, self._storage_changes = state, self._storage_changes + 1
        return state, self._storage_changes

    def hold_for_retention(self, on_wait: Callable[[], None]) -> dict[str, Any]:
        """The admission gate for ONE short round of retention (#1870).

        Refused while anything runs, is reserved or was asked for a moment ago.
        ``on_wait`` is called when somebody else needs the PPU: the holder ends
        its current step and gives the gate back, and that caller goes on."""
        with self._execution_lock:
            if (self._execution_lease is not None or self._reservation_now() is not None
                    or time.monotonic() < self._retention_not_before
                    or self._operation_state() != "IDLE"):
                raise PlasmaError(ErrorCode.PPU_BUSY, "PPU is not idle", recoverable=True)
            return {**self._runtime_quiesce.acquire_held(on_wait), "ppu_id": self.config.ppu.id,
                    "facility_id": self.config.ppu.facility_id, "active_job_count": 0}

    def end_retention(self) -> None:
        """Production first: called, never on the event loop, by all that needs
        the gate. No new round begins for a while. If the holder does not
        answer in time, the caller meets the gate as before and is refused."""
        with self._execution_lock:
            self._retention_not_before = time.monotonic() + RETENTION_PAUSE_S
            if self._runtime_quiesce.on_wait is not None:
                with suppress(RuntimeError):  # the event loop has ended
                    self._runtime_quiesce.on_wait()
                self._retention_ended.wait_for(
                    lambda: self._runtime_quiesce.on_wait is None, RETENTION_WAIT_S)

    async def shutdown(self) -> None:
        if not self._started:
            return
        if self._retention_task is not None:
            self._retention_task.cancel()
            await asyncio.gather(self._retention_task, return_exceptions=True)
            self._retention_task = None
        if self._log_task is not None:
            self._log_task.cancel()
            await asyncio.gather(self._log_task, return_exceptions=True)
            self._log_task = None
        # STATUS no longer settles: a proven one must not read as interrupted later.
        await asyncio.to_thread(self.settle_expired_reservation)
        for runtime in self.registry.all():
            if not runtime.state.terminal:
                worker = self.workers.get(runtime.request.site_id)
                if worker:
                    worker.cancel(runtime)
        # A Job whose QUEUED write is in flight reaches its Site queue, already
        # cancelled, before that Site stops.
        await asyncio.gather(*(runtime.admission for runtime in self.registry.all()
                               if not runtime.state.terminal and runtime.admission is not None))
        await asyncio.gather(*(worker.stop() for worker in self.workers.values()))
        self._started = False
        self.server_log.event(
            "INFO",
            "site_manager_stopped",
            ppu_id=self.config.ppu.id,
            facility_id=self.config.ppu.facility_id,
        )
        await asyncio.to_thread(self.server_log.flush)

    def _resolve_site(self, site_id: int) -> SiteWorker:
        config = self._site_configs.get(site_id)
        if config is None:
            raise PlasmaError(ErrorCode.SITE_INVALID, f"site does not exist: SITE{site_id}")
        if not config.enabled:
            raise PlasmaError(ErrorCode.SITE_DISABLED, f"site is disabled: SITE{site_id}")
        return self.workers[site_id]

    @staticmethod
    def _validate_execution_owner(value: Any, field_name: str) -> str:
        if not isinstance(value, str) or not value or len(value) > 256:
            raise PlasmaError(
                ErrorCode.INVALID_ARGUMENT,
                f"{field_name} must be a non-empty string of at most 256 characters",
            )
        return value

    @classmethod
    def _execution_owner(cls, request: JobRequest) -> tuple[str, str]:
        explicit_kind = request.metadata.get("execution_owner_kind")
        explicit_id = request.metadata.get("execution_owner_id")
        if (explicit_kind is None) != (explicit_id is None):
            raise PlasmaError(
                ErrorCode.INVALID_ARGUMENT,
                "execution_owner_kind and execution_owner_id must be supplied together",
            )
        if explicit_kind is not None and explicit_id is not None:
            return (
                cls._validate_execution_owner(explicit_kind, "execution_owner_kind"),
                cls._validate_execution_owner(explicit_id, "execution_owner_id"),
            )

        batch_id = request.metadata.get("batch_id")
        if batch_id is not None:
            return "batch", cls._validate_execution_owner(batch_id, "batch_id")

        if request.client_id in {"plasma-web", "plasma-web-engineering"}:
            return "rest_job", cls._validate_execution_owner(request.job_id, "job_id")

        return "client", cls._validate_execution_owner(request.client_id, "client_id")

    def _reserve_execution_job(self, request: JobRequest, *,
                               root_package_action: bool = False) -> tuple[str, str]:
        """Admit one Programming Job under the PPU's ACTIVE Resource Reservation (U7).

        Every Programming Job, Read Memory included and Mock or physical alike,
        must name the current Reservation's token and owner. The only Job
        without one is the root-only Stage C Package Action, whose authority is
        the TrustedProviderAction object of the local root control socket,
        never request metadata; it still cannot enter another owner's
        Reservation.
        """
        owner_kind, owner_id = self._execution_owner(request)
        acquired = False
        conflict: PPUExecutionLease | None = None
        with self._execution_lock:
            reservation = self._reservation_now()
            token = request.metadata.get("resource_reservation_token")
            if reservation is None and (token is not None or not root_package_action):
                raise PlasmaError(
                    ErrorCode.PPU_BUSY,
                    "PPU Resource Reservation expired" if token is not None
                    else "PPU Resource Reservation required",
                    context={"resource_reservation": self._reservation_view(None)})
            if reservation is not None:
                if reservation["state"] != "ACTIVE":
                    raise self._reservation_busy("PPU Resource Reservation is "
                                                 + reservation["state"], reservation)
                if ((owner_kind, owner_id) != ("rest_client", reservation["owner_id"])
                        or token != reservation["token"]):
                    raise PlasmaError(ErrorCode.PPU_BUSY,
                                      "PPU Resource Reservation belongs to another execution")
                reservation["job_ids"].add(request.job_id)
                self._safe_off_settled.discard(request.job_id)
            if self._runtime_quiesce.active():
                raise PlasmaError(
                    ErrorCode.PPU_BUSY,
                    "PPU is quiesced for controlled runtime activation",
                    recoverable=True,
                    context={"runtime_activation": self._runtime_quiesce.snapshot()},
                )
            lease = self._execution_lease
            if lease is not None and (lease.owner_kind, lease.owner_id) != (owner_kind, owner_id):
                conflict = PPUExecutionLease(
                    owner_kind=lease.owner_kind,
                    owner_id=lease.owner_id,
                    job_ids=set(lease.job_ids),
                )
            else:
                self._require_site_released(request.site_id, reservation)
                if lease is None:
                    lease = PPUExecutionLease(owner_kind=owner_kind, owner_id=owner_id)
                    self._execution_lease = lease
                    acquired = True
                lease.job_ids.add(request.job_id)

        if conflict is not None:
            self.server_log.event(
                "WARNING",
                "ppu_execution_lease_conflict",
                ppu_id=self.config.ppu.id,
                facility_id=self.config.ppu.facility_id,
                active_owner_kind=conflict.owner_kind,
                active_owner_id=conflict.owner_id,
                requested_owner_kind=owner_kind,
                requested_owner_id=owner_id,
                requested_job_id=request.job_id,
            )
            raise PlasmaError(
                ErrorCode.PPU_BUSY,
                "PPU is owned by another active execution",
                recoverable=True,
                context={
                    "ppu_id": self.config.ppu.id,
                    "facility_id": self.config.ppu.facility_id,
                    "active_owner_kind": conflict.owner_kind,
                    "active_owner_id": conflict.owner_id,
                    "requested_owner_kind": owner_kind,
                    "requested_owner_id": owner_id,
                },
            )

        if acquired:
            self.server_log.event(
                "INFO",
                "ppu_execution_lease_acquired",
                ppu_id=self.config.ppu.id,
                facility_id=self.config.ppu.facility_id,
                owner_kind=owner_kind,
                owner_id=owner_id,
            )
        return owner_kind, owner_id

    def acquire_runtime_quiesce(self, ttl_s: int) -> dict[str, Any]:
        with self._execution_lock:
            if self._execution_lease is not None or self._reservation_now() is not None:
                raise PlasmaError(
                    ErrorCode.PPU_BUSY,
                    "PPU execution is active; runtime activation cannot quiesce",
                    recoverable=True,
                    context={"execution": (self._execution_lease.snapshot()
                                             if self._execution_lease else None),
                             "resource_reservation": self.resource_reservation_snapshot()},
                )
            lease = self._runtime_quiesce.acquire(ttl_s)
            self.server_log.event(
                "INFO",
                "runtime_activation_quiesced",
                ppu_id=self.config.ppu.id,
                facility_id=self.config.ppu.facility_id,
                ttl_s=ttl_s,
            )
            return {
                **lease,
                "ppu_id": self.config.ppu.id,
                "facility_id": self.config.ppu.facility_id,
            }

    def acquire_asset_set_quiesce(self) -> dict[str, Any]:
        """Held Runtime authority used only via the private Unix control socket.

        The same _execution_lock serializes job reservations against the
        quiesce transition, including queued and cancelling jobs.
        """
        with self._execution_lock:
            if self._execution_lease is not None or self._reservation_now() is not None:
                raise PlasmaError(
                    ErrorCode.PPU_BUSY,
                    "PPU execution active; cannot hold Asset Set activation",
                    recoverable=True,
                    context={"execution": (self._execution_lease.snapshot()
                                             if self._execution_lease else None),
                             "resource_reservation": self.resource_reservation_snapshot()},
                )
            lease = self._runtime_quiesce.acquire_held()
            self.server_log.event(
                "INFO", "asset_set_runtime_quiesced",
                ppu_id=self.config.ppu.id,
                facility_id=self.config.ppu.facility_id,
            )
            return {
                **lease,
                "ppu_id": self.config.ppu.id,
                "facility_id": self.config.ppu.facility_id,
                "active_job_count": 0,
            }

    def release_runtime_quiesce(self, token: str) -> None:
        with self._execution_lock:
            retention = self._runtime_quiesce.on_wait is not None
            self._runtime_quiesce.release(token)
            if retention:  # many short rounds: not one line each
                self._retention_ended.notify_all()
                return
            self.server_log.event(
                "INFO",
                "runtime_activation_quiesce_released",
                ppu_id=self.config.ppu.id,
                facility_id=self.config.ppu.facility_id,
            )

    def runtime_quiesce_snapshot(self) -> dict[str, Any]:
        with self._execution_lock:
            return {
                **self._runtime_quiesce.snapshot(),
                "ppu_id": self.config.ppu.id,
                "facility_id": self.config.ppu.facility_id,
            }

    # -- Batch Resource Reservation ------------------------------------
    # ACTIVE: the Batch owner holds the PPU between its Jobs (Job, B3 quiesce,
    #   Package Action and other owners are refused).
    # ACQUIRING / RELEASING: file work of an acquire or a safe release runs
    #   without the lock. Nothing is admitted; the token is not given yet, or
    #   no longer valid.
    # EXPIRED: TTL passed, or a safe release could not delete the file; the
    #   owner's claim has ended (no new Job, no Check), every exclusion stays
    #   until ``settle_expired_reservation`` succeeds.
    # RECOVERY_REQUIRED: SAFE_OFF of a reserved Job is not proven by this
    #   PPU's own Job results, the reserved identity changed, or Receipts are
    #   unreadable. In memory: a Runtime restart starts without a Reservation,
    #   and the Site Worker refuses each Site it cannot prove safe. Ends when it
    #   proves every Site safe now (``_release_proven_safe``), or by an operator's
    #   ``recover_resource_reservation`` on the local Runtime control socket.
    # Safe release (owner Release, or TTL with nothing active) requires that
    # proof for every reserved Job: TTL and an empty lease are never SAFE_OFF.

    def _recovery_record(self, base: dict[str, Any], reason: str,
                         unproven: list[str] | None = None) -> dict[str, Any]:
        keep = {key: base.get(key) for key in (
            "ppu_id", "owner_id", "asset_set_sha256", "generation", "resource_set_sha256",
            "pinned_fpga_image_id", "observed_fpga_image_id")
            if base.get(key) is not None}
        reserved_epoch = base.get("reserved_epoch") or base.get("epoch")
        if type(reserved_epoch) is str:
            keep["reserved_epoch"] = reserved_epoch
        if unproven is None:
            prior = base.get("unproven_job_ids")
            unproven = [job for job in prior if type(job) is str] if isinstance(prior, list) else []
        return {**keep, "state": "RECOVERY_REQUIRED", "reason": reason[:80],
                "unproven_job_ids": sorted(unproven)[:64],
                "recovery_id": uuid.uuid4().hex, "job_ids": set()}

    def _storage_event(self, event: str, exc: BaseException, *, level: str = "ERROR",
                       **fields: Any) -> None:
        # The same full or failing disk may refuse the log line too.
        with suppress(OSError, PlasmaError):
            self.server_log.event(level, event, ppu_id=self.config.ppu.id,
                                  error=_storage_error(exc), **fields)

    def _isolate(self, record: dict[str, Any]) -> None:
        """Only called under _execution_lock: no new Job from here. In memory
        only: after a restart the Site Worker's seal, or the start-up scan of
        the Receipts, refuses the same work again."""
        self._reservation = record
        self._write_reservation(None)

    def _write_reservation(self, record: dict[str, Any] | None) -> bool:
        """The file exists while a Batch is ACTIVE; the Root FPGA loader reads it."""
        try:
            if record is None:
                self.reservation_path.unlink(missing_ok=True)
            else:
                atomic_write_json(self.reservation_path, {
                    key: (sorted(value) if isinstance(value, set) else value)
                    for key, value in record.items() if key not in ("deadline", "token")})
        except (OSError, PlasmaError) as exc:
            self._storage_event("ppu_resource_reservation_persist_failed", exc)
            return False
        return True

    def _guard_reserved_fpga_identity(self, job_id: str, identity: Any) -> None:
        """U8: one loaded FPGA image for the whole Batch Reservation.

        The Reservation's first Job pins the identity the root Site Worker
        reports; every later Job of that Reservation must report the same one
        before any Site session. A change (e.g. a Root image load between two
        Jobs) isolates the PPU exactly like a changed Resource identity.
        A Job outside a Reservation is not affected.
        """
        observed = ({key: value for key, value in identity.items()
                     if key not in FPGA_IDENTITY_VOLATILE}
                    if isinstance(identity, dict) else None)
        with self._execution_lock:
            record = self._reservation_now()
            if record is None or record["state"] != "ACTIVE" or job_id not in record["job_ids"]:
                return
            pinned = record.get("fpga_identity")
            if pinned is None:
                if (not observed or type(observed.get("image_id")) is not str
                        or not all(type(v) is str and v for v in observed.values())):
                    raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                                      "RESERVED_FPGA_IDENTITY_UNVERIFIABLE")
                record["fpga_identity"] = observed
                return
            if observed == pinned:
                return
            images = {"pinned_fpga_image_id": pinned.get("image_id"),
                      "observed_fpga_image_id": (observed or {}).get("image_id")}
            reservation = self._recovery_record(
                {**record, **{key: value for key, value in images.items() if type(value) is str}},
                "RESERVED_FPGA_IDENTITY_CHANGED",
                sorted(job for job in record["job_ids"] if not self._job_safe_off_proven(job)))
            self._isolate(reservation)
        self.server_log.event("ERROR", "ppu_reserved_fpga_identity_changed",
                              ppu_id=self.config.ppu.id, job_id=job_id,
                              pinned_image_id=pinned.get("image_id"),
                              observed_image_id=(observed or {}).get("image_id"))
        raise self._reservation_busy("reserved FPGA identity changed", reservation)

    def _require_site_released(self, site_id: int, reservation: dict[str, Any] | None) -> None:
        """One Job at a time per Site: only called under _execution_lock.

        The next Job is admitted, never queued, once the previous one ended and
        its own result proves SAFE_OFF. A new Reservation starts clean: the old
        one was released with proof, or an operator recovered it. A Package
        Action has no Reservation; the Site Worker's own seal guards the Site.
        """
        job_id = self._site_jobs.get(site_id)
        lease = self._execution_lease
        active = lease is not None and job_id in lease.job_ids
        if not active and (reservation is None or job_id not in reservation["job_ids"]
                           or self._job_safe_off_proven(job_id)):
            return
        raise PlasmaError(
            ErrorCode.SITE_BUSY,
            f"SITE{site_id} " + ("is executing a Job" if active else
                                 "is blocked: SAFE_OFF of its last Job is not proven"),
            recoverable=active,
            context={"site_id": site_id, "blocking_job_id": job_id,
                     "blocking_reason": "JOB_ACTIVE" if active else "SAFE_OFF_NOT_PROVEN"})

    def _job_safe_off_proven(self, job_id: str) -> bool:
        """This PPU's own terminal Job result proves the Site is safe."""
        if job_id in self._safe_off_settled:
            return True
        try:
            runtime = self.registry.get(job_id)
        except PlasmaError:
            return False
        if not runtime.state.terminal or runtime.result is None:
            return False
        if runtime.attempt == 0 or runtime.hardware_untouched:
            return True  # hardware never touched
        result = runtime.result
        evidence = [item for item in result.details.values() if isinstance(item, dict)]
        if any(item.get("safe_off") is True for item in evidence):
            return True
        context = result.error.context if result.error is not None else {}
        if not isinstance(context, dict) or context.get("outcome_unknown"):
            return False
        worker = context.get("site_worker_result")
        # Identity from this Job's own terminal result, never from the code text.
        operation = getattr(result.operation, "value", result.operation)
        return ((isinstance(worker, dict) and worker.get("safe_off") is True)
                or context.get("safe_off") is True
                or (result.job_id == job_id
                    and site_safety_class(context, job_id=job_id, site_id=result.site_id,
                                          operation=operation) is not None))

    def _reserved_jobs_active(self, record: dict[str, Any]) -> bool:
        lease = self._execution_lease
        return lease is not None and bool(record["job_ids"] & lease.job_ids)

    def settle_expired_reservation(self) -> None:
        """Called by the next Reservation request and the periodic maintenance."""
        with self._execution_lock:
            record = self._reservation_now()
            if (record is None or record["state"] != "EXPIRED"
                    or self._reserved_jobs_active(record)
                    or not self._begin_release(record, "RESERVATION_EXPIRED")):
                record = None
        if record is not None:
            self._finish_release(record, "RESERVATION_EXPIRED")
        self._release_proven_safe()

    def verify_sealed_sites(self) -> None:
        """Have the Site Worker verify each sealed Site while the PPU is at rest.

        The Worker alone judges, counts its attempts and opens the Site. An
        error, a late answer or an older Worker changes nothing here."""
        with self._execution_lock:
            record = self._reservation_now()
            if (self._site_worker_status_reader is None or self._site_worker_verifier is None
                    or self._execution_lease is not None or self._reservation_claim is not None
                    or self._runtime_quiesce.active() and self._runtime_quiesce.on_wait is None
                    or record is not None and record["state"] != "RECOVERY_REQUIRED"):
                return
        faults: dict[int, str] = {}
        try:
            sealed = sorted(self._worker_sites(
                self._site_worker_status_reader(SITE_PROOF_TIMEOUT_S)["sealed_sites"]))
        except Exception:  # noqa: BLE001 - unknown is not "none": keep the last answer
            return
        if sealed:
            self.end_retention()  # it holds the Site locks of the Worker
        for site in sealed:
            try:
                self._site_worker_verifier(site, SITE_VERIFY_TIMEOUT_S)
                code = "SAFE_OFF_VERIFIED"
            except Exception as exc:  # noqa: BLE001 - still sealed
                code = faults[site] = str(getattr(exc, "code", "")) or type(exc).__name__
            if code != self._site_faults.get(site):
                with suppress(OSError, PlasmaError):
                    self.server_log.event(
                        "ERROR" if site in faults else "WARNING", "ppu_site_seal_verified"
                        if site not in faults else "ppu_site_seal_kept",
                        ppu_id=self.config.ppu.id, site_id=site, code=code)
        self._site_faults = faults

    def _release_proven_safe(self) -> bool:
        """End an isolation once the Site Worker proves the hardware safe.

        What a Job reported and whether its Site is safe now are two questions.
        The Worker's durable marker answers the second one, also after a
        restart. Nothing is admitted while the PPU is isolated, so an answer
        asked for after the last lease ended stays true until the record is
        gone; a new isolation has a new ``recovery_id`` and is not ended by it.
        No Job result changes, and nothing is sent again.
        """
        with self._execution_lock:
            record = self._reservation_now()
            if (record is None or record["state"] != "RECOVERY_REQUIRED"
                    or record.get("unreadable_receipts")  # storage, not hardware
                    or self._execution_lease is not None or self._reservation_claim is not None):
                return False
        proof = self._site_worker_proof(SITE_PROOF_TIMEOUT_S)
        if proof is None:
            return False
        try:
            self.recover_resource_reservation(record["recovery_id"], proof=proof)
        except PlasmaError:
            return False  # changed meanwhile, or not durable: still isolated
        return True

    def _begin_release(self, record: dict[str, Any], cause: str) -> bool:
        """Only called under _execution_lock with no reserved Job active: a safe
        release needs SAFE_OFF proof for each. False: isolated for recovery.

        ``cause`` is RELEASE or RESERVATION_EXPIRED; the logged and recorded
        reason states whether the proof held.
        """
        unproven = sorted(job for job in record["job_ids"] if not self._job_safe_off_proven(job))
        if not unproven:
            record["state"] = "RELEASING"
            self._reservation_claim = record
            return True
        reason = cause + "_SAFE_OFF_NOT_PROVEN"
        self._isolate(self._recovery_record(record, reason, unproven))
        self._log_settled(record, reason, unproven)
        return False

    def _finish_release(self, record: dict[str, Any], cause: str) -> dict[str, Any] | None:
        """Delete the file without the lock; only then is the PPU free. A failed
        delete leaves the record EXPIRED: BUSY, and tried again."""
        ended = False
        try:
            ended = self._write_reservation(None)
        finally:
            with self._execution_lock:
                record["state"] = "EXPIRED"
                kept = self._end_claim(record, None if ended else record)
        if kept is None:
            self._log_settled(record, cause + "_SAFE_OFF_PROVEN", [])
        return kept

    def _log_settled(self, record: dict[str, Any], reason: str, unproven: list[str]) -> None:
        self.server_log.event(
            "WARNING" if unproven else "INFO",
            "ppu_resource_reservation_recovery_required" if unproven
            else "ppu_resource_reservation_released",
            ppu_id=self.config.ppu.id, owner_id=record.get("owner_id"), reason=reason,
            unproven_job_count=len(unproven))

    def _isolate_unreadable_receipts(self) -> None:
        """No Job record can be trusted to be kept: no new
        Job until an operator recovers. New damage renews ``recovery_id``, so a
        recovery never accepts damage that came after it was read."""
        self._isolated_receipts |= self.output.unreadable
        record = self._reservation or {}
        recovering = record.get("state") == "RECOVERY_REQUIRED"
        self._isolate({
            **self._recovery_record(
                record, record["reason"] if recovering else "RECEIPT_STORAGE_UNREADABLE",
                None if recovering else [job for job in record.get("job_ids", ())
                                         if job not in self._receipts_unchecked
                                         and not self._job_safe_off_proven(job)]),
            "unreadable_receipts": sorted(self._isolated_receipts)[:64],
            "unreadable_receipt_count": len(self._isolated_receipts)})
        with suppress(OSError, PlasmaError):  # isolated either way
            self.server_log.event("ERROR", "ppu_receipt_storage_unreadable",
                                  ppu_id=self.config.ppu.id, count=len(self._isolated_receipts),
                                  receipts=self._reservation["unreadable_receipts"],
                                  error=self.output.unreadable_error)

    def _reservation_now(self) -> dict[str, Any] | None:
        """Only called under _execution_lock; applies TTL, but settles nothing:
        STATUS must not wait for that file work."""
        if self.output.unreadable - self._isolated_receipts:
            self._isolate_unreadable_receipts()
        record = self._reservation
        if record is None or record["state"] == "RECOVERY_REQUIRED":
            return record
        if record["state"] == "ACTIVE" and time.monotonic() >= record["deadline"]:
            record["state"] = "EXPIRED"
        return record

    def _require_reserved_identity(self, record: dict[str, Any],
                                   identity: dict[str, Any] | None,
                                   admitting: str | None = None) -> None:
        """Only called under _execution_lock, by Binding admission.

        An unverifiable or changed identity under a Reservation is an anomaly:
        isolate, never silently re-open B3. ``admitting`` is the Job being
        refused right now; it never ran, so it needs no SAFE_OFF proof.
        """
        if identity is not None and all(identity[key] == record[key] for key in (
                "asset_set_sha256", "generation", "resource_set_sha256")):
            return
        self._isolate(self._recovery_record(
            record, "RESERVED_RESOURCE_IDENTITY_CHANGED" if identity
            else "RESERVED_RESOURCE_IDENTITY_UNVERIFIABLE",
            sorted(job for job in record["job_ids"]
                   if job != admitting and not self._job_safe_off_proven(job))))
        raise self._reservation_busy("reserved Resource identity changed", self._reservation)

    def _isolate_unverifiable(self, admitting: str) -> None:
        """Reserved content that no longer verifies isolates, as a changed one."""
        with self._execution_lock:
            reservation = self._reservation_now()
            if reservation is not None and reservation["state"] == "ACTIVE":
                self._require_reserved_identity(reservation, None, admitting)

    def _reservation_busy(self, message: str, record: dict[str, Any]) -> PlasmaError:
        return PlasmaError(ErrorCode.PPU_BUSY, message, recoverable=True,
                           context={"resource_reservation": self._reservation_view(record)})

    def _reservation_view(self, record: dict[str, Any] | None) -> dict[str, Any]:
        if record is None:
            return {"state": "NONE", "ppu_id": self.config.ppu.id, "epoch": self._runtime_epoch}
        view = {key: record[key] for key in (
            "state", "ppu_id", "owner_id", "epoch", "asset_set_sha256", "generation",
            "resource_set_sha256", "reason", "recovery_id", "reserved_epoch",
            "pinned_fpga_image_id", "observed_fpga_image_id",
            "unreadable_receipts", "unreadable_receipt_count") if key in record}
        view["epoch"] = self._runtime_epoch
        if isinstance(record.get("fpga_identity"), dict):
            view["fpga_image_id"] = record["fpga_identity"].get("image_id")
        if record["state"] == "RECOVERY_REQUIRED":
            view["unproven_job_ids"] = list(record["unproven_job_ids"])
        elif record["state"] == "ACTIVE":
            view["ttl_remaining_s"] = max(0.0, record["deadline"] - time.monotonic())
        return view

    def resource_reservation(self, action: str, *, owner_id: str, token: str | None = None,
                             expected: dict[str, Any] | None = None) -> dict[str, Any]:
        """PPU authority shared with Job admission and B3 Runtime quiesce."""
        self._validate_execution_owner(owner_id, "owner_id")
        if type(action) is not str or action not in {"acquire", "check", "release"}:
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "invalid reservation action")
        self.settle_expired_reservation()
        if action == "acquire":
            self.end_retention()
        with self._execution_lock:
            current = self._reservation_now()
            if action == "acquire":
                claim = self._claim_reservation(current, owner_id, expected)
            else:
                if (current is None or current["state"] != "ACTIVE"
                        or current["owner_id"] != owner_id
                        or type(token) is not str or token != current["token"]):
                    raise (self._reservation_busy("PPU Resource Reservation is "
                                                  + current["state"], current)
                           if current is not None and current["state"] != "ACTIVE" else
                           PlasmaError(ErrorCode.PPU_BUSY,
                                       "reservation expired or owner/token changed"))
                if action == "check":
                    current["deadline"] = time.monotonic() + RESERVATION_TTL_S
                    return self._reservation_grant(current)
                lease = self._execution_lease
                if lease is not None and lease.job_ids:
                    raise PlasmaError(ErrorCode.PPU_BUSY, "active Jobs prevent reservation release")
                proven = self._begin_release(current, "RELEASE")
                isolated = self._reservation
        if action == "acquire":
            return self._reservation_grant(self._complete_claim(claim, expected))
        if not proven:
            if self._release_proven_safe():
                return {"state": "RELEASED", "ppu_id": self.config.ppu.id,
                        "epoch": self._runtime_epoch}
            raise self._reservation_busy("SAFE_OFF not proven; recovery required", isolated)
        kept = self._finish_release(current, "RELEASE")
        if kept is not None:
            raise self._reservation_busy("PPU Resource Reservation could not be ended", kept)
        return {"state": "RELEASED", "ppu_id": self.config.ppu.id, "epoch": self._runtime_epoch}

    @staticmethod
    def _reservation_grant(record: dict[str, Any]) -> dict[str, Any]:
        return {**{key: record[key] for key in (
            "state", "ppu_id", "owner_id", "token", "epoch", "asset_set_sha256", "generation",
            "resource_set_sha256")}, "ttl_s": RESERVATION_TTL_S}

    def _claim_reservation(self, current: dict[str, Any] | None, owner_id: str,
                           expected: dict[str, Any] | None) -> dict[str, Any]:
        """Only called under _execution_lock: every decision, and the claim."""
        if current is not None:
            raise self._reservation_busy("PPU Resource Reservation is "
                                         + current["state"], current)
        if self._runtime_quiesce.active():
            raise PlasmaError(ErrorCode.PPU_BUSY, "PPU Resource Reservation unavailable")
        # Start Programming = IDLE -> PROGRAMMING, read under this lock.
        # A deployment publishes DEPLOYMENT before it observes this
        # lock, so exactly one of the two is admitted.
        operation_state = self._operation_state()
        if operation_state != "IDLE":
            raise PlasmaError(
                ErrorCode.PPU_BUSY, "PPU operation state is " + operation_state,
                recoverable=True, context={"operation_state": operation_state})
        lease = self._execution_lease
        if lease is not None and (lease.owner_kind, lease.owner_id) != ("rest_client", owner_id):
            raise PlasmaError(ErrorCode.PPU_BUSY, "PPU has another execution owner")
        if type(expected) is not dict or set(expected) != {
            "ppu_id", "asset_set_sha256", "generation", "resource_set_sha256"}:
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "reservation identity is invalid")
        if (type(expected["ppu_id"]) is not str or not expected["ppu_id"]
                or type(expected["generation"]) is not int
                or expected["generation"] < 0
                or any(type(expected[key]) is not str or
                       re.fullmatch(r"[0-9a-f]{64}", expected[key]) is None
                       for key in ("asset_set_sha256", "resource_set_sha256"))):
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "reservation identity is invalid")
        claim = {"state": "ACQUIRING", "ppu_id": self.config.ppu.id, "owner_id": owner_id,
                 "epoch": self._runtime_epoch, "job_ids": set()}
        self._reservation = self._reservation_claim = claim
        self._retention_not_before = 0.0  # from here the Reservation keeps retention out
        return claim

    def _complete_claim(self, claim: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
        """Verify and write without the lock; the token exists only once durable."""
        record = None
        try:
            identity = self._resolve_active_resources()  # full content verification stays PPU-owned
            observed = {"ppu_id": self.config.ppu.id,
                        "asset_set_sha256": identity["asset_set_sha256"],
                        "generation": identity["generation"],
                        "resource_set_sha256": identity["resource_set_sha256"]}
            if observed != expected:
                raise PlasmaError(ErrorCode.PPU_BUSY, "reservation Resource identity changed")
            candidate = {**claim, **observed, "state": "ACTIVE", "token": uuid.uuid4().hex}
            if not self._write_reservation(candidate):
                raise PlasmaError(ErrorCode.PPU_BUSY,
                                  "PPU Resource Reservation could not be made durable")
            record = candidate
        finally:
            with self._execution_lock:
                if record is not None:
                    record["deadline"] = time.monotonic() + RESERVATION_TTL_S
                    self._safe_off_settled.clear()
                current = self._end_claim(claim, record)
        if current is not record:
            raise self._reservation_busy("PPU Resource Reservation is " + current["state"], current)
        return record

    def _end_claim(self, claim: dict[str, Any], after: dict[str, Any] | None) -> dict[str, Any] | None:
        """Only called under _execution_lock, by whoever claimed, when its file
        work has ended. A PPU isolated meanwhile stays so."""
        self._reservation_claim = None
        if self._reservation is claim:
            self._reservation = after
        else:
            self._write_reservation(None)
        return self._reservation

    def _operation_state(self) -> str:
        """Only called under _execution_lock. Absent/unreadable is not IDLE."""
        path = self.operation_state_path
        if path is None:
            return "IDLE"
        try:
            if os.name == "nt":  # share delete: never block the Bootstrap's publication
                from plasma_core.windows_state import open_private
                fd = open_private(path, os.O_RDONLY)
            else:
                fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
            with os.fdopen(fd, encoding="utf-8") as stream:
                record = json.load(stream)
        except (OSError, ValueError):
            return "BOOTING"
        state = record.get("operation_state") if isinstance(record, dict) else None
        return state if state in {"BOOTING", "IDLE", "DEPLOYMENT", "RECOVERY"} else "BOOTING"

    def recover_resource_reservation(self, recovery_id: str, *,
                                     proof: str = "OPERATOR") -> dict[str, Any]:
        """End an isolation: ``proof`` is the Site Worker's, or an operator's
        explicit local recovery (Runtime control socket only, never HTTP).

        Here the PPU only checks that nothing is executing and that the
        recovery_id is the current one, so a stale or blind request cannot
        clear a newer record.
        """
        with self._execution_lock:
            record = self._reservation_now()
            if (record is None or record["state"] != "RECOVERY_REQUIRED"
                    or type(recovery_id) is not str or recovery_id != record["recovery_id"]):
                raise PlasmaError(ErrorCode.INVALID_ARGUMENT,
                                  "no matching Resource Reservation recovery")
            if self._execution_lease is not None or self._reservation_claim is not None:
                raise PlasmaError(ErrorCode.PPU_BUSY, "PPU execution is active; recovery refused")
            if not self._write_reservation(None):  # already gone, unless its removal failed
                raise self._reservation_busy("PPU Resource Reservation could not be ended", record)
            self._reservation = None
        self.server_log.event("WARNING", "ppu_resource_reservation_recovered",
                              ppu_id=self.config.ppu.id, recovery_id=recovery_id,
                              reason=record["reason"], owner_id=record.get("owner_id"),
                              pinned_fpga_image_id=record.get("pinned_fpga_image_id"),
                              observed_fpga_image_id=record.get("observed_fpga_image_id"),
                              proof=proof, unproven_job_ids=record.get("unproven_job_ids", []))
        self.server_log.flush()  # in a thread; this line is the only record of a recovery
        return self.resource_reservation_snapshot()

    def resource_reservation_snapshot(self) -> dict[str, Any]:
        with self._execution_lock:
            return self._reservation_view(self._reservation_now())

    def pre_start_time_sync(self, *, owner_id: str, token: str | None,
                            threshold_ms: int, budget_ms: int,
                            adjust_ms: int) -> dict[str, Any]:
        """Read this PPU's UTC (``adjust_ms`` 0) or move it by a difference.

        A Batch may use only its own Resource Reservation before its first
        Job. The Runtime quiesce, taken in the same locked step as the check
        and held until the clock is set, closes the check-to-adjust race.
        """
        started = time.monotonic()
        self._validate_execution_owner(owner_id, "owner_id")
        if type(threshold_ms) is not int or not 1 <= threshold_ms <= 1000:
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "invalid time sync threshold")
        if type(budget_ms) is not int or not 100 <= budget_ms <= 5000:
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "invalid time sync budget")
        if type(adjust_ms) is not int or 0 < abs(adjust_ms) <= threshold_ms:
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "invalid time sync difference")

        def answer(status: str, warning: str) -> dict[str, Any]:
            return {"status": status, "warning_code": warning,
                    "adjustment_performed": False, "ppu_utc_ms": None}
        self.end_retention()
        with self._execution_lock:
            reservation = self._reservation_now()
            busy = (self._runtime_quiesce.active() or self._execution_lease is not None
                    or any(not job.state.terminal for job in self.registry.all()))
            if reservation is not None:
                busy = busy or (reservation["state"] != "ACTIVE"
                                or reservation["owner_id"] != owner_id
                                or token != reservation["token"]
                                or bool(reservation["job_ids"]))
            elif token is not None:
                busy = True
            quiesce = None if busy else self._runtime_quiesce.acquire_held()["token"]
            self._clock_correction |= not busy
        try:
            if busy or self._site_worker_proof(0.15) is None:
                result = answer("SKIPPED_BUSY", "PPU_BUSY_OR_ROOT_OWNERSHIP_UNVERIFIED")
            elif adjust_ms and self._site_worker_status_reader is None:
                # An all-Mock PPU runs on somebody's host and never sets its clock.
                result = answer("UNSUPPORTED", "MOCK_PPU_KEEPS_HOST_CLOCK")
            elif time.monotonic() - started > budget_ms / 1000:
                result = answer("TIMEOUT", "PPU_TIME_SYNC_BUDGET_SPENT")
            else:
                result = self._time_sync.execute(adjust_ms=adjust_ms)
        finally:
            if quiesce is not None:
                with self._execution_lock:
                    self._runtime_quiesce.release(quiesce)
                    self._clock_correction = False
        self.server_log.event(
            "INFO" if result["warning_code"] is None else "WARNING",
            "pre_start_time_sync", ppu_id=self.config.ppu.id,
            owner_id=owner_id, status=result["status"],
            warning_code=result["warning_code"], adjust_ms=adjust_ms)
        return {"ppu_id": self.config.ppu.id, **result}

    @staticmethod
    def _worker_sites(value: Any) -> set[int]:
        """A Site list of the Worker's status; raises if anything is malformed.
        Checked before the set: True == 1 and 2.0 == 2 would pass as Sites."""
        if type(value) is not list:
            raise TypeError("Site list expected")
        return {validate_site_id(site) for site in value}

    def _site_worker_proof(self, timeout_s: float) -> str | None:
        """Who proves that no Site of this PPU is owned or unverified now;
        None: not proven. A Site that the Worker itself keeps sealed is proven
        in the other sense: it opens for nobody, and the others may go on.

        Root admission records and Site sessions are owned by the separate
        privileged Worker, not inferred from an idle REST queue. It answers only
        the current Runtime process, and clears a Site's durable marker only if
        the hardware was not touched or SAFE_OFF was verified. An unreadable
        Worker, or one that does not serve every Site, is an unverified owner.
        SAFE_OFF says nothing about the target's power or content.
        """
        sites = {site.id: site.interface for site in self._site_configs.values() if site.enabled}
        if any(getattr(self.interfaces[site], "safe_off_fails", False) for site in sites):
            return None  # a Mock Site that simulates a failed SAFE_OFF
        physical = {site for site, interface in sites.items() if interface != "mock"}
        if self._site_worker_status_reader is None:
            return None if physical else "MOCK"
        try:
            worker = self._site_worker_status_reader(timeout_s)
            served = self._worker_sites(worker["supported_sites"]).union(
                *(self._worker_sites(row["supported_sites"])
                  for row in worker.get("provider_adapters", ())))
            sealed = self._worker_sites(worker["sealed_sites"])
            if (worker["sessions"] == [] and sealed <= served
                    # What a killed operation left behind stays with its seal.
                    and self._worker_sites(worker["admission_record_sites"]) <= sealed
                    and "not_ready" in worker and (worker["not_ready"] is None or any(
                        row["driver_abi"] == "plasma_swd:5" and row["not_ready"] is None
                        and physical <= self._worker_sites(row["supported_sites"])
                        for row in worker.get("provider_adapters", ())))
                    and type(worker["epoch"]) is str and worker["epoch"]
                    and physical <= served
                    and all(sites[site] == "openocd" for site in physical)):
                self._site_faults = {site: self._site_faults.get(site, "SITE_SEALED")
                                     for site in sorted(sealed)}
                return "SITE_WORKER:" + worker["epoch"]
        except Exception:  # noqa: BLE001 - unknown Root ownership is busy
            pass
        return None

    def _release_execution_job(self, job_id: str) -> None:
        released: tuple[str, str] | None = None
        with self._execution_lock:
            lease = self._execution_lease
            if lease is None or job_id not in lease.job_ids:
                return
            lease.job_ids.discard(job_id)
            self._delegated_package_jobs.discard(job_id)
            if (self._reservation is not None and job_id in self._reservation["job_ids"]
                    and self._job_safe_off_proven(job_id)):
                self._safe_off_settled.add(job_id)
            if not lease.job_ids:
                released = (lease.owner_kind, lease.owner_id)
                self._execution_lease = None
        if released is not None:
            self.server_log.event(
                "INFO",
                "ppu_execution_lease_released",
                ppu_id=self.config.ppu.id,
                facility_id=self.config.ppu.facility_id,
                owner_kind=released[0],
                owner_id=released[1],
            )

    @contextmanager
    def package_action_scope(self, job_id: str) -> Iterator[dict[str, Any]]:
        """PPU-exclusive Job lease for ONE authorized Package Action.

        The ``execution_scope`` adapter for ``ppu_asset_execution.dispatch``.
        It uses the same execution lock, lease and Runtime quiesce as Site
        programming Jobs: it raises PPU_BUSY instead of yielding while any
        Job or quiesce is active, and while held every other Job, a second
        Package Action and Runtime/Asset Set quiesce are refused. Yields the
        authorized ``job_id`` and all enabled one-based Site IDs; it never
        grants hardware access by itself.
        """
        if not isinstance(job_id, str) or re.fullmatch(r"[0-9a-f]{32}", job_id) is None:
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "package action job_id must be 32 lowercase hex")
        if not self._started:
            raise PlasmaError(ErrorCode.INTERNAL_ERROR, "site manager is not started")
        self.end_retention()
        with self._execution_lock:
            if self._runtime_quiesce.active():
                raise PlasmaError(
                    ErrorCode.PPU_BUSY, "PPU is quiesced for controlled runtime activation",
                    recoverable=True, context={"runtime_activation": self._runtime_quiesce.snapshot()},
                )
            reservation = self._reservation_now()
            if reservation is not None:
                raise self._reservation_busy("PPU Resource Reservation is "
                                             + reservation["state"], reservation)
            if self._execution_lease is not None:
                raise PlasmaError(
                    ErrorCode.PPU_BUSY, "PPU execution is active; Package Action cannot start",
                    recoverable=True, context={"execution": self._execution_lease.snapshot()},
                )
            self._execution_lease = PPUExecutionLease(
                owner_kind="package_action", owner_id=job_id, job_ids={job_id},
            )
        self.server_log.event(
            "INFO", "ppu_execution_lease_acquired",
            ppu_id=self.config.ppu.id, facility_id=self.config.ppu.facility_id,
            owner_kind="package_action", owner_id=job_id,
        )
        try:
            yield {"job_id": job_id, "owner_kind": "package_action",
                   "site_ids": sorted(self.workers)}
        finally:
            self._release_execution_job(job_id)

    @contextmanager
    def programming_package_scope(self, job_id: str, site_id: int) -> Iterator[dict[str, Any]]:
        """Borrow the existing Programming Job lease for a signed Package.

        This is not a second lease or owner: the C-3 Worker sees this
        short-lived delegation only while the exact parent Job remains active.
        """
        with self._execution_lock:
            lease = self._execution_lease
            job = self.registry.get(job_id)
            if (lease is None or lease.owner_kind == "package_action"
                    or job_id not in lease.job_ids
                    or job_id in self._delegated_package_jobs
                    or site_id not in self.workers
                    or job.request.site_id != site_id
                    or not isinstance(job.trusted_provider, TrustedProviderAction)
                    or job.state is not JobState.RUNNING):
                raise PlasmaError(ErrorCode.PPU_BUSY, "PROGRAMMING_PACKAGE_LEASE_DENIED")
            self._delegated_package_jobs.add(job_id)
        try:
            yield {"job_id": job_id, "site_ids": [site_id]}
        finally:
            with self._execution_lock:
                self._delegated_package_jobs.discard(job_id)

    def execution_lease_snapshot(self) -> dict[str, Any]:
        with self._execution_lock:
            lease = self._execution_lease
            if lease is None:
                return {
                    "busy": False,
                    "owner_kind": None,
                    "owner_id": None,
                    "active_job_count": 0,
                }
            # Exactly the Sites with a Job now RUNNING under this lease. A Package
            # Action owns the whole PPU without naming its Site: none is listed.
            return {**lease.snapshot(),
                    "executing_site_ids": sorted({
                        job.request.site_id for job in self.registry.all()
                        if job.request.job_id in lease.job_ids and job.state is JobState.RUNNING}),
                    "delegated_package_job_ids": sorted(self._delegated_package_jobs)}

    def _reader_is_resolver_active_set(self) -> bool:
        """PAL-01 P1: true only when the pinning reader provably IS the
        resolver's own ``read_active`` (same loaded helper, same product
        root), so the resolver's ``active_set`` is the reader's exact output.
        Any other wiring keeps the unchanged reader + resolver path."""
        reader, resolver = self._active_asset_set_reader, self._active_resource_resolver
        return (isinstance(reader, partial) and isinstance(resolver, partial)
                and not reader.keywords and not resolver.keywords
                and len(reader.args) == 1 and reader.args == resolver.args
                and getattr(reader.func, "__name__", None) == "read_active"
                and getattr(resolver.func, "__name__", None) == "read_active_resource_identity"
                and getattr(reader.func, "__globals__", None) is not None
                and getattr(reader.func, "__globals__", None)
                is getattr(resolver.func, "__globals__", ()))

    def _resolve_active_resources(self) -> dict[str, Any]:
        """PPU-derived Resource identity; any resolver failure fails closed."""
        if self._active_resource_resolver is None:
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                              "JOB_RESOURCE_IDENTITY_NOT_WIRED")
        try:
            identity = self._active_resource_resolver()
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                              "JOB_RESOURCE_IDENTITY_UNAVAILABLE:" + str(exc)[:160]) from exc
        try:
            digest = bundle_v3.resource_set_sha256(identity["resource_set"])
        except (bundle_v3.BundleBuildError, KeyError, TypeError) as exc:
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                              "JOB_RESOURCE_IDENTITY_INVALID") from exc
        if (identity.get("state") != "VERIFIED"
                or identity.get("resource_set_sha256") != digest
                or type(identity.get("asset_set_sha256")) is not str
                or type(identity.get("generation")) is not int):
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                              "JOB_RESOURCE_IDENTITY_INVALID")
        return identity

    def _admit_job_binding(self, request: JobRequest, pinned: Any, *,
                           _identity: dict[str, Any] | None = None) -> dict[str, Any]:
        """OFE-1B Job Image admission inside the existing PPU execution lease.

        The PPU re-derives the Resource Set from its own pinned Active Set and
        accepts only the exact Binding of (Resource, Operation, range, Image,
        this PPU, Site, ICPN, Profile). The Manager's Resource claim is only
        compared, never trusted. Execution authority stays with the route.
        """
        meta = request.metadata
        binding, asset = meta.get("job_binding"), meta.get("job_image_asset")
        operations = None
        if request.operation is Operation.PROGRAMMING:
            # The ordered list is part of the Binding identity; it is
            # re-validated here and never taken from anywhere else.
            try:
                operations = bundle_v3.normalize_operations(
                    binding.get("operations") if type(binding) is dict else None)
            except bundle_v3.BundleBuildError as exc:
                raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                                  f"JOB_BINDING_DENIED:{exc}") from exc
            image_operation = bundle_v3.operations_take_image(operations)
        else:
            image_operation = request.operation.value in bundle_v3.IMAGE_OPERATIONS
        if (request.max_retries != 0 or request.image_ref is not None
                or type(binding) is not dict
                or type(meta.get("provider")) is not str
                or type(meta.get("profile")) is not str
                or (image_operation and (type(asset) is not dict or not request.image))
                or (not image_operation and (asset is not None or request.image))):
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED, "JOB_BINDING_NOT_QUALIFIED")
        if type(pinned) is not dict or pinned.get("state") != "ACTIVE":
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED, "JOB_RESOURCE_NOT_ACTIVE")
        try:
            identity = _identity if _identity is not None else self._resolve_active_resources()
        except PlasmaError:
            self._isolate_unverifiable(request.job_id)
            raise
        with self._execution_lock:
            reservation = self._reservation_now()
            if reservation is not None:
                if reservation["state"] == "RECOVERY_REQUIRED":  # isolated since this Job reserved
                    raise self._reservation_busy("PPU Resource Reservation is RECOVERY_REQUIRED",
                                                 reservation)
                self._require_reserved_identity(reservation, identity, request.job_id)
        if (identity["asset_set_sha256"] != pinned.get("asset_set_sha256")
                or identity["generation"] != pinned.get("generation")):
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                              "JOB_RESOURCE_ACTIVE_SET_CHANGED")
        resource = identity["resource_set"]
        kinds = {p["kind"]: p["id"] for p in resource["packages"]}
        if (meta["provider"] != kinds.get("platform-provider")
                or meta["profile"] != kinds.get("programming-profile")):
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED, "JOB_RESOURCE_PACKAGE_MISMATCH")
        if request.target != resource["constraints"]["icpn"]:
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED, "JOB_TARGET_MISMATCH")
        job_range = binding.get("range") if type(binding.get("range")) is dict else {}
        address = None if image_operation else job_range.get("address")
        length = None if image_operation else job_range.get("length")
        try:
            image = (bundle_v3.verify_image_asset(asset, request.image, resource)
                     if image_operation else None)
            binding_sha256 = bundle_v3.verify_job_binding(
                binding, resource, image, ppu_id=self.config.ppu.id,
                site_id=request.site_id, operation=request.operation.value,
                address=address, length=length, operations=operations,
                truncation_approval=binding.get("truncation_approval"))
        except bundle_v3.BundleBuildError as exc:
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                              f"JOB_BINDING_DENIED:{exc}") from exc
        # Programming Profile v2 (Phase 2): the Profile is re-derived from this
        # PPU's own Active Resource Set, the capabilities from the installed
        # Site interface, and the Plan from this verified Binding and Job ID.
        # The Manager's intent is only compared; a mismatch never reaches a Site.
        intent = meta.get("execution_intent")
        if type(intent) is not dict:
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED, "EXECUTION_INTENT_REQUIRED")
        try:
            capabilities = profile_v2.parse_provider_execution_capabilities(
                self._capabilities(request.site_id, kinds["platform-provider"], resource))
            execution = profile_v2.managed_execution_identity(
                resource, capabilities, job_id=request.job_id, job_binding=binding,
                asset_set_sha256=identity["asset_set_sha256"],
                target_finalization=intent.get("target_finalization"))
        except profile_v2.ProfileV2Error as exc:
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                              f"EXECUTION_PLAN_DENIED:{exc.code}") from exc
        for key in ("profile_snapshot_sha256", "provider_capabilities_sha256"):
            if intent.get(key) != execution[key]:
                raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                                  "EXECUTION_INTENT_MISMATCH:" + key.upper())
        if request.operation is Operation.READ:
            sections = request.map_data.get("sections") if isinstance(request.map_data, dict) else None
            if (not isinstance(sections, list) or len(sections) != 1
                    or not isinstance(sections[0], dict)
                    or sections[0].get("address") != binding["range"]["address"]
                    or sections[0].get("length") != binding["range"]["length"]):
                raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED, "JOB_RANGE_MISMATCH")
        return {
            "schema": bundle_v3.JOB_BINDING_SCHEMA,
            "job_binding_sha256": binding_sha256,
            "resource_set_sha256": identity["resource_set_sha256"],
            "image_asset_sha256": binding["image_asset_sha256"],
            "operation": binding["operation"], "range": dict(binding["range"]),
            **({} if operations is None else {"operations": list(operations)}),
            **({} if image is None or image["format"] == "binary" else {
                "image_format": image["format"],
                "truncation_approval": binding.get("truncation_approval")}),
            "ppu_id": binding["ppu_id"], "site_id": binding["site_id"],
            "icpn": binding["icpn"], "profile": binding["profile"],
            "asset_set_sha256": identity["asset_set_sha256"],
            "generation": identity["generation"],
            **({"execution_backend": "neutral-memory"}
               if "memory_base" in resource["constraints"] else {}),
            **execution,
        }

    def active_resources_snapshot(self, site_id: int | None = None, *,
                                  _identity: dict[str, Any] | None = None) -> dict[str, Any]:
        """Read-only PPU-derived Resource identity for the Manager reuse decision."""
        if self._active_resource_resolver is None:
            return {"state": "UNSUPPORTED"}
        try:
            identity = _identity if _identity is not None else self._resolve_active_resources()
        except PlasmaError as exc:
            return {"state": "UNAVAILABLE", "reason": exc.message[:200]}
        resource = identity["resource_set"]
        kinds = {p["kind"]: p["id"] for p in resource["packages"]}
        return {
            "state": "VERIFIED",
            "asset_set_sha256": identity["asset_set_sha256"],
            "generation": identity["generation"],
            "resource_set_sha256": identity["resource_set_sha256"],
            "provider": kinds["platform-provider"], "profile": kinds["programming-profile"],
            "icpn": resource["constraints"]["icpn"],
            "operations": list(resource["constraints"]["operations"]),
            # What the installed interface of this Site can execute, for the
            # Manager's plan; the PPU re-derives it at Job admission.
            **({} if site_id is None else {"execution_capabilities": self._capabilities(
                site_id, kinds["platform-provider"], resource)}),
        }

    def _capabilities(self, site_id: int, provider_id: str,
                      resource: dict[str, Any]) -> dict[str, Any] | None:
        interface = self.interfaces.get(site_id)
        if "memory_base" in resource["constraints"]:
            observe = getattr(interface, "memory_execution_procedures", None)
            procedures = observe(resource, site_id) if callable(observe) else None
        else:
            procedures = getattr(interface, "EXECUTION_PROCEDURES", None)
        try:
            return profile_v2.installed_capabilities(provider_id, procedures).data
        except profile_v2.ProfileV2Error:
            return None

    def enqueue(self, request: JobRequest, *,
                trusted_provider: TrustedProviderAction | None = None,
                scan: ReceiptScan | None = None) -> asyncio.Future[JobResult]:
        """``scan``: the look at the Receipts that the Jobs of one command share."""
        if not self._started:
            raise PlasmaError(ErrorCode.INTERNAL_ERROR, "site manager is not started")
        request.validate()
        if request.operation in {Operation.STATUS, Operation.CANCEL}:
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED, "status/cancel are control operations")
        worker = self._resolve_site(request.site_id)
        site_config = self._site_configs[request.site_id]
        # Trusted root-only Package selection is bound to the exact Programming
        # Job; public metadata cannot impersonate Package Provider authority.
        if trusted_provider is not None:
            if (not isinstance(trusted_provider, TrustedProviderAction)
                    or site_config.interface == "mock"
                    or request.site_id not in self.provider_interfaces
                    or request.job_id != trusted_provider.asset_request.job_id
                    or request.site_id != trusted_provider.route.site_id
                    or request.target != trusted_provider.route.target
                    or request.metadata.get("provider") != trusted_provider.route.provider_package
                    or request.metadata.get("profile") != trusted_provider.route.profile_package
                    or request.operation.value != trusted_provider.route.operation
                    or request.max_retries != 0):
                raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED, "PROVIDER_JOB_NOT_AUTHORIZED")
        elif request.metadata.get("provider") is not None:
            interface = self.interfaces[request.site_id]
            # Provider and Profile are part of a Job Binding's own identity, so
            # an interface that admits Bindings may carry them -- the Binding is
            # still re-verified under the Job lease before anything executes.
            admits_binding = (getattr(interface, "CONSUMES_JOB_BINDING", False)
                              and bool(JOB_BINDING_KEYS.intersection(request.metadata)))
            if not admits_binding:
                raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                                  "PROVIDER_JOB_NOT_AUTHORIZED")
        if request.target is None and site_config.interface != "mock":
            # IC selection is a Job input, not persistent Site configuration.
            raise PlasmaError(
                ErrorCode.INVALID_ARGUMENT,
                "target (exact ICPN) is required for a real-hardware Job",
                context={"site_id": request.site_id},
            )

        enqueue_started = (time.monotonic()
                           if os.environ.get("PLASMA_M0_TIMING") == "1" else None)
        if trusted_provider is None and job_id_timestamp(request.job_id) is None:
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT,
                              "job_id must be canonical job-YYYYMMDD-HHMMSS-xxxxxxxx",
                              context={"job_id_admission": "NON_CANONICAL"})
        # A Job runs only under the ACTIVE Reservation's token, which no earlier
        # Batch or Runtime shares. Within that Reservation its own list of Job
        # IDs outlives the Receipt, so an acknowledged Job cannot run again.
        with self._execution_lock:
            reserved = request.job_id in (self._reservation or {}).get("job_ids", ())
        if reserved or self.output.holds_receipt(request.job_id):
            raise self._duplicate_job(request.job_id)
        reserve = self._receipt_reserve(request)
        # Reserve before reading Active identity or resolving a hardware route.
        # The same lease excludes activation/FPGA reload through every queued
        # Job, retry and cancellation cleanup, across the whole PPU.
        runtime = self.registry.create(request)
        self._receipts_unchecked.add(request.job_id)
        # Observation only: per-step admission durations (ms) for this Job.
        timing: dict[str, float] = {}
        clock = time.monotonic()

        def lap(name: str) -> None:
            nonlocal clock
            now = time.monotonic()
            timing[name + "_ms"] = round((now - clock) * 1000.0, 1)
            clock = now

        try:
            owner_kind, owner_id = self._reserve_execution_job(
                request, root_package_action=trusted_provider is not None)
            lap("reserve")
        except Exception:
            self._refuse_admission(request.job_id)
            raise
        # The Job owns its Site from here, before the checks let anything else run.
        self._site_jobs[request.site_id] = request.job_id
        runtime.release_lease = partial(self._release_execution_job, request.job_id)

        def verify(request: JobRequest) -> tuple[JobRequest, dict[str, Any], dict[str, Any] | None]:
            """Bundle content, Binding and route, in a thread: under this Job's
            lease no activation or FPGA reload can change what it reads."""
            binding = None
            binding_selected = bool(JOB_BINDING_KEYS.intersection(request.metadata))
            # PAL-01 P1: a Binding Job's one Resource derivation already fully
            # verified the Active Set under this lease; pin that same record.
            # Any failure falls back to the unchanged two reads and errors.
            identity = None
            if binding_selected and self._reader_is_resolver_active_set():
                try:
                    identity = self._resolve_active_resources()
                except Exception:
                    identity = None
                if type(identity.get("active_set") if identity else None) is not dict:
                    identity = None
            # Pin the trusted Active Set when the Runtime composition provides it.
            try:
                pinned = deepcopy(identity["active_set"]) if identity else deepcopy(
                    self._active_asset_set_reader()) if self._active_asset_set_reader else {
                    "state": "EMPTY", "asset_set_sha256": None, "ready": False,
                }
            except (OSError, ValueError, RuntimeError):
                if binding_selected:
                    self._isolate_unverifiable(request.job_id)
                raise
            lap("active_set")
            bundle_keys = {
                "bundle_asset_set_sha256", "bundle_asset_package_id",
                "bundle_asset_sha256",
            }
            selected = bundle_keys.intersection(request.metadata)
            if selected:
                raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                                  "JOB_IMAGE_SOURCE_NOT_EXCLUSIVE")
            if binding_selected:
                binding = self._admit_job_binding(request, pinned, _identity=identity)
                lap("job_binding")
            request = self.execution_routers[request.site_id].admit(
                request, trusted_provider=trusted_provider)
            lap("route_admit")
            if trusted_provider is not None:
                if (pinned.get("state") != "ACTIVE"
                        or pinned.get("asset_set_sha256") != trusted_provider.route.asset_set_sha256):
                    raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED, "PROVIDER_ACTIVE_SET_MISMATCH")
            return request, pinned, binding

        async def admit() -> None:
            """Checked, durable QUEUED, then the Site queue; a failure runs nothing."""
            try:
                use = await self._admit_receipt(request.job_id, reserve, scan)
                lap("receipts")
                runtime.request, runtime.active_asset_set, runtime.job_binding = (
                    await asyncio.to_thread(verify, request))
                if runtime.job_binding is not None:
                    runtime.fpga_identity_guard = partial(
                        self._guard_reserved_fpga_identity, request.job_id)
                runtime.trusted_provider = trusted_provider
                await self.output.write_state_off_loop(
                    request.job_id, worker._state_payload(runtime))
                use.names.add(request.job_id)  # the next Job of this command counts it
                lap("write_state")
                runtime.admission_timing_ms = timing
                self.server_log.event(
                    "INFO", "job_queued", ppu_id=self.config.ppu.id,
                    facility_id=self.config.ppu.facility_id, job_id=request.job_id,
                    site_id=request.site_id, operation=request.operation.value,
                    execution_owner_kind=owner_kind, execution_owner_id=owner_id,
                    admission_timing_ms=timing)
                worker.enqueue(runtime)
            except Exception as exc:  # noqa: BLE001 - the submitter gets the refusal
                self._refuse_admission(request.job_id)
                if not runtime.future.done():
                    runtime.future.set_exception(exc)
                return
            if enqueue_started is not None:
                _m0_timing("ppu_enqueue", job_id=request.job_id,
                           site_id=request.site_id,
                           duration_ms=round((time.monotonic() - enqueue_started) * 1000, 3),
                           admission_timing_ms=timing)

        # A task of its own: a submitter that goes away does not undo the write.
        runtime.admission = asyncio.create_task(admit(), name=f"{request.job_id}-admission")
        return runtime.future

    @staticmethod
    def _duplicate_job(job_id: str) -> PlasmaError:
        return PlasmaError(ErrorCode.DUPLICATE_JOB, f"persisted Job already exists: {job_id}")

    def scan_receipts(self) -> ReceiptScan:
        """One look at every open Receipt, off the event loop, for all Jobs of
        one command. It only reads, so it neither waits for an ACK nor delays one."""
        task = asyncio.create_task(asyncio.to_thread(self.output.measure_receipts),
                                   name="ppu-receipt-scan")
        # Its waiters may all have given up; the next look sees the error anew.
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        return ReceiptScan(task, time.monotonic() + RECEIPT_WAIT_S)

    def _receipt_reserve(self, request: JobRequest) -> int:
        """Reserve bounded state/result frames and read-output headroom for every
        already admitted lane before allowing another Job across admission."""
        pending = [runtime.request for runtime in self.registry.all() if not runtime.state.terminal]
        return sum(self.config.server.max_map_bytes * 2 + (
            self.config.server.max_binary_bytes if item.operation is Operation.READ else 0)
            for item in [*pending, request])

    async def refused_by_receipts(self, request: JobRequest, scan: ReceiptScan | None) -> None:
        """For a Job that the Reservation or its Site refused: a full or damaged
        Receipt store is the reason to report first, so raise that instead."""
        await self._admit_receipt(request.job_id, self._receipt_reserve(request), scan)

    async def _admit_receipt(self, job_id: str, reserve: int,
                             scan: ReceiptScan | None) -> ReceiptUse:
        """Room for this Job, and no Receipt that cannot be read. Bounded: a
        storage that does not answer refuses the Job, and nothing has run."""
        limit = time.monotonic() + RECEIPT_WAIT_S
        scan = scan or self.scan_receipts()
        use = await self._receipts_answer(scan.task, min(limit, scan.deadline))

        async def settle() -> None:
            if await asyncio.to_thread(self.output.has_record, job_id):
                raise self._duplicate_job(job_id)
            if use.full(admission=True, required_bytes=reserve) or use.disk_full(reserve):
                # Never refused on an old look: look again and make room.
                async with self._receipt_end:
                    await asyncio.to_thread(self.output.maintain_receipts, admission=True,
                                            required_bytes=reserve)
        await self._receipts_answer(asyncio.create_task(settle()), limit)
        with self._execution_lock:
            record = self._reservation_now()  # isolates on damage just found
            self._receipts_unchecked.discard(job_id)
            if record is not None and record["state"] != "ACTIVE":
                raise self._reservation_busy(
                    "PPU Resource Reservation is " + record["state"], record)
        return use

    @staticmethod
    async def _receipts_answer(task: asyncio.Task[Any], deadline: float) -> Any:
        await asyncio.wait({task}, timeout=max(0.0, deadline - time.monotonic()))
        if not task.done():
            task.add_done_callback(lambda done: done.cancelled() or done.exception())
            raise PlasmaError(ErrorCode.PPU_BUSY, "PPU Receipt storage did not answer in time",
                              recoverable=True, context={"receipt_storage_timeout": True})
        return task.result()

    def _refuse_admission(self, job_id: str) -> None:
        """Refused before the Site queue: the Job never ran and holds nothing."""
        self.registry.discard(job_id)
        with self._execution_lock:
            self._receipts_unchecked.discard(job_id)
            # The Site's previous Job had already released it.
            for site_id in [site for site, owner in self._site_jobs.items() if owner == job_id]:
                del self._site_jobs[site_id]
            if self._reservation is not None:
                self._reservation["job_ids"].discard(job_id)
        self._release_execution_job(job_id)

    async def acknowledge_evidence(self, ppu_id: str, site_id: int, job_id: str,
                                   **ack: Any) -> str:
        # One at a time, and never during a scan that removes ended Receipts.
        # Only the wait has a limit; an ACK that began is always finished.
        try:
            await asyncio.wait_for(self._receipt_end.acquire(), RECEIPT_WAIT_S)
        except TimeoutError:
            raise PlasmaError(ErrorCode.PPU_BUSY, "PPU Receipt storage did not answer in time",
                              recoverable=True, context={"receipt_storage_timeout": True}) from None
        try:
            verdict = await self.output.acknowledge_off_loop(ppu_id, site_id, job_id, **ack)
        finally:
            self._receipt_end.release()
        with suppress(PlasmaError):  # no longer resident: only the Receipt counted
            self.registry.get(job_id).evidence_acknowledged = True
        return verdict

    async def submit(self, request: JobRequest) -> JobResult:
        return await self.enqueue(request)

    def cancel(self, job_id: str) -> dict[str, Any]:
        runtime = self.registry.get(job_id)
        worker = self._resolve_site(runtime.request.site_id)
        already_terminal = runtime.state.terminal or runtime.outcome_decided
        worker.cancel(runtime)
        runtime.updated_at = iso_now()
        self.registry.changes += 1
        self.server_log.event(
            "INFO",
            "job_cancel_requested",
            ppu_id=self.config.ppu.id,
            facility_id=self.config.ppu.facility_id,
            job_id=job_id,
            site_id=runtime.request.site_id,
            already_terminal=already_terminal,
        )
        return {
            "job_id": job_id,
            "accepted": not already_terminal,
            "state": runtime.state.value,
            "cancel_requested": runtime.cancel_requested,
        }

    def admission_snapshot(self) -> dict[str, Any]:
        """One observation of the admission authorities, all held in memory."""
        with self._execution_lock:
            return {"resource_reservation": self.resource_reservation_snapshot(),
                    "execution": self.execution_lease_snapshot(),
                    "runtime_activation": self.runtime_quiesce_snapshot()}

    def ppu_snapshot(self) -> dict[str, Any]:
        ppu = self.config.ppu
        # An idle Job lease is not an idle PPU while a Batch owns the Reservation.
        with self._execution_lock:
            observed = self.admission_snapshot()
            reservation, execution, activation = (observed[key] for key in (
                "resource_reservation", "execution", "runtime_activation"))
            operation, jobs = self._operation_state(), self.registry.all()
            if operation == "IDLE" and reservation["state"] == "RECOVERY_REQUIRED":
                operation = "RECOVERY"
            elif operation == "IDLE" and (
                    reservation["state"] != "NONE" or execution["busy"]
                    or activation.get("active") is not False
                    or any(not job.state.terminal for job in jobs)
                    # A finished Job releases its lease before its Site is idle.
                    or any(worker.state is not SiteState.IDLE for worker in self.workers.values())):
                operation = "BUSY"
            if self._clock_correction:
                # BUSY, but no maintenance: the Batch's own Jobs wait for it.
                activation = {**activation, "active": False}
            storage = self._storage_now()
            # Never repeats: new after every Job, cancel request, Runtime start and
            # change of the storage state.
            revision = f"{self._runtime_epoch}:{self.registry.changes}"
            if storage is not None:
                revision += f":{storage[1]}"
        return {
            # Observation only: admission reads its own authorities.
            "operation_state": operation,
            "revision": revision,
            **({} if storage is None else {"storage_state": storage[0]}),
            "ppu_id": ppu.id,
            "facility_id": ppu.facility_id,
            "model": ppu.model,
            "display_name": ppu.display_name,
            "site_count": self.config.site_count,
            "enabled_site_count": self.config.enabled_site_count,
            "execution": execution,
            "resource_reservation": reservation,
            # Sites the Site Worker keeps sealed, with its exact reason.
            "sealed_sites": {str(site): code for site, code in self._site_faults.items()},
            "runtime_activation": activation,
            "capabilities": {
                "max_supported_sites": self.config.server.max_supported_sites,
                "operations": [
                    Operation.ERASE.value,
                    Operation.PROGRAM.value,
                    Operation.VERIFY.value,
                    Operation.READ.value,
                ],
            },
        }

    def _latest_job_summary(self, site_id: int) -> dict[str, Any] | None:
        """Return a browser-safe latest-job summary without result files or raw metadata."""
        for runtime in reversed(self.registry.all()):
            if runtime.request.site_id != site_id:
                continue
            return {
                "job_id": runtime.request.job_id,
                "operation": runtime.request.operation.value,
                "state": runtime.state.value,
                "stage": runtime.stage,
                "stage_state": runtime.stage_state,
                "stage_states": dict(runtime.stage_states),
                "stage_events": [dict(item) for item in runtime.stage_events[-8:]],
                "progress_percent": runtime.progress_percent,
                "bytes_done": runtime.bytes_done,
                "bytes_total": runtime.bytes_total,
                "attempt": runtime.attempt,
                "created_at": runtime.created_at,
                "started_at": runtime.started_at,
                "updated_at": runtime.updated_at,
                "cancel_requested": runtime.cancel_requested,
            }
        return None

    def observe_storage(self, site_id: int | None,
                        protocol_version: str = PROTOCOL_VERSION) -> tuple[Any, ...]:
        """What a full Status reads from the disk and the Site Worker. The
        server runs it in a thread: light Status must not wait for it."""
        started = time.monotonic()
        site_ids = [site_id] if site_id is not None else sorted(self._site_configs)
        # Resolve the PPU-wide Active Set once for the whole observation. Each
        # Site retains its own installed execution capabilities.
        identity = None
        if self._active_resource_resolver is not None:
            try:
                identity = self._resolve_active_resources()
            except PlasmaError:
                pass
        # PAL-01 P2a: Gateway readiness and node read only PPU identity; they never
        # claim a Resource state or terminal evidence (None = not observed).
        resources = self.active_resources_snapshot(_identity=identity) if identity is not None else (
            {"state": "UNSUPPORTED"} if self._active_resource_resolver is None
            else {"state": "UNAVAILABLE"})
        capabilities = {
            current_id: self._capabilities(current_id, resources["provider"], identity["resource_set"])
            for current_id in site_ids
            if resources.get("state") == "VERIFIED" and current_id in self._site_configs
            and self._site_configs[current_id].enabled}
        resources_ready = time.monotonic()
        # The bounded RAM registry is not the owner of pending evidence.
        # Persisted exact-ID receipts survive eviction/restart and remain pending
        # until the Manager durably verifies them and writes an identity ACK.
        stored = _EvidencePage()
        resident = {runtime.request.job_id for runtime in self.registry.all()}
        for job_id in self.output.pending_evidence_ids():
            if job_id in resident:
                continue  # ``status`` adds it, in one step with the Site states
            try:
                evidence = self.output.terminal_receipt(job_id)
            except (OSError, ValueError, KeyError, TypeError):
                continue  # incomplete/corrupt receipt remains available for recovery
            if evidence["site_id"] in site_ids:
                stored.add(evidence["site_id"], lambda item=evidence: item)
        return started, resources_ready, time.monotonic(), resources, capabilities, stored

    def status(
        self,
        *,
        site_id: int | None = None,
        job_id: str | None = None,
        protocol_version: str = PROTOCOL_VERSION,
        resolve_resources: bool = True,
        observed: tuple[Any, ...] | None = None,
    ) -> dict[str, Any]:
        if protocol_version != PROTOCOL_VERSION:
            raise PlasmaError(
                ErrorCode.PROTOCOL_VERSION_UNSUPPORTED,
                f"unsupported protocol version: {protocol_version!r}",
            )
        # Observe the entire site-scoped status, not only its Resource read.
        status_started = (time.monotonic()
                          if site_id is not None and os.environ.get("PLASMA_M0_TIMING") == "1"
                          else None)
        if job_id:
            return {"job": self.registry.get(job_id).snapshot(protocol_version)}
        observe = site_id is None and self._observe_mock_status
        site_ids = [site_id] if site_id is not None else sorted(self._site_configs)
        if resolve_resources and observed is None:
            observed = self.observe_storage(site_id, protocol_version)
        (mock_started, resources_ready, evidence_ready, resources, capabilities,
         stored) = observed if resolve_resources else (
            *[time.monotonic()] * 3,
            {"state": "UNSUPPORTED" if self._active_resource_resolver is None
             else "NOT_OBSERVED"}, {}, None)
        # With the Site states below and without a break: a Job shown as ended
        # always has its evidence here, however long the observation took.
        page = None
        if stored is not None:
            page = _EvidencePage()
            for runtime in reversed(self.registry.all()):
                if (runtime.request.site_id in site_ids and runtime.state.terminal
                        and runtime.result is not None and not runtime.evidence_acknowledged):
                    page.add(runtime.request.site_id,
                             lambda job=runtime: job.verification_snapshot(protocol_version))
            shown = {runtime.request.job_id for runtime in self.registry.all()}
            for evidence in stored.items:
                if evidence["job_id"] not in shown:
                    page.add(evidence["site_id"], lambda item=evidence: item)
            page.overflow += stored.overflow
        sites: list[dict[str, Any]] = []
        for current_id in site_ids:
            config = self._site_configs.get(current_id)
            if config is None:
                raise PlasmaError(ErrorCode.SITE_INVALID, f"site does not exist: SITE{current_id}")
            worker = self.workers.get(current_id)
            sites.append(
                {
                    "site_id": current_id,
                    "enabled": config.enabled,
                    "state": (SiteState.DISABLED if not worker else SiteState.ERROR
                              if current_id in self._site_faults and worker.state is SiteState.IDLE
                              else worker.state).value,
                    "current_job_id": (
                        worker.current.request.job_id if worker and worker.current else None
                    ),
                    "latest_job": self._latest_job_summary(current_id),
                    "queued_jobs": worker.queue.qsize() if worker else 0,
                    "interface": config.interface if config.enabled else None,
                    "target": (worker.current.request.target if worker and worker.current else None),
                    "current_operation": (worker.current.request.operation.value
                                          if worker and worker.current else None),
                    "current_stage": (worker.current.stage if worker and worker.current else None),
                    "current_progress": (worker.current.progress_percent
                                         if worker and worker.current else None),
                    "execution_capabilities": capabilities.get(current_id),
                }
            )
        ppu = self.ppu_snapshot()
        ppu["active_resources"] = resources
        if site_id is not None and resources.get("state") == "VERIFIED":
            ppu["active_resources"] = {
                **resources, "execution_capabilities": sites[0]["execution_capabilities"]}
        if observe:
            ended = time.monotonic()
            if ended - mock_started >= 0.25:
                try:
                    print("windows_mock_runtime_slow_status " + json.dumps({
                        "runtime_host": self.config.server.host, "started_monotonic": mock_started,
                        "resources_ms": round((resources_ready - mock_started) * 1000, 1),
                        "evidence_ms": round((evidence_ready - resources_ready) * 1000, 1),
                        "summary_ms": round((ended - evidence_ready) * 1000, 1),
                    }), flush=True)
                except OSError:
                    pass  # A diagnostic cannot alter the Status response.
        if site_id is not None and status_started is not None:
            _m0_timing("ppu_site_status", site_id=site_id,
                       duration_ms=round((time.monotonic() - status_started) * 1000, 3))
        return {
            "ppu": ppu,
            "sites": sites,
            "terminal_evidence": None if page is None else page.items,
            "terminal_evidence_overflow": None if page is None else page.overflow,
        }
