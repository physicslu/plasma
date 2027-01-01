from __future__ import annotations

import re
import base64
import hashlib
import sys
import time
from http import HTTPStatus
from threading import RLock
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import server as base_server
from .bootstrap import (
    BootstrapCredentialError,
    BootstrapCredentialStore,
    BootstrapManagerError,
    PPU_CLASS_MOCK,
    PPU_CLASS_PHYSICAL,
    PPU_CLASS_UNKNOWN,
    ControllerReplacedError,
    ManagerBootstrapCoordinator,
)
from .client import PPUHTTPError, PPUHttpClient, PPUTransportError
from .programming import (
    SHARED_CONTROL_FAILURE, TARGET_NOT_READY, TARGET_STATE_UNAVAILABLE,
    BundleProgrammingWorkflow, ProgrammingError,
)
from .mock_fleet import MockFleet, MockFleetError, installed_mock_process
from .programming_batch import ProgrammingBatchCoordinator
from .production_log import ProductionLogError
from .registry import RegistryEntryNotFound
from .work_orders import ID as ORDER_ID
from .shared_control import SharedControlError, shared_boundary
from .verified_bootstrap import VerifiedManagerBootstrapCoordinator

BOOTSTRAP_ROUTE_RE = re.compile(r"^/api/registry/([^/]+)/bootstrap(?:/(.*))?$")
UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{32}$")
PROGRAMMING_RUN_RE = re.compile(r"^programming/runs/([0-9a-f]{32})$")
PROGRAMMING_OUTPUT_RE = re.compile(r"^programming/runs/([0-9a-f]{32})/output$")
# The Batch is owned by the Manager, not by a PPU, so its canonical resource
# does not sit under one. The alias-scoped compatibility entry, and the
# alias-scoped start resource that served it, retired in PR-C (ADR 5.8)
# after every consumer was migrated.
CANONICAL_BATCHES = "/api/programming/batches"
CANONICAL_BATCH_RE = re.compile(r"^/api/programming/batches/([0-9a-f]{32})$")
CANONICAL_BATCH_STOP_RE = re.compile(r"^/api/programming/batches/([0-9a-f]{32})/stop$")
#: Manual Repeat: the operator's Continue of one paused Site, and the read-only
#: page of settled Cycles / Continue events (WP-02).
CANONICAL_BATCH_CONTINUE_RE = re.compile(r"^/api/programming/batches/([0-9a-f]{32})/continue$")
CANONICAL_BATCH_CYCLES_RE = re.compile(r"^/api/programming/batches/([0-9a-f]{32})/cycles$")
CANONICAL_STARTS = "/api/programming/starts"
#: The open OUTCOME_UNKNOWN Runs of every PPU, or one with its PPU's record (#1857).
CANONICAL_UNKNOWN_RE = re.compile(r"^/api/programming/unknown-runs(?:/([0-9a-f]{32}))?$")
#: GET: pending evidence ACKs of removed PPUs; POST: a person closes one PPU's (#1871).
CANONICAL_REMOVED_ACKS = "/api/programming/removed-ppu-acks"
CANONICAL_ORDERS = "/api/programming/work-orders"
CANONICAL_ORDER_RE = re.compile(rf"^{CANONICAL_ORDERS}/({ORDER_ID})(?:/(close|handler-events|site-cleared))?$")
CANONICAL_START_RE = re.compile(r"^/api/programming/starts/([0-9a-f]{32})$")
CANONICAL_START_VOID_RE = re.compile(r"^/api/programming/starts/([0-9a-f]{32})/void$")
PROGRAMMING_ACK_RE = re.compile(r"^programming/runs/([0-9a-f]{32})/acknowledge$")
#: Controller-local Programming Profiles (Profile v2 Phase 3). Manager-owned,
#: like the Batch: not under a PPU. Validate / save / list never touch a PPU.
CANONICAL_PROFILES = "/api/programming/profiles"
CANONICAL_PROFILE_RE = re.compile(r"^/api/programming/profiles/([0-9a-f]{32})$")
#: Project files (a Config and one firmware, frozen) and the FPGA Images for
#: them. The user keeps the files; both Project routes answer and keep nothing.
CANONICAL_PROJECTS = "/api/programming/projects"
CANONICAL_PROJECT_OPEN = CANONICAL_PROJECTS + "/open"
CANONICAL_PROJECT_EXPORT = CANONICAL_PROJECTS + "/export"
CANONICAL_PROJECT_IMPORT = CANONICAL_PROJECTS + "/import"
CANONICAL_FPGA_IMAGES = "/api/programming/fpga-images"
#: PERF-04-01 unified production log: Console events, log files, settings.
PRODUCTION_LOG = "/api/programming/production-log"
PRODUCTION_LOG_FILE_RE = re.compile(
    r"^/api/programming/production-log/files/([0-9]{8}_[0-9]{6}(?:_[0-9]{2,})?\.log)$")
#: Retired in PR-C. A Console tab loaded before the Control Station was
#: upgraded still holds the old JavaScript and will ask for these.
MOCK_FLEET = "/api/mock-fleet"
RETIRED_PROGRAMMING_ACTIONS = (
    re.compile(r"^programming/batches$"),
    re.compile(r"^programming/batches/[0-9a-f]{32}$"),
    re.compile(r"^programming/batches/[0-9a-f]{32}/stop$"),
    re.compile(r"^programming/starts$"),
    re.compile(r"^programming/starts/[0-9a-f]{32}$"),
    re.compile(r"^programming/starts/[0-9a-f]{32}/void$"),
    # Retired in U2: the single plan + run. Every programming Job, Read
    # Memory included, is a Batch attempt at /api/programming/batches.
    re.compile(r"^programming/plans$"),
    re.compile(r"^programming/runs$"),
)


#: Programming admission without an authenticated PPU status, by
#: ``pairing.authentication``. Everything else is ppu_platform_state_invalid.
UNAUTHENTICATED_PLATFORM = {
    "UNAVAILABLE": ("bootstrap_authentication_unavailable",
                    "the authenticated PPU status could not be read (timeout or transport)"),
    "REJECTED": ("bootstrap_authentication_rejected",
                 "PPU rejected the enrolled Controller credential"),
    "NOT_PAIRED": ("bootstrap_pairing_required",
                   "Platform maintenance pairing is required before programming"),
}


class BootstrapManagerRequest(base_server.ManagerRequest):
    """Current Manager handler plus the independent PPU Bootstrap policy surface.

    This subclasses the current Manager rather than copying it. Registry, fleet,
    network commissioning and managed Gateway routing therefore remain owned by
    ``plasma_manager.server`` and evolve with that implementation.
    """

    bootstrap_coordinator: ManagerBootstrapCoordinator | None = None
    programming_workflow: BundleProgrammingWorkflow | None = None
    programming_batches: ProgrammingBatchCoordinator | None = None
    mock_fleet: MockFleet | None = None
    controller_established = False
    runtime_client_factory = PPUHttpClient
    _bootstrap_init_lock = RLock()

    @classmethod
    def _parse_bootstrap_route(cls, path: str) -> tuple[str, str] | None:
        match = BOOTSTRAP_ROUTE_RE.fullmatch(path)
        if match is None:
            return None
        alias = cls._valid_alias(match.group(1))
        if alias is None:
            return None
        action = (match.group(2) or "").strip("/")
        return alias, action

    @classmethod
    def _bootstrap(cls) -> ManagerBootstrapCoordinator:
        if cls.bootstrap_coordinator is not None:
            return cls.bootstrap_coordinator
        with cls._bootstrap_init_lock:
            if cls.bootstrap_coordinator is not None:
                return cls.bootstrap_coordinator
            if cls.registry_store is None:
                raise BootstrapManagerError("Manager runtime registry is unavailable")
            config = cls._config()
            credentials = BootstrapCredentialStore(
                BootstrapCredentialStore.path_for_registry(config.registry_state_path)
            )
            cls.bootstrap_coordinator = VerifiedManagerBootstrapCoordinator(
                cls.registry_store,
                credentials,
                config.request_timeout_s,
            )
            if cls.network_commissioning is not None:
                cls.network_commissioning.write_signer_for = cls.bootstrap_coordinator.gateway_signer
            return cls.bootstrap_coordinator

    @staticmethod
    def _open_records(build):
        """Production records that cannot be used block programming only, with
        the exact reason; status, diagnosis and recovery go on (#1950)."""
        try:
            return build()
        except BootstrapManagerError:
            raise
        except (RuntimeError, OSError) as exc:
            cause = exc if isinstance(exc, ProductionLogError) else exc.__cause__
            code = cause.code if isinstance(cause, ProductionLogError) else "PRODUCTION_LOG_UNUSABLE"
            raise ProgrammingError(
                HTTPStatus.SERVICE_UNAVAILABLE, code.lower(),
                f"Programming is blocked until the production records are restored: {exc}") from exc

    @classmethod
    def _programming(cls) -> BundleProgrammingWorkflow:
        if cls.programming_workflow is not None:
            return cls.programming_workflow
        with cls._bootstrap_init_lock:
            if cls.programming_workflow is None:
                config = cls._config()
                journal = (config.registry_state_path.with_name("bundle-programming-runs.json")
                           if config.registry_state_path is not None else None)
                cls.programming_workflow = cls._open_records(lambda: BundleProgrammingWorkflow(
                    coordinator=cls._bootstrap(),
                    registry=cls.registry_store,
                    gateway_client_factory=cls.runtime_client_factory,
                    gate=cls._operation_gate(),
                    request_timeout_s=config.request_timeout_s,
                    journal_path=journal,
                    status_observer=cls.aggregator,
                    established=cls.controller_established,
                ))
                if cls.aggregator is not None:
                    cls.aggregator.on_status_observed = cls.programming_workflow.retry_terminal_evidence_acks
                    cls.aggregator.open_work = cls.programming_workflow.has_open_work
                if cls.poller is not None and hasattr(cls.poller, "after_poll"):
                    # CR09: pending (non-barrier) lines become durable within
                    # about one poll round even when the Manager is idle.
                    cls.poller.after_poll.append(cls.programming_workflow.flush_log)
            return cls.programming_workflow

    @classmethod
    def prepare_programming(cls) -> None:
        """Attach the programming workflow to the Fleet poller at Manager start.

        Until then every poll round of an IDLE PPU is a full one, pending
        evidence ACKs are not retried and log lines are not flushed. A failure
        is not final: the first programming request tries again and reports it.
        """
        try:
            cls._bootstrap()   # first: other requests need it and must not wait for the replay
            cls._programming()
        except Exception as exc:  # noqa: BLE001 - the Manager still serves its status
            print(f"programming workflow is not ready: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)

    def _batches(self) -> ProgrammingBatchCoordinator:
        cls = type(self)
        if cls.programming_batches is not None:
            return cls.programming_batches
        workflow = self._programming()
        with cls._bootstrap_init_lock:
            if cls.programming_batches is None:
                config = self._config()
                journal = (config.registry_state_path.with_name("programming-batches.json")
                           if config.registry_state_path is not None else None)
                cls.programming_batches = cls._open_records(lambda: ProgrammingBatchCoordinator(
                    workflow, journal_path=journal,
                    platform_gate=cls.platform_gate_reason,
                    platform_gate_evidence=cls.platform_gate_reason,
                    shared_control_gate=cls.shared_control_gate,
                    invalidations=getattr(cls.poller, "invalidations", None)))
            return cls.programming_batches

    def _mock_fleet(self) -> MockFleet:
        cls = type(self)
        with cls._bootstrap_init_lock:
            if cls.mock_fleet is None:
                # Only class-level Manager state is used, never this request.
                probe, config = object.__new__(cls), self._config()
                cls.mock_fleet = MockFleet(
                    installed_mock_process(f"http://{config.host}:{config.port}"),
                    registry=cls.registry_store, gate=probe._operation_gate(),
                    coordinator=probe._bootstrap, batches=probe._batches,
                    fleet_item=probe._fleet_item_for_alias)
            return cls.mock_fleet

    def _mock_fleet_request(self, path: str) -> bool:
        """Start, stop or read the built-in Mock fleet; nothing else is accepted."""
        action = {MOCK_FLEET: "status", MOCK_FLEET + "/start": "start",
                  MOCK_FLEET + "/stop": "stop"}.get(path)
        if action is None or (action == "status") != (self.command == "GET"):
            return False
        try:
            if action != "status" and self._read_json_object():
                raise ValueError("this request takes no arguments")
            status = getattr(self._mock_fleet(), action)()
        except (MockFleetError, ProgrammingError) as exc:
            self._json(exc.status, {"ok": False, "error": {"code": exc.code, "message": str(exc)}})
        except (ValueError, BootstrapManagerError) as exc:
            self._bootstrap_error(exc)
        else:
            self._json(HTTPStatus.OK if action == "status" else HTTPStatus.ACCEPTED,
                       {"ok": True, "mock_fleet": status})
        return True

    def _open_items(self, alias: str) -> dict[str, int] | None:
        try:
            return self._programming().open_items(alias)
        except Exception:  # noqa: BLE001 - unknown is never "nothing open"
            return None

    def _programming_call(self, call) -> None:
        try:
            status, payload = call()
        except ProgrammingError as exc:
            self._json(exc.status, exc.payload())
            return
        except Exception as exc:
            self._bootstrap_error(exc)
            return
        self._json(status, payload)

    def _ppu_client(self, alias: str, endpoint: str) -> PPUHttpClient:
        client = type(self).runtime_client_factory(endpoint, self._config().request_timeout_s)
        try:
            signer = getattr(self._bootstrap(), "gateway_signer", None)
        except BootstrapManagerError:
            signer = None          # unsigned writes are refused by a G13 PPU (fail closed)
        if signer is not None:
            client.write_signer = signer(alias)
        return client

    def _ppu_write_error(self, exc: Exception) -> bool:
        if isinstance(exc, (BootstrapManagerError, RegistryEntryNotFound)):
            self._bootstrap_error(exc)
            return True
        return False

    def _bootstrap_error(self, exc: Exception) -> None:
        if isinstance(exc, RegistryEntryNotFound):
            status = HTTPStatus.NOT_FOUND
            code = "ppu_not_found"
        elif isinstance(exc, ControllerReplacedError):
            status = HTTPStatus.CONFLICT
            code = "controller_replaced"
        elif isinstance(exc, BootstrapCredentialError):
            status = HTTPStatus.CONFLICT
            code = "controller_enrollment_required"
        elif isinstance(exc, BootstrapManagerError):
            status = HTTPStatus.CONFLICT
            code = "bootstrap_operation_rejected"
        elif isinstance(exc, ValueError):
            status = HTTPStatus.BAD_REQUEST
            code = "invalid_request"
        else:
            raise exc
        self._json(status, {"ok": False, "error": {"code": code, "message": str(exc)}})

    def _trusted_observation(self, alias: str) -> bool:
        """The fleet observation is current and of the right PPU. Says nothing
        about Site activity, so it is the part a programming admission keeps."""
        item = self._fleet_item_for_alias(alias)
        if item is None:
            return False
        observation = item.get("observation")
        return (
            isinstance(observation, dict)
            and observation.get("state") == "current"
            and item.get("gateway_live") is True
            and item.get("identity_conflict") is False
            and not item.get("errors")
        )

    @staticmethod
    def _operation_block(bootstrap: Any) -> tuple[str, str] | None:
        """DPS-01: the PPU Bootstrap is the one Operation State authority and
        admits Deployment and Programming atomically. The Manager only reads
        that state for an early, explainable refusal; it owns no deployment."""
        operation = bootstrap.get("operation") if isinstance(bootstrap, dict) else None
        state = operation.get("operation_state") if isinstance(operation, dict) else None
        if state in {"IDLE", "PROGRAMMING"}:
            return None
        if state in {"BOOTING", "DEPLOYMENT"}:
            return "ppu_platform_maintenance_active", f"PPU operation state is {state}"
        if state == "RECOVERY":
            return "ppu_recovery_required", "PPU operation state is RECOVERY"
        return "ppu_platform_state_invalid", "PPU operation state is unavailable"

    def _platform_write_block(self, alias: str) -> tuple[str, str] | None:
        # Registry lifecycle and managed writes must not race a deployment.
        try:
            platform = self._bootstrap().status(alias)
        except Exception:
            # Bootstrap availability is not a normal programming prerequisite.
            return None
        bootstrap = platform.get("bootstrap")
        if not isinstance(bootstrap, dict):
            return None
        return self._operation_block(bootstrap)

    def _programming_fleet_item_for_alias(self, alias):
        with shared_boundary("FLEET_CACHE_READ"):
            snapshot = self._poller().snapshot()
            ppus = snapshot["ppus"]
            if not isinstance(ppus, list):
                raise ValueError("invalid fleet cache")
            matches = [item for item in ppus if isinstance(item, dict) and item.get("alias") == alias]
            return matches[0] if len(matches) == 1 else None

    @classmethod
    def shared_control_gate(cls):
        try:
            with shared_boundary("MANAGER_SHARED_AUTHORITY"):
                if cls.registry_store is None or cls.poller is None or cls.bootstrap_coordinator is None:
                    return SHARED_CONTROL_FAILURE, "MANAGER_CONTROL_PLANE_UNAVAILABLE"
                cls.registry_store.records()
                cls.poller.shared_control_check()
                if cls.bootstrap_coordinator.registry is not cls.registry_store:
                    return SHARED_CONTROL_FAILURE, "MANAGER_REGISTRY_AUTHORITY_MISMATCH"
                cls.bootstrap_coordinator.shared_control_check()
        except SharedControlError as exc:
            return SHARED_CONTROL_FAILURE, str(exc)
        return None

    @classmethod
    def platform_gate_reason(cls, alias: str, *,
                             evidence: dict[str, Any] | None = None,
                             platform: dict[str, Any] | None = None) -> tuple[str, str] | None:
        """The same gate, classified by failure domain, for a non-request caller.

        The Batch coordinator re-evaluates this immediately before it operates
        each PPU, long after the request that admitted the Batch is gone, so it
        cannot borrow a live handler. The probe below carries no instance state
        at all: every helper it reaches reads class-level Manager state - the
        fleet poller, the Bootstrap coordinator, the registry - which is what
        this judgement is made of.

        This is the PROGRAMMING admission of the Platform layer, not the
        Platform maintenance gate: it does not ask whether a Site of the PPU
        is active. Whether THIS Site is released, and whether the PPU's
        execution lease is held by this Batch or by another owner, is judged
        per Site from the PPU's own live state (``target_block``) and finally
        by the PPU's atomic lease at Job admission. A 2 s fleet snapshot of a
        peer Site's activity is never a reason to hold a released Site.
        Deployment exclusion is the PPU's own atomic Operation State admission.

        Those three ARE the shared control. If any of them is missing, this
        gate cannot be executed at all, and that is not one PPU's problem: it
        is reported as a shared failure rather than quietly degrading into
        "no fleet entry, therefore idle", which would let an unjudged PPU
        through. A failure while reading ONE PPU's Platform state is local to
        that PPU, and nothing has been submitted for it at this point.
        """
        shared = cls.shared_control_gate()
        if shared is not None:
            return shared
        probe = object.__new__(cls)
        # Only programming admission uses strict cache provenance. Keep the
        # other existing Bootstrap HTTP surfaces on their own policy path.
        probe._fleet_item_for_alias = probe._programming_fleet_item_for_alias
        try:
            block = cls._platform_mutation_block(probe, alias,
                                                 evidence=evidence, platform=platform)
        except (BootstrapManagerError, PPUHTTPError) as exc:
            return TARGET_STATE_UNAVAILABLE, f"PPU_PLATFORM_STATE_UNREADABLE_{type(exc).__name__}"
        except Exception as exc:
            return SHARED_CONTROL_FAILURE, f"PLATFORM_AUTHORITY_UNJUDGEABLE_{type(exc).__name__}"
        return None if block is None else (TARGET_NOT_READY, block[0].upper())

    def _platform_mutation_block(self, alias: str, *,
                                 evidence: dict[str, Any] | None = None,
                                 platform: dict[str, Any] | None = None) -> tuple[str, str] | None:
        """Programming admission at the Platform layer: an authenticated PPU
        whose one Operation State admits programming, with a current trusted
        observation. The Runtime still refuses atomically unless IDLE."""
        if platform is None or platform.get("ppu_alias") != alias:
            platform = self._bootstrap().status(alias)
        if evidence is not None:
            evidence["platform"] = platform
        pairing = platform.get("pairing")
        if not (isinstance(pairing, dict) and pairing.get("device_authenticated") is True):
            # Why the state is not proven, with the codes a plan uses (#1866):
            # an unanswered read is not an invalid state. All of them refuse.
            return UNAUTHENTICATED_PLATFORM.get(
                pairing.get("authentication") if isinstance(pairing, dict) else None,
                ("ppu_platform_state_invalid", "PPU operation state is not authenticated"))
        block = self._operation_block(platform.get("bootstrap"))
        if block is not None:
            return block
        if not self._trusted_observation(alias):
            return ("ppu_observation_untrusted",
                    "a current trusted PPU observation is required for programming admission")
        return None

    def _retired_programming_route(self, action: str) -> bool:
        """The alias-scoped Batch and start routes retired in PR-C (ADR 5.8),
        and the single plan + run retired in U2.

        410 rather than 404: the route existed and is gone, so a Console
        still running the pre-upgrade JavaScript can say so instead of
        reporting a PPU that cannot be found. It is a definite refusal -
        nothing was planned, queued or submitted - and 5.3 reads a 4xx as a
        refusal, never as an unknown outcome.
        """
        if not any(pattern.fullmatch(action) for pattern in RETIRED_PROGRAMMING_ACTIONS):
            return False
        self._json(HTTPStatus.GONE, {"ok": False, "error": {
            "code": "programming_route_retired",
            "message": ("this alias-scoped programming route retired: every programming "
                        "Job (Read Memory included) is an attempt of a Manager-owned Batch; "
                        "a Batch and its start live at "
                        "/api/programming/batches and /api/programming/starts. Nothing "
                        "was started. Reload the Console to load the current version."),
        }})
        return True

    def _canonical_programming_post(self, path: str) -> bool:
        """The canonical Manager-owned Batch and start resources. Not under a PPU.

        The Platform gate is NOT applied once here for one alias: a Batch
        spans PPUs, so the gate is evaluated per Target by the coordinator at
        admission and again immediately before each PPU is operated.
        """
        stop_match = CANONICAL_BATCH_STOP_RE.fullmatch(path)
        continue_match = CANONICAL_BATCH_CONTINUE_RE.fullmatch(path)
        void_match = CANONICAL_START_VOID_RE.fullmatch(path)
        order_match = CANONICAL_ORDER_RE.fullmatch(path)
        action = order_match and order_match.group(2)
        if (stop_match is None and void_match is None and continue_match is None and not action
                and path not in (CANONICAL_BATCHES, CANONICAL_STARTS, CANONICAL_ORDERS,
                                 CANONICAL_REMOVED_ACKS)):
            return False
        try:
            body = self._read_json_object()
        except Exception as exc:  # noqa: BLE001 - an unreadable body changes nothing
            self._bootstrap_error(exc)
            return True
        if action:
            self._programming_call(lambda: (HTTPStatus.OK, {
                "close": self._batches().close_work_order,
                "handler-events": self._batches().handler_event,
                "site-cleared": self._batches().clear_site,
            }[action](order_match.group(1), body, self.caller)))
            return True
        if path == CANONICAL_REMOVED_ACKS:
            self._programming_call(
                lambda: (HTTPStatus.OK, self._programming().close_without_ack(body)))
            return True
        if path == CANONICAL_ORDERS:
            self._programming_call(
                lambda: (HTTPStatus.OK, self._batches().submit_work_order(body, self.caller)))
            return True
        if stop_match is not None:
            batch_id = stop_match.group(1)
            # Stop queuing only: allowed in any Platform state.
            self._programming_call(
                lambda: (HTTPStatus.OK, self._batches().request_stop_batch(batch_id, body, self.caller)))
            return True
        if continue_match is not None:
            batch_id = continue_match.group(1)
            # Operator Continue of one paused Site lane: idempotent by
            # continue_seq; the lane re-runs every dispatch/admission gate.
            self._programming_call(
                lambda: (HTTPStatus.OK, self._batches().continue_site(batch_id, body)))
            return True
        if void_match is not None:
            # Drops an unconsumed start ID; refuses an admitted start. It
            # cannot touch a run, a Batch, a Job or a PPU.
            start_id = void_match.group(1)
            self._programming_call(
                lambda: (HTTPStatus.OK, self._programming().void_start(start_id, body, self.caller)))
            return True
        if path == CANONICAL_STARTS:
            # Issues a start ID only: nothing is planned, queued or submitted,
            # and no PPU is read or named.
            self._programming_call(
                lambda: (HTTPStatus.OK, self._programming().issue_batch_start(body, self.caller)))
            return True
        self._programming_call(
            lambda: (HTTPStatus.ACCEPTED, self._batches().start_batch(body, self.caller)))
        return True

    def _bootstrap_get(self, alias: str, action: str) -> None:
        if action == "programming/routes":
            self._programming_call(lambda: (HTTPStatus.OK, self._programming().list_routes(alias)))
            return
        run_match = PROGRAMMING_RUN_RE.fullmatch(action)
        if run_match is not None:
            run_id = run_match.group(1)
            self._programming_call(
                lambda: (HTTPStatus.OK, self._programming().run_status(alias, run_id)))
            return
        if self._retired_programming_route(action):
            return
        output_match = PROGRAMMING_OUTPUT_RE.fullmatch(action)
        if output_match is not None:
            # Read Memory binary: Console -> BFF -> Manager only; the Manager
            # re-hashes the retained bytes against the run receipt first.
            try:
                data, output = self._programming().read_output(alias, output_match.group(1))
            except ProgrammingError as exc:
                self._json(exc.status, exc.payload())
                return
            except Exception as exc:
                self._bootstrap_error(exc)
                return
            # _raw_response is the only Content-Length producer; a second one
            # here made Node.js fetch reject the response (duplicate header).
            self._raw_response(HTTPStatus.OK, {
                "Content-Type": "application/octet-stream",
                "Content-Disposition": f'attachment; filename="{output["filename"]}"',
                "X-Plasma-Read-Sha256": str(output["sha256"]),
                "X-Content-Type-Options": "nosniff",
            }, data)
            return
        if action:
            self._json(
                HTTPStatus.NOT_FOUND,
                {
                    "ok": False,
                    "error": {
                        "code": "bootstrap_route_not_allowed",
                        "message": "Bootstrap GET route is not allowlisted",
                    },
                },
            )
            return
        try:
            payload = self._bootstrap().status(alias)
        except Exception as exc:
            self._bootstrap_error(exc)
            return
        self._json(HTTPStatus.OK, payload)

    def _platform_ps_loopback(self, alias: str, body: dict[str, Any]) -> None:
        try:
            platform = self._bootstrap().status(alias)
        except Exception as exc:
            self._bootstrap_error(exc)
            return
        pairing = platform.get("pairing")
        if not isinstance(pairing, dict) or pairing.get("paired") is not True or pairing.get("device_match") is not True:
            self._bootstrap_error(
                BootstrapCredentialError("Platform maintenance pairing is required before PS Loop Test")
            )
            return
        if body.get("endpoint") != "ps":
            self._json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": {"code": "unsupported_endpoint", "message": "Platform Loop Test supports PS only"}},
            )
            return
        timeout_ms = body.get("timeout_ms")
        if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": {"code": "invalid_request", "message": "timeout_ms must be a positive integer"}},
            )
            return
        entry = self._resolve_ppu_alias(alias)
        if entry is None:
            self._json(
                HTTPStatus.NOT_FOUND,
                {"ok": False, "error": {"code": "ppu_not_found", "message": "configured PPU alias was not found"}},
            )
            return
        relay_timeout_s = min(max(timeout_ms / 1000.0 + 1.0, self._config().request_timeout_s), 121.0)
        client = self._ppu_client(alias, entry.endpoint)
        started = time.monotonic()
        try:
            status, payload = client.ps_loopback(body, timeout_s=relay_timeout_s)
        except PPUTransportError:
            self._json(
                HTTPStatus.GATEWAY_TIMEOUT,
                {"ok": False, "error": {"code": "ppu_transport_error", "message": "PPU Runtime loopback transport failed"}},
            )
            return
        except PPUHTTPError:
            self._json(
                HTTPStatus.BAD_GATEWAY,
                {"ok": False, "error": {"code": "ppu_protocol_error", "message": "PPU Runtime loopback response was invalid"}},
            )
            return
        manager_rtt_ms = round((time.monotonic() - started) * 1000, 3)
        if status == HTTPStatus.OK and payload.get("ok") is True:
            payload = dict(payload)
            payload["manager"] = {
                "relay": "platform-maintenance",
                "context": "platform",
                "ppu_alias": alias,
                "manager_rtt_ms": manager_rtt_ms,
            }
        self._json(status, payload)

    def _platform_openocd_control_plane(self, alias: str, body: dict[str, Any]) -> None:
        try:
            platform = self._bootstrap().status(alias)
        except Exception as exc:
            self._bootstrap_error(exc)
            return
        pairing = platform.get("pairing")
        if not isinstance(pairing, dict) or pairing.get("paired") is not True or pairing.get("device_match") is not True:
            self._bootstrap_error(
                BootstrapCredentialError(
                    "Platform maintenance pairing is required before OpenOCD Control Plane Test"
                )
            )
            return
        if set(body) != {"site_id", "timeout_ms"}:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {
                    "ok": False,
                    "error": {
                        "code": "invalid_request",
                        "message": "OpenOCD Control Plane Test requires only site_id and timeout_ms",
                    },
                },
            )
            return
        site_id = body.get("site_id")
        timeout_ms = body.get("timeout_ms")
        if isinstance(site_id, bool) or not isinstance(site_id, int) or site_id < 1:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": {"code": "invalid_request", "message": "site_id must be a positive integer"}},
            )
            return
        if (
            isinstance(timeout_ms, bool)
            or not isinstance(timeout_ms, int)
            or timeout_ms < 100
            or timeout_ms > 30_000
        ):
            self._json(
                HTTPStatus.BAD_REQUEST,
                {
                    "ok": False,
                    "error": {
                        "code": "invalid_request",
                        "message": "timeout_ms must be between 100 and 30000",
                    },
                },
            )
            return
        entry = self._resolve_ppu_alias(alias)
        if entry is None:
            self._json(
                HTTPStatus.NOT_FOUND,
                {"ok": False, "error": {"code": "ppu_not_found", "message": "configured PPU alias was not found"}},
            )
            return
        relay_timeout_s = min(max(timeout_ms / 1000.0 + 2.0, self._config().request_timeout_s), 35.0)
        client = self._ppu_client(alias, entry.endpoint)
        started = time.monotonic()
        try:
            status, payload = client.openocd_control_plane(body, timeout_s=relay_timeout_s)
        except PPUTransportError:
            self._json(
                HTTPStatus.GATEWAY_TIMEOUT,
                {"ok": False, "error": {"code": "ppu_transport_error", "message": "PPU OpenOCD diagnostic transport failed"}},
            )
            return
        except PPUHTTPError:
            self._json(
                HTTPStatus.BAD_GATEWAY,
                {"ok": False, "error": {"code": "ppu_protocol_error", "message": "PPU OpenOCD diagnostic response was invalid"}},
            )
            return
        manager_rtt_ms = round((time.monotonic() - started) * 1000, 3)
        if status == HTTPStatus.OK and payload.get("ok") is True:
            payload = dict(payload)
            payload["manager"] = {
                "relay": "platform-maintenance",
                "context": "platform",
                "ppu_alias": alias,
                "manager_rtt_ms": manager_rtt_ms,
            }
        self._json(status, payload)

    def _bootstrap_post(self, alias: str, action: str) -> None:
        coordinator = self._bootstrap()
        try:
            body = self._read_json_object()
            if action == "enrollment":
                # LOM-P2A-2: button (start/claim) or engineering/SD ticket claim.
                result = coordinator.enrollment(alias, body)
                if not result.get("ok"):
                    result = {**result, "error": {
                        "code": result.get("state") or "enrollment_failed",
                        "message": "PPU enrollment did not complete; nothing was changed by this Manager",
                    }}
                self._json(HTTPStatus.OK if result.get("ok") else HTTPStatus.CONFLICT, result)
                return
            if action == "recovery":
                status, payload = coordinator.recovery_action(alias, body)
                self._json(status, payload)
                return
            if action == "deployment/reconcile":
                # P0: explicit close of one already-activated Runtime transaction.
                # The PPU re-proves everything under its own locks.
                entry = self._resolve_ppu_alias(alias)
                if entry is None:
                    self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": {
                        "code": "ppu_not_found", "message": "configured PPU alias was not found"}})
                    return
                status, payload = coordinator.reconcile_runtime_deployment(
                    alias, body, self._ppu_client(alias, entry.endpoint))
                self._json(status, payload)
                return
            if self._retired_programming_route(action):
                return
            ack_match = PROGRAMMING_ACK_RE.fullmatch(action)
            if ack_match is not None:
                run_id = ack_match.group(1)
                self._programming_call(
                    lambda: (HTTPStatus.OK, self._batches().acknowledge(alias, run_id, body)))
                return
            if action == "ps-loopback":
                self._platform_ps_loopback(alias, body)
                return
            if action == "openocd-control-plane":
                self._platform_openocd_control_plane(alias, body)
                return
            # DPS-01 Deployment: the authenticated transport to the PPU
            # Bootstrap, which alone admits (Operation State), owns and
            # completes it. No Manager ownership, lock or completion check.
            upload = re.fullmatch(r"uploads/([0-9a-f]{32})/(chunks|commit)", action)
            if action == "uploads":
                status, payload = coordinator.create_upload(alias, body)
            elif upload is not None and upload.group(2) == "chunks":
                status, payload = coordinator.append_chunk(alias, upload.group(1), body)
            elif upload is not None:
                if body != {"action": "commit"}:
                    raise ValueError("upload commit requires action=commit")
                status, payload = coordinator.commit_upload(alias, upload.group(1))
            elif action == "deployments":
                status, payload = coordinator.start_deployment(alias, body)
            else:
                status = None
            if status is not None:
                self._json(status, payload)
                return
        except Exception as exc:
            self._bootstrap_error(exc)
            return
        self._json(
            HTTPStatus.NOT_FOUND,
            {
                "ok": False,
                "error": {
                    "code": "bootstrap_route_not_allowed",
                    "message": "Bootstrap POST route is not allowlisted",
                },
            },
        )

    def _profile_revision(self, query: str) -> int | None:
        values = parse_qs(query).get("revision")
        if not values:
            return None
        if len(values) != 1 or not re.fullmatch(r"[1-9][0-9]{0,8}", values[0]):
            raise ValueError("revision must be a positive integer")
        return int(values[0])

    def _profiles_request(self, parsed) -> bool:
        """The canonical Programming Profile resources; False: not one."""
        match = CANONICAL_PROFILE_RE.fullmatch(parsed.path)
        if parsed.path != CANONICAL_PROFILES and match is None:
            return False
        service = lambda: self._programming().profiles  # noqa: E731
        method = self.command
        try:
            if match is None and method == "GET":
                query = parse_qs(parsed.query)
                icpn = (query.get("icpn") or [None])[0]
                alias = (query.get("ppu_alias") or [None])[0]
                if alias is not None and self._valid_alias(alias) is None:
                    raise ValueError("ppu_alias is invalid")
                self._programming_call(lambda: (HTTPStatus.OK, service().list(icpn, alias)))
            elif match is None and method == "POST":
                body = self._read_json_object()
                self._programming_call(lambda: (HTTPStatus.CREATED, service().create(body)))
            elif match is not None and method == "GET":
                revision = self._profile_revision(parsed.query)
                self._programming_call(
                    lambda: (HTTPStatus.OK, service().get(match.group(1), revision)))
            elif match is not None and method == "PUT":
                body = self._read_json_object()
                self._programming_call(
                    lambda: (HTTPStatus.OK, service().update(match.group(1), body)))
            elif match is not None and method == "DELETE":
                revision = self._profile_revision(parsed.query)
                self._programming_call(
                    lambda: (HTTPStatus.OK, service().delete(match.group(1), revision)))
            else:
                self._json(HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": {
                    "code": "method_not_allowed",
                    "message": "this Programming Profile method is not supported"}})
        except ValueError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {
                "code": "invalid_request", "message": str(exc)}})
        return True

    def _projects_request(self, parsed) -> bool:
        """Project files and the FPGA Images of this Controller; False: neither."""
        expected = {CANONICAL_FPGA_IMAGES: "GET", CANONICAL_PROJECTS: "POST",
                    CANONICAL_PROJECT_OPEN: "POST", CANONICAL_PROJECT_EXPORT: "POST",
                    CANONICAL_PROJECT_IMPORT: "POST"}.get(parsed.path)
        if expected is None:
            return False
        if self.command != expected:
            self._json(HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": {
                "code": "method_not_allowed",
                "message": "this method is not supported; Project files are kept by the user"}})
            return True
        try:
            body = self._read_json_object() if expected == "POST" else None
        except ValueError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {
                "code": "invalid_request", "message": str(exc)}})
            return True

        def action():
            projects = self._programming().projects
            return HTTPStatus.OK, (
                {"ok": True, "fpga_images": projects.images.list()} if body is None
                else {CANONICAL_PROJECTS: projects.save, CANONICAL_PROJECT_OPEN: projects.open,
                      CANONICAL_PROJECT_EXPORT: projects.export,
                      CANONICAL_PROJECT_IMPORT: projects.import_}[parsed.path](body))
        self._programming_call(action)
        return True

    def _production_log_request(self, parsed) -> bool:
        """The unified production log (PERF-04-01); False: not one of its routes.

        Clear Console is a view-only action of the Console and has no route
        here: a log file is removed only by an explicit DELETE of a CLOSED
        file, which the log refuses for any file recovery still depends on.
        """
        path = parsed.path
        if path != PRODUCTION_LOG and not path.startswith(PRODUCTION_LOG + "/"):
            return False
        file_match = PRODUCTION_LOG_FILE_RE.fullmatch(path)
        route = (None if file_match is not None else path[len(PRODUCTION_LOG):])
        method = self.command
        query = parse_qs(parsed.query)

        def integer(name: str, default: int) -> int:
            values = query.get(name) or [str(default)]
            if len(values) != 1 or not re.fullmatch(r"[0-9]{1,12}", values[0]):
                raise ValueError(f"{name} must be a non-negative integer")
            return int(values[0])

        def call(action) -> None:
            def run():
                log = getattr(self._programming(), "production_log", None)
                if log is None:
                    raise ProgrammingError(HTTPStatus.SERVICE_UNAVAILABLE,
                                           "production_log_unavailable",
                                           "the production log is not open")
                try:
                    return HTTPStatus.OK, {"ok": True, **action(log)}
                except ProductionLogError as exc:
                    status = {"PRODUCTION_LOG_FILE_NOT_FOUND": HTTPStatus.NOT_FOUND,
                              "PRODUCTION_LOG_FILE_INVALID": HTTPStatus.BAD_REQUEST,
                              "PRODUCTION_LOG_RANGE_INVALID": HTTPStatus.BAD_REQUEST,
                              }.get(exc.code, HTTPStatus.INSUFFICIENT_STORAGE)
                    raise ProgrammingError(status, exc.code.lower(), str(exc)) from exc
            self._programming_call(run)

        try:
            if route == "/events" and method == "GET":
                after, limit = integer("after", 0), integer("limit", 500)
                if not 1 <= limit <= 2000:
                    raise ValueError("limit must be from 1 to 2000")
                if "date" in query:
                    dates = query["date"]
                    if len(dates) != 1 or "after" in query:
                        raise ValueError("date history uses before, not after")
                    before = integer("before", 0)
                    call(lambda log: log.console_history(dates[0], before, limit))
                elif "before" in query:
                    raise ValueError("before requires date")
                else:
                    epochs = query.get("epoch") or [None]
                    if len(epochs) != 1:
                        raise ValueError("one epoch")
                    call(lambda log: log.console(after, limit, epochs[0]))
            elif route == "/operator-events" and method == "POST":
                body = self._read_json_object()
                call(lambda log: log.operator_event(body))
            elif route == "/files" and method == "GET":
                call(lambda log: {"files": log.files()})
            elif file_match is not None and method == "GET":
                offset, limit = integer("offset", 0), integer("limit", 1024 * 1024)
                call(lambda log: log.read_chunk(file_match.group(1), offset, limit))
            elif route == "/rotate" and method == "POST":
                body = self._read_json_object()
                if body:
                    raise ValueError("rotate takes an empty JSON object")
                call(lambda log: {"file": log.rotate("manual")})
            elif route == "/settings" and method == "GET":
                call(lambda log: {"settings": log.settings()})
            elif route == "/settings" and method == "PUT":
                body = self._read_json_object()
                call(lambda log: {"settings": log.update_settings(body)})
            else:
                self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": {
                    "code": "production_log_route_not_found",
                    "message": "this production log route or method is not supported"}})
        except ValueError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {
                "code": "invalid_request", "message": str(exc)}})
        return True

    def do_PUT(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if not self._profiles_request(parsed) and not self._projects_request(parsed) and not self._production_log_request(parsed):
            super().do_PUT()

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if not self._profiles_request(parsed) and not self._projects_request(parsed) and not self._production_log_request(parsed):
            super().do_DELETE()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if (self._profiles_request(parsed) or self._projects_request(parsed) or self._production_log_request(parsed)
                or self._mock_fleet_request(parsed.path)):
            return
        batch_match = CANONICAL_BATCH_RE.fullmatch(parsed.path)
        if batch_match is not None:
            batch_id = batch_match.group(1)
            view = parse_qs(parsed.query, keep_blank_values=True).get("view", ["detail"])
            if view not in (["detail"], ["observation"]):
                self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {
                    "code": "invalid_request", "message": "view must be detail or observation"}})
                return
            self._programming_call(
                lambda: (HTTPStatus.OK, self._batches().status_batch(
                    batch_id, observation=view == ["observation"], caller=self.caller)))
            return
        if parsed.path == "/api/programming/history":
            query = parse_qs(parsed.query)
            try:
                day = (query.get("date") or [""])[0]
                offset = int((query.get("offset") or ["0"])[0])
                limit = int((query.get("limit") or ["100"])[0])
            except ValueError:
                day, offset, limit = "", -1, 0
            self._programming_call(lambda: (HTTPStatus.OK,
                self._batches().controller_history(day, offset, limit, self.caller)))
            return
        if parsed.path == CANONICAL_REMOVED_ACKS:
            self._programming_call(lambda: (HTTPStatus.OK, self._programming().removed_ppu_acks()))
            return
        unknown_match = CANONICAL_UNKNOWN_RE.fullmatch(parsed.path)
        if unknown_match is not None:
            wanted_run = unknown_match.group(1)
            self._programming_call(lambda: (HTTPStatus.OK,
                self._batches().workflow.unknown_run(wanted_run) if wanted_run
                else self._batches().workflow.unknown_runs()))
            return
        order_match = CANONICAL_ORDER_RE.fullmatch(parsed.path)
        if parsed.path == CANONICAL_ORDERS or (order_match and not order_match.group(2)):
            wanted = order_match.group(1) if order_match else None
            self._programming_call(
                lambda: (HTTPStatus.OK, self._batches().work_orders(wanted, self.caller)))
            return
        cycles_match = CANONICAL_BATCH_CYCLES_RE.fullmatch(parsed.path)
        if cycles_match is not None:
            batch_id = cycles_match.group(1)
            query = parse_qs(parsed.query)
            try:
                offset = int((query.get("offset") or ["0"])[0])
                limit = int((query.get("limit") or ["100"])[0])
            except ValueError:
                offset, limit = -1, 0
            self._programming_call(
                lambda: (HTTPStatus.OK, self._batches().cycle_records(
                    batch_id, offset, limit, self.caller)))
            return
        start_match = CANONICAL_START_RE.fullmatch(parsed.path)
        if start_match is not None:
            # Start Outcome Reconciliation: read-only, journal and memory only.
            start_id = start_match.group(1)
            self._programming_call(
                lambda: (HTTPStatus.OK, self._batches().reconcile_start(start_id, self.caller)))
            return
        bootstrap = self._parse_bootstrap_route(parsed.path)
        if bootstrap is not None:
            alias, action = bootstrap
            self._bootstrap_get(alias, action)
            return
        if parsed.path == "/api/fleet":
            fleet = self._classified_fleet(self._poller().snapshot())
            self._json(HTTPStatus.OK, fleet if self.caller is None else self.caller.fleet_view(fleet))
            return
        super().do_GET()

    def _classified_fleet(self, snapshot: dict) -> dict:
        """Fleet with each PPU's enrollment-proven class (built-in Mock PPU,
        M2): Mock PPUs are labelled and counted apart, never by their alias."""
        try:
            credentials = self._bootstrap().credentials
        except BootstrapManagerError:
            credentials = None
        ppus = [dict(item) for item in snapshot.get("ppus") or [] if isinstance(item, dict)]
        for item in ppus:
            alias = item.get("alias")
            item["ppu_class"] = (credentials.ppu_class(alias)
                                 if credentials is not None and isinstance(alias, str)
                                 else PPU_CLASS_UNKNOWN)
        summary = dict(snapshot.get("summary") or {})
        summary["mock_ppus"] = sum(item["ppu_class"] == PPU_CLASS_MOCK for item in ppus)
        summary["physical_ppus"] = sum(item["ppu_class"] == PPU_CLASS_PHYSICAL for item in ppus)
        return {**snapshot, "summary": summary, "ppus": ppus}

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if (self._profiles_request(parsed) or self._projects_request(parsed) or self._production_log_request(parsed)
                or self._mock_fleet_request(parsed.path)):
            return
        if self._canonical_programming_post(parsed.path):
            return
        bootstrap = self._parse_bootstrap_route(parsed.path)
        if bootstrap is not None:
            alias, action = bootstrap
            self._bootstrap_post(alias, action)
            return
        super().do_POST()


class BootstrapPlasmaManagerHandler(BootstrapManagerRequest, base_server.PlasmaManagerHandler):
    """Legacy socket adapter retained during the Controller transport migration."""


def legacy_fixture_main(argv: list[str] | None = None) -> None:
    """Test-only historical zipapp fixture with Bootstrap routes.

    ``base_server.main`` remains authoritative for configuration, registry,
    polling, persistence and service lifecycle. Only the handler class is
    extended before that current entrypoint runs.
    """

    if argv is not None:
        raise ValueError("bootstrap Manager entrypoint does not accept injected argv")
    base_server.PlasmaManagerHandler = BootstrapPlasmaManagerHandler
    base_server.legacy_fixture_main()


def main(argv: list[str] | None = None) -> None:
    from .asgi import main as asgi_main
    asgi_main(argv)


if __name__ == "__main__":
    main()
