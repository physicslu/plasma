from __future__ import annotations

import re
import base64
import hashlib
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
from .programming_batch import ProgrammingBatchCoordinator
from .production_log import ProductionLogError
from .registry import RegistryEntryNotFound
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
CANONICAL_START_RE = re.compile(r"^/api/programming/starts/([0-9a-f]{32})$")
CANONICAL_START_VOID_RE = re.compile(r"^/api/programming/starts/([0-9a-f]{32})/void$")
PROGRAMMING_ACK_RE = re.compile(r"^programming/runs/([0-9a-f]{32})/acknowledge$")
#: Controller-local Programming Profiles (Profile v2 Phase 3). Manager-owned,
#: like the Batch: not under a PPU. Validate / save / list never touch a PPU.
CANONICAL_PROFILES = "/api/programming/profiles"
CANONICAL_PROFILE_RE = re.compile(r"^/api/programming/profiles/([0-9a-f]{32})$")
#: PERF-04-01 unified production log: Console events, log files, settings.
PRODUCTION_LOG = "/api/programming/production-log"
PRODUCTION_LOG_FILE_RE = re.compile(
    r"^/api/programming/production-log/files/([0-9]{8}_[0-9]{6}(?:_[0-9]{2,})?\.jsonl)$")
#: Retired in PR-C. A Console tab loaded before the Control Station was
#: upgraded still holds the old JavaScript and will ask for these.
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


class BootstrapManagerRequest(base_server.ManagerRequest):
    """Current Manager handler plus the independent PPU Bootstrap policy surface.

    This subclasses the current Manager rather than copying it. Registry, fleet,
    network commissioning and managed Gateway routing therefore remain owned by
    ``plasma_manager.server`` and evolve with that implementation.
    """

    bootstrap_coordinator: ManagerBootstrapCoordinator | None = None
    programming_workflow: BundleProgrammingWorkflow | None = None
    programming_batches: ProgrammingBatchCoordinator | None = None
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

    def _bootstrap(self) -> ManagerBootstrapCoordinator:
        cls = type(self)
        if cls.bootstrap_coordinator is not None:
            return cls.bootstrap_coordinator
        with cls._bootstrap_init_lock:
            if cls.bootstrap_coordinator is not None:
                return cls.bootstrap_coordinator
            if self.registry_store is None:
                raise BootstrapManagerError("Manager runtime registry is unavailable")
            config = self._config()
            credentials = BootstrapCredentialStore(
                BootstrapCredentialStore.path_for_registry(config.registry_state_path)
            )
            cls.bootstrap_coordinator = VerifiedManagerBootstrapCoordinator(
                self.registry_store,
                credentials,
                config.request_timeout_s,
            )
            if self.network_commissioning is not None:
                self.network_commissioning.write_signer_for = cls.bootstrap_coordinator.gateway_signer
            return cls.bootstrap_coordinator

    def _programming(self) -> BundleProgrammingWorkflow:
        cls = type(self)
        if cls.programming_workflow is not None:
            return cls.programming_workflow
        with cls._bootstrap_init_lock:
            if cls.programming_workflow is None:
                config = self._config()
                journal = (config.registry_state_path.with_name("bundle-programming-runs.json")
                           if config.registry_state_path is not None else None)
                cls.programming_workflow = BundleProgrammingWorkflow(
                    coordinator=self._bootstrap(),
                    registry=self.registry_store,
                    gateway_client_factory=cls.runtime_client_factory,
                    gate=self._operation_gate(),
                    request_timeout_s=config.request_timeout_s,
                    journal_path=journal,
                    status_observer=cls.aggregator,
                )
                if cls.aggregator is not None:
                    cls.aggregator.on_status_observed = cls.programming_workflow.retry_terminal_evidence_acks
            return cls.programming_workflow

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
                cls.programming_batches = ProgrammingBatchCoordinator(
                    workflow, journal_path=journal,
                    platform_gate=cls.platform_gate_reason,
                    platform_gate_evidence=cls.platform_gate_reason,
                    shared_control_gate=cls.shared_control_gate,
                    invalidations=getattr(cls.poller, "invalidations", None))
            return cls.programming_batches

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

    def _trusted_idle_observation(self, alias: str) -> bool:
        return self._trusted_observation(alias) and not self._alias_has_active_execution(alias)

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
    def _runtime_completion_block(bootstrap):
        if not isinstance(bootstrap, dict):
            return None
        runtime_state = bootstrap.get("runtime_deployment")
        if isinstance(runtime_state, dict):
            if runtime_state.get("schema") != "plasma.ppu.runtime-deployment-state.v1":
                return "ppu_platform_maintenance_active", "PPU Runtime deployment state is untrusted"
            if runtime_state.get("state") != "succeeded":
                return "ppu_platform_maintenance_active", "PPU Runtime deployment is not verified complete"
            runtime = bootstrap.get("runtime")
            bootstrap_software = bootstrap.get("bootstrap")
            if (not isinstance(runtime, dict) or runtime.get("state") != "runtime_active"
                    or runtime.get("release_id") != runtime_state.get("release_id")
                    or not isinstance(bootstrap_software, dict)
                    or bootstrap_software.get("installed_software_release_id") != runtime_state.get("release_id")
                    or bootstrap_software.get("running_software_release_id") != runtime_state.get("release_id")
                    or runtime_state.get("source") not in {"api", "local"}
                    or not isinstance(runtime_state.get("coordinator_transaction_id"), str)):
                return "ppu_platform_maintenance_active", "PPU Runtime identity contradicts deployment evidence"
            # Local completion may be the display record, but never replaces
            # the actual B3 transaction for its independent admission check.
            record = bootstrap.get("api_deployment", bootstrap.get("deployment"))
            if not isinstance(record, dict) or record.get("mode") not in {"stage_only", "activate"}:
                return None
        else:
            record = bootstrap.get("deployment")
        if not isinstance(record, dict) or record.get("state") != "succeeded":
            return None
        if record.get("kind") == "fpga-resolve":
            return None
        # The canonical B3 API record has no kind field. Its exact mode and
        # correlated Coordinator receipt distinguish it from Runtime Update;
        # a successful Bundle does not schedule a Bootstrap restart.
        result = record.get("result")
        receipt = result.get("coordinator_receipt") if isinstance(result, dict) else None
        mode, fpga_load = record.get("mode"), record.get("fpga_load")
        expected = {
            ("stage_only", False): ("bundle_staged_only", "bundle_installed"),
            ("activate", False): ("bundle_install_and_activate", "asset_set_active"),
            ("activate", True): ("bundle_install_and_fpga_load", "fpga_loaded"),
        }.get((mode, fpga_load)) if isinstance(mode, str) and type(fpga_load) is bool else None
        tx = record.get("transaction_id")
        if (record.get("kind") is None and expected is not None
                and isinstance(result, dict) and result.get("result") == "PASS"
                and result.get("mode") == mode and result.get("stage") == expected[0]
                and isinstance(receipt, dict) and receipt.get("coordinator_state") == expected[1]
                and isinstance(tx, str) and UPLOAD_ID_RE.fullmatch(tx)
                and receipt.get("api_transaction_id") == tx
                and isinstance(receipt.get("coordinator_transaction_id"), str)
                and receipt["coordinator_transaction_id"]):
            return None
        completion = base_server.runtime_update_completion({**record,
            "bootstrap_restart": bootstrap.get("bootstrap_restart")})
        if completion != "COMPLETED":
            return "ppu_platform_maintenance_active", f"Update completion is {completion}; Bootstrap readiness is not proven"
        return None

    def _platform_write_block(self, alias: str) -> tuple[str, str] | None:
        if self._update_owner(alias) is not None:
            return "ppu_platform_update_owned", "an Update transaction owns this PPU"
        # Programming Registration remains independent, but managed writes must
        # not race a Platform deployment. Bootstrap deployment API state is
        # durable on the PPU, so this also survives a Manager restart.
        try:
            platform = self._bootstrap().status(alias)
        except Exception:
            # Bootstrap availability is not a normal programming prerequisite.
            # The process-local operation gate still closes the launch race;
            # ordinary Runtime writes are allowed when no durable state can be
            # observed here.
            return None
        bootstrap = platform.get("bootstrap")
        if not isinstance(bootstrap, dict):
            return None
        completion = self._runtime_completion_block(bootstrap)
        if completion is not None:
            return completion
        deployment = bootstrap.get("deployment")
        deployment_state = deployment.get("state") if isinstance(deployment, dict) else None
        runtime = bootstrap.get("runtime")
        runtime_state = runtime.get("state") if isinstance(runtime, dict) else None
        if deployment_state in {"queued", "running"}:
            return (
                "ppu_platform_maintenance_active",
                "Platform deployment is active; managed PPU writes are temporarily blocked",
            )
        if deployment_state == "recovery_required" or runtime_state == "recovery_required":
            return (
                "ppu_platform_recovery_required",
                "Platform recovery is required before managed PPU writes may resume",
            )
        return None

    def _bootstrap_mutation_allowed(self, alias: str, *, update_owner: bool = False) -> bool:
        """The Platform gate as an HTTP answer: writes the refusal it decides."""
        try:
            block = self._platform_mutation_block(alias, update_owner=update_owner)
        except Exception as exc:
            self._bootstrap_error(exc)
            return False
        if block is None:
            return True
        code, message = block
        self._json(HTTPStatus.CONFLICT,
                   {"ok": False, "error": {"code": code, "message": message}})
        return False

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
        Platform maintenance (``_bootstrap_mutation_allowed``) still requires
        the whole PPU idle.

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
            block = cls._platform_mutation_block(probe, alias, programming=True,
                                                 evidence=evidence, platform=platform)
        except (BootstrapManagerError, PPUHTTPError) as exc:
            return TARGET_STATE_UNAVAILABLE, f"PPU_PLATFORM_STATE_UNREADABLE_{type(exc).__name__}"
        except Exception as exc:
            return SHARED_CONTROL_FAILURE, f"PLATFORM_AUTHORITY_UNJUDGEABLE_{type(exc).__name__}"
        return None if block is None else (TARGET_NOT_READY, block[0].upper())

    def _platform_mutation_block(self, alias: str, *, programming: bool = False,
                                 update_owner: bool = False,
                                 evidence: dict[str, Any] | None = None,
                                 platform: dict[str, Any] | None = None) -> tuple[str, str] | None:
        # Platform maintenance authorization is independent from programming
        # Registration. Registration controls managed Site/programming admission;
        # this gate instead proves the PPU is safe to mutate at the Platform layer.
        # ``programming``: the same Platform states and observation trust, minus
        # the PPU-wide "no Site active" condition, which only maintenance needs.
        if not update_owner and self._update_owner(alias) is not None:
            return "ppu_platform_update_owned", "an Update transaction owns this PPU"
        if not programming and self._alias_has_active_execution(alias):
            return ("ppu_busy",
                    "active PPU Jobs must finish or be cancelled before Platform maintenance")
        if (not programming or platform is None or platform.get("ppu_alias") != alias):
            platform = self._bootstrap().status(alias)
        if evidence is not None:
            evidence["platform"] = platform
        bootstrap = platform.get("bootstrap")
        if (isinstance(bootstrap, dict) and isinstance(bootstrap.get("runtime_deployment"), dict)
                and bootstrap["runtime_deployment"].get("state") == "succeeded"
                and not (isinstance(platform.get("pairing"), dict)
                         and platform["pairing"].get("device_authenticated") is True)):
            return "ppu_platform_maintenance_active", "PPU Runtime deployment completion is not authenticated"
        completion = self._runtime_completion_block(bootstrap)
        if completion is not None:
            return completion
        runtime = bootstrap.get("runtime") if isinstance(bootstrap, dict) else None
        deployment = bootstrap.get("deployment") if isinstance(bootstrap, dict) else None
        runtime_state = runtime.get("state") if isinstance(runtime, dict) else None
        deployment_state = deployment.get("state") if isinstance(deployment, dict) else None

        if deployment_state in {"queued", "running"}:
            return "ppu_platform_maintenance_active", "a durable Platform deployment is active"
        if runtime_state == "recovery_required" or deployment_state == "recovery_required":
            return ("ppu_recovery_required",
                    "explicit Platform recovery is required before normal Runtime maintenance")

        # A factory/first-install target has no Runtime whose idle state can be
        # observed yet. Pairing/authentication remains enforced by the Bootstrap
        # coordinator before any mutation reaches the device.
        if runtime_state == "runtime_absent":
            return None

        if runtime_state == "runtime_active":
            if programming:
                if not self._trusted_observation(alias):
                    return ("ppu_observation_untrusted",
                            "a current trusted PPU observation is required for programming admission")
                return None
            if not self._trusted_idle_observation(alias):
                return ("ppu_idle_state_unproven",
                        "a current trusted idle PPU observation is required for normal Runtime "
                        "maintenance; programming Registration state does not lower this "
                        "Platform safety gate")
            return None

        return ("ppu_platform_state_invalid",
                f"Runtime state {runtime_state!r} is not eligible for normal Platform maintenance")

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
        if (stop_match is None and void_match is None and continue_match is None
                and path not in (CANONICAL_BATCHES, CANONICAL_STARTS)):
            return False
        try:
            body = self._read_json_object()
        except Exception as exc:  # noqa: BLE001 - an unreadable body changes nothing
            self._bootstrap_error(exc)
            return True
        if stop_match is not None:
            batch_id = stop_match.group(1)
            # Stop queuing only: allowed in any Platform state.
            self._programming_call(
                lambda: (HTTPStatus.OK, self._batches().request_stop_batch(batch_id, body)))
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
                lambda: (HTTPStatus.OK, self._programming().void_start(start_id, body)))
            return True
        if path == CANONICAL_STARTS:
            # Issues a start ID only: nothing is planned, queued or submitted,
            # and no PPU is read or named.
            self._programming_call(
                lambda: (HTTPStatus.OK, self._programming().issue_batch_start(body)))
            return True
        self._programming_call(
            lambda: (HTTPStatus.ACCEPTED, self._batches().start_batch(body)))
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
            owner = self._update_owner(alias)
            payload = self._bootstrap().status(alias)
            platform = payload.get("bootstrap")
            pending = self._runtime_completion_block(platform)
            record = platform.get("deployment") if isinstance(platform, dict) else None
            if owner is not None:
                payload["update"] = {"state": owner.phase, "upload_id": owner.upload_id,
                                     "next_offset": owner.next_offset}
            matching_owner = (owner is not None and isinstance(record, dict)
                              and record.get("upload_id") == owner.upload_id)
            if (isinstance(record, dict) and record.get("state") == "succeeded"
                    and (pending is not None or matching_owner)):
                # Keep device-authored failures intact. Only a successful
                # activation can still be awaiting restart/readiness.
                completion = base_server.runtime_update_completion({**record,
                    "bootstrap_restart": platform.get("bootstrap_restart")})
                blocked = (completion in {"RECOVERY_REQUIRED", "OUTCOME_UNKNOWN"}
                           or (pending is not None and completion == "COMPLETED")
                           or (matching_owner and owner.phase in {"RECOVERY_REQUIRED", "OUTCOME_UNKNOWN"}))
                platform["deployment"] = {**record,
                    "state": "recovery_required" if blocked else "running"}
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

    def _refresh_platform_owner(self, alias: str) -> None:
        self._update_owner(alias)

    def _update_owner(self, alias: str):
        gate = self._operation_gate()
        owner = gate.update_owner(alias)
        if owner is not None and owner.phase in {
                "ABORTING", "DEPLOYING", "OUTCOME_UNKNOWN", "RECOVERY_REQUIRED"}:
            try:
                record = self._bootstrap().deployment_record(alias)
            except Exception:
                # Neither disconnect nor observation timeout is an unlock.
                gate.change_update(alias, phase="OUTCOME_UNKNOWN")
            else:
                gate.observe_update(alias, record)
            owner = gate.update_owner(alias)
        return owner

    def _update_error(self, code: str, message: str) -> None:
        self._json(HTTPStatus.CONFLICT, {"ok": False, "error": {
            "code": code, "message": message}})

    def _update_post(self, alias: str, action: str, body: dict) -> bool:
        """The existing gate owns upload through the final paired-device result."""
        match = re.fullmatch(r"uploads/([0-9a-f]{32})/(chunks|commit)", action)
        if action != "uploads" and action != "deployments" and match is None:
            return False
        coordinator, gate = self._bootstrap(), self._operation_gate()
        owner = self._update_owner(alias)
        if action == "uploads":
            size, digest = body.get("size"), body.get("sha256")
            if (set(body) != {"size", "sha256"} or type(size) is not int
                    or not 1 <= size <= 512 * 1024 * 1024 or not isinstance(digest, str)
                    or re.fullmatch(r"[0-9a-f]{64}", digest) is None):
                raise ValueError("upload requires bounded size and SHA-256")
            if not gate.try_begin_update(alias, size, digest):
                self._update_error("ppu_update_owned", "a PPU Update or managed write already owns this device")
                return True
            try:
                workflow = type(self).programming_workflow
                if workflow is not None:
                    with workflow._lock:
                        if (workflow._active_run(alias) is not None
                                or any(key[1] == alias for key in workflow._batch_resources)):
                            gate.release_update(alias)
                            self._update_error("ppu_busy", "an admitted Programming Batch owns this PPU")
                            return True
                if not self._bootstrap_mutation_allowed(alias, update_owner=True):
                    gate.release_update(alias)
                    return True
                status, payload = coordinator.create_upload(alias, body)
                upload = payload.get("upload")
                upload_id = upload.get("upload_id") if isinstance(upload, dict) else None
                if status == 201 and payload.get("ok") is True and isinstance(upload_id, str) and UPLOAD_ID_RE.fullmatch(upload_id):
                    gate.change_update(alias, upload_id=upload_id, phase="UPLOADING")
                elif 400 <= status < 500:
                    gate.release_update(alias)
                else:
                    gate.change_update(alias, phase="ABORTING")
                self._json(status, payload)
                return True
            except Exception:
                gate.change_update(alias, phase="ABORTING")
                raise
            finally:
                gate.end_platform_launch(alias)
        # Non-upload Platform operations still use the existing launch path.
        if action == "deployments" and owner is None and body.get("kind") not in {None, "ppu-runtime"}:
            return False
        upload_id = match.group(1) if match is not None else body.get("upload_id")
        if owner is None:
            self._update_error("ppu_update_ownership_absent", "create a new upload; chunks are never adopted after Manager restart")
            return True
        if owner.upload_id != upload_id:
            self._update_error("ppu_update_owned", "upload_id does not own this PPU Update")
            return True
        if not gate.try_begin_platform_launch(alias, owner_upload_id=upload_id):
            self._update_error("ppu_control_plane_busy", "another Update request or managed write is in progress")
            return True
        try:
            operation = match.group(2) if match is not None else "deployments"
            if operation == "commit" and body == {"action": "abort"}:
                if owner.submitted is not None:
                    self._update_error("ppu_update_outcome_unknown", "deployment was submitted; reconcile without resending")
                else:
                    gate.change_update(alias, phase="ABORTING")
                    self._json(HTTPStatus.ACCEPTED, {"ok": True, "update": {"state": "ABORTING"}})
                return True
            expected = "COMMITTED" if operation == "deployments" else "UPLOADING"
            if owner.phase != expected:
                self._update_error("ppu_update_phase_invalid", f"Update is {owner.phase}; expected {expected}")
                return True
            if operation == "chunks":
                if self._alias_has_active_execution(alias):
                    gate.change_update(alias, phase="ABORTING")
                    self._update_error("ppu_busy", "active PPU Job conflicts with Update")
                    return True
                offset, digest = body.get("offset"), body.get("sha256")
                try:
                    data = base64.b64decode(body.get("data_base64", "").encode("ascii"), validate=True)
                except (ValueError, AttributeError, UnicodeEncodeError) as exc:
                    raise ValueError("invalid chunk data_base64") from exc
                if (set(body) != {"offset", "sha256", "data_base64"} or type(offset) is not int
                        or not data or len(data) > 1024 * 1024
                        or offset + len(data) > owner.size or offset < 0
                        or digest != hashlib.sha256(data).hexdigest()
                        or not (offset == owner.next_offset or
                                (offset == owner.last_offset and digest == owner.last_sha256))):
                    raise ValueError("invalid chunk offset, bounds or SHA-256")
                # No Inventory here: owner, local busy, generation challenge,
                # request/response MAC and PPU fsync/offset/digest checks remain.
                status, payload = coordinator.append_chunk(alias, upload_id, body)
                upload = payload.get("upload")
                if status == 200 and payload.get("ok") is True:
                    if not isinstance(upload, dict) or upload.get("received_bytes") != offset + len(data):
                        raise BootstrapManagerError("chunk receipt offset does not match submitted bytes")
                    gate.update_progress(alias, offset=offset, size=len(data), sha256=digest,
                                         replayed=upload.get("replayed") is True)
            elif operation == "commit":
                if body != {"action": "commit"}:
                    raise ValueError("upload commit requires action=commit or action=abort")
                if owner.next_offset != owner.size:
                    raise ValueError("upload is incomplete")
                if not self._bootstrap_mutation_allowed(alias, update_owner=True):
                    return True
                gate.change_update(alias, phase="COMMITTING")
                status, payload = coordinator.commit_upload(alias, upload_id)
                upload = payload.get("upload")
                if (status == 200 and payload.get("ok") is True and isinstance(upload, dict)
                        and upload.get("state") == "committed" and upload.get("sha256") == owner.sha256):
                    gate.change_update(alias, phase="COMMITTED")
                else:
                    gate.change_update(alias, phase="ABORTING")
            else:
                if not self._bootstrap_mutation_allowed(alias, update_owner=True):
                    return True
                gate.change_update(alias, phase="DEPLOY_SUBMITTING", submitted=gate._clock())
                try:
                    status, payload = coordinator.start_deployment(alias, body)
                except Exception:
                    gate.change_update(alias, phase="OUTCOME_UNKNOWN")
                    raise
                record = payload.get("deployment")
                if (status in {200, 202} and payload.get("ok") is True
                        and isinstance(record, dict) and record.get("upload_id") == upload_id):
                    if record.get("state") == "admitted" and body.get("kind") == "bundle":
                        gate.release_update(alias)  # B1 admission performs no activation.
                    elif (record.get("state") in {"queued", "running"}
                          and isinstance(record.get("transaction_id"), str)
                          and UPLOAD_ID_RE.fullmatch(record["transaction_id"])):
                        gate.change_update(alias, phase="DEPLOYING", transaction_id=record["transaction_id"])
                    else:
                        gate.change_update(alias, phase="OUTCOME_UNKNOWN")
                else:
                    # Even a rejection is reconciled read-only: the response
                    # may follow an already accepted mutation or replay.
                    gate.change_update(alias, phase="OUTCOME_UNKNOWN")
            self._json(status, payload)
            return True
        finally:
            gate.end_platform_launch(alias)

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
                # Exclusive with every other Manager-launched PPU write.
                entry = self._resolve_ppu_alias(alias)
                if entry is None:
                    self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": {
                        "code": "ppu_not_found", "message": "configured PPU alias was not found"}})
                    return
                gate = self._operation_gate()
                if not gate.try_begin_platform_launch(alias, recovery=True):
                    self._json(HTTPStatus.CONFLICT, {"ok": False, "error": {
                        "code": "ppu_control_plane_busy",
                        "message": "another managed PPU write or Platform launch is in progress"}})
                    return
                try:
                    if self._alias_has_active_execution(alias):
                        self._json(HTTPStatus.CONFLICT, {"ok": False, "error": {
                            "code": "ppu_busy", "message": "active PPU Jobs must finish first"}})
                        return
                    status, payload = coordinator.reconcile_runtime_deployment(
                        alias, body, self._ppu_client(alias, entry.endpoint))
                    self._json(status, payload)
                    return
                finally:
                    gate.end_platform_launch(alias)
            if self._retired_programming_route(action):
                return
            ack_match = PROGRAMMING_ACK_RE.fullmatch(action)
            if ack_match is not None:
                run_id = ack_match.group(1)
                self._programming_call(
                    lambda: (HTTPStatus.OK, self._programming().acknowledge(alias, run_id, body)))
                return
            if action == "ps-loopback":
                self._platform_ps_loopback(alias, body)
                return
            if action == "openocd-control-plane":
                self._platform_openocd_control_plane(alias, body)
                return
            if self._update_post(alias, action, body):
                return
            if action == "deployments":
                gate = self._operation_gate()
                if not gate.try_begin_platform_launch(alias):
                    self._json(
                        HTTPStatus.CONFLICT,
                        {
                            "ok": False,
                            "error": {
                                "code": "ppu_control_plane_busy",
                                "message": (
                                    "a managed PPU write or another Platform deployment launch "
                                    "is already in progress"
                                ),
                            },
                        },
                    )
                    return
                try:
                    if not self._bootstrap_mutation_allowed(alias):
                        return
                    status, payload = coordinator.start_deployment(alias, body)
                    self._json(status, payload)
                    return
                finally:
                    gate.end_platform_launch(alias)
        except Exception as exc:
            if isinstance(exc, ControllerReplacedError):
                owner = self._operation_gate().update_owner(alias)
                if owner is not None:
                    self._operation_gate().change_update(alias, phase="OUTCOME_UNKNOWN" if owner.submitted is not None else "ABORTING")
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
                              "PRODUCTION_LOG_FILE_PROTECTED": HTTPStatus.CONFLICT,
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
                    call(lambda log: log.console(after, limit))
            elif route == "/operator-events" and method == "POST":
                body = self._read_json_object()
                call(lambda log: log.operator_event(body))
            elif route == "/files" and method == "GET":
                call(lambda log: {"files": log.files()})
            elif file_match is not None and method == "GET":
                offset, limit = integer("offset", 0), integer("limit", 1024 * 1024)
                call(lambda log: log.read_chunk(file_match.group(1), offset, limit))
            elif file_match is not None and method == "DELETE":
                call(lambda log: log.delete_file(file_match.group(1)))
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
        if not self._profiles_request(parsed) and not self._production_log_request(parsed):
            super().do_PUT()

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if not self._profiles_request(parsed) and not self._production_log_request(parsed):
            super().do_DELETE()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if self._profiles_request(parsed) or self._production_log_request(parsed):
            return
        batch_match = CANONICAL_BATCH_RE.fullmatch(parsed.path)
        if batch_match is not None:
            batch_id = batch_match.group(1)
            self._programming_call(
                lambda: (HTTPStatus.OK, self._batches().status_batch(batch_id)))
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
                self._batches().controller_history(day, offset, limit)))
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
                lambda: (HTTPStatus.OK, self._batches().cycle_records(batch_id, offset, limit)))
            return
        start_match = CANONICAL_START_RE.fullmatch(parsed.path)
        if start_match is not None:
            # Start Outcome Reconciliation: read-only, journal and memory only.
            start_id = start_match.group(1)
            self._programming_call(
                lambda: (HTTPStatus.OK, self._batches().reconcile_start(start_id)))
            return
        bootstrap = self._parse_bootstrap_route(parsed.path)
        if bootstrap is not None:
            alias, action = bootstrap
            self._bootstrap_get(alias, action)
            return
        if parsed.path == "/api/fleet":
            self._json(HTTPStatus.OK, self._classified_fleet(self._poller().snapshot()))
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
        if self._profiles_request(parsed) or self._production_log_request(parsed):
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
