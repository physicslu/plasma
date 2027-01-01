"""Console-driven Bundle programming: Manager-side composition only.

Owner Gate 1 (2026-11-09): a Console user selects IC, image, PPU and Site;
the Manager then

1. resolves a committed Programming Route (Provider + Profile Packages),
2. builds the canonical Bundle v3 with the shared ``plasma_opf.bundle_v3``
   writer,
3. compares the Programming Resource Set the PPU derived from its own
   verified Active Set (OFE-1B; never the Manager's claim) with the Route's
   Resource Set. Same Resources: B1/B2/B3 are skipped and only the Job Image
   travels. Different or unprovable-but-replaceable Resources: the EXISTING
   Manager Bootstrap B1 upload, B2 admission and B3 ``activate``
   (``fpga_load=false``) run through ``ManagerBootstrapCoordinator`` which
   issues the device-bound owner authorizations,
   A user may instead supply their own canonical Bundle v3 (Bundle source).
   It is admitted only when its Programming Resources are byte-identical to
   the committed Route and the shared writer reproduces its exact bytes
   (``bundle_v3.route_bundle_from_archive``); from there it takes the SAME
   Resource Reuse / B1-B3 / Job path as an Image source,
4. submits exactly one Job with its exact Job Binding (Resource, Operation,
   range, Image, PPU, Site, ICPN, Profile) to the PPU Gateway ``/api/jobs``;
   the PPU re-verifies the Binding. The formal model is ONE ``programming``
   Job carrying the user's ordered ``operations`` list (erase -> program ->
   verify; any legal selection, all three included): one Job ID, one Site
   lease, one Binding and one receipt. ``read`` is an independent Job whose
   bytes the Manager fetches and re-hashes,
5. observes all-Site ``/api/status`` and verifies the PPU-echoed Binding, Image
   identity, every listed step's range / readback evidence and SAFE_OFF.

This module is deliberately NOT a deployment coordinator or execution router.
The PPU Bootstrap coordinator stays the only Bundle install/activation
authority, and the PPU Runtime stays the only Job router, lease owner and
SAFE_OFF/SEALED authority. The Manager never retries a write whose outcome is
unknown, never clears SEALED and never loads FPGA. An OUTCOME_UNKNOWN run
latches the PPU alias until an operator explicitly acknowledges reconciliation.

Start Outcome Reconciliation (docs/architecture/
programming-start-reconciliation-v1.md): every Start carries a Manager-issued
``start_id`` (a run's ``plan_id``, or the ID issued for a Batch). The issue and
the admission are journalled before any answer can be lost, so a Console that
never saw the Start answer can ask, read-only, what became of it.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import secrets
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Collection, Iterable, Mapping
from urllib.parse import quote

from plasma_opf.site_safety import (  # noqa: F401 - re-exported for Receipt readers
    FAILED_SAFE_OFF_VERIFIED, PRE_HARDWARE_DENIED, SITE_SAFETY_SCHEMA, site_safety_class,
)
from plasma_opf import bundle_v3, profile_v2
from plasma_core.enums import JobState
from plasma_core.errors import ErrorCode
from plasma_core.models import new_job_id
from . import production_log, programmer_identity
from .shared_control import SharedControlError, shared_boundary, shared_control_reason
from .bootstrap import (
    PPU_CLASS_MOCK, PPU_CLASS_PHYSICAL, PPU_CLASS_UNKNOWN, BootstrapCredentialError, BootstrapManagerError, BootstrapRequestRefused,
    is_submission,
)
from .client import PPUHTTPError, PPUTransportError
from .customer_routes import CustomerRouteError, CustomerRoutes, parse_frozen
from .machine_auth import ACTOR_PREFIX, Machine, owned

ROUTES_ENV = "PLASMA_PROGRAMMING_ROUTES_ROOT"
ROUTES_RELATIVE = Path("data/opf/programming-routes")
RUN_SCHEMA = "plasma.manager.bundle-programming-run.v1"
PLAN_SCHEMA = "plasma.manager.bundle-programming-plan.v3"
RECEIPT_SCHEMA = "plasma.manager.programming-receipt.v3"
# Job kinds with a PPU backend (C-3 OpenOCD) and a receipt contract. A single
# erase / program / verify is never a Job: it is a step of ``programming``.
PROGRAMMING = bundle_v3.PROGRAMMING
RECEIPT_OPERATIONS = frozenset({PROGRAMMING, "read"})
READ_OUTPUT_MAX_BYTES = 16 * 1024 * 1024
MAX_READ_OUTPUTS_RETAINED = 8
START_SCHEMA = "plasma.manager.programming-start-reconciliation.v1"
VOID_TOKEN = "VOID_UNSTARTED_START"
MAX_STARTS_RETAINED = 256
MAX_PENDING_BATCH_STARTS = 16
#: One machine credential and all of them together; the rest stays for the Owner.
MAX_PENDING_STARTS_PER_MACHINE = 4
MAX_PENDING_MACHINE_STARTS = 12
#: A start that belongs to the Manager and to no PPU (ADR 5.8). It is the
#: record's own statement of scope: the empty ``ppu_alias`` beside it is a
#: rollback placeholder and is never read as a PPU identity or authority.
MANAGER_SCOPE = "manager"
CONFIRM_TOKEN = "PROGRAM"
ACK_TOKEN = "OUTCOME_UNKNOWN_RECONCILED"
UPLOAD_CHUNK_BYTES = 256 * 1024
PLAN_TTL_S = 30 * 60
#: After the Job Timeout the PPU still ends the Programmer, proves SAFE_OFF and
#: writes the Receipt. The Manager waits this much longer before it says UNKNOWN.
JOB_RESULT_MARGIN_S = 120.0
#: The PPU ends an FPGA switch itself after 900 s (600 s of it for the loading) and then
#: writes down how it ended. Before that its "running" is true, so the Manager waits for it.
FPGA_SWITCH_RESULT_S = 960.0
# A single PPU can own every lane of an admitted Batch. Keep this bound
# shared with Batch admission, not a smaller global LRU that evicts live
# Plans while other PPUs are preparing their own Jobs.
MAX_SITES_PER_BATCH = 64
MAX_PLANS_PER_PPU = MAX_SITES_PER_BATCH
#: Bundle v3 and the Resource Set are pure functions of the Route and the
#: bytes, so a Batch walking many Sites behind one Route builds them once.
MAX_BUNDLE_CACHE = 4
#: A Batch lane hands the plan it makes right after admission the PPU state
#: that admission just read (no yield in between). Anything older is re-read.
PLAN_EVIDENCE_MAX_AGE_S = 2.0
MAX_RUNS_RETAINED = 64
#: What the event log keeps of a Run's plan. The rest of the plan (Bundle,
#: Route, Resources, Mock runtime) is Batch- or request-level data that the
#: Job Binding digests; it is not repeated per Run.
PERSISTED_PLAN_FIELDS = ("schema", "plan_id", "ppu_alias", "site_id", "operation",
                         "operations", "execution_owner_id", "job_binding_sha256",
                         "job_binding", "job_key")
#: A person ended the pending ACK of a removed PPU (#1871): never an ACK.
CLOSE_TOKEN = "PPU_REMOVED_FOR_GOOD"
CLOSED_WITHOUT_ACK = "CLOSED_WITHOUT_ACK"
JOB_TERMINAL = frozenset({"success", "failed", "error", "cancelled", "timeout", "aborted"})
RUN_TERMINAL = frozenset({"PASS", "FAIL", "OUTCOME_UNKNOWN", "BLOCKED"})

#: Failure domains. What failed decides who is stopped, and an exception
#: type, an HTTP status or a timeout never decides this on its own.
#:  * ``TARGET_NOT_READY``        - this PPU says, readably, that it cannot be
#:                                  operated now. Block this Target.
#:  * ``TARGET_STATE_UNAVAILABLE``- this PPU's own state cannot be read while
#:                                  nothing has been submitted for it. The
#:                                  doubt is local: block this Target.
#:  * ``TARGET_TRANSACTION_UNKNOWN`` - a Job for this PPU may have been
#:                                  submitted and its result is unknown. Latch
#:                                  this PPU; never resend.
#:  * ``SHARED_CONTROL_FAILURE``  - the Manager's own shared safety control is
#:                                  not usable. Nothing further is submitted,
#:                                  for any PPU.
TARGET_NOT_READY = "TARGET_NOT_READY"
TARGET_STATE_UNAVAILABLE = "TARGET_STATE_UNAVAILABLE"
TARGET_TRANSACTION_UNKNOWN = "TARGET_TRANSACTION_UNKNOWN"
SHARED_CONTROL_FAILURE = "SHARED_CONTROL_FAILURE"


class ProgrammingError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def payload(self) -> dict[str, Any]:
        return {"ok": False, "error": {"code": self.code, "message": self.message}}


class _StepFailure(Exception):
    """Definitive, safe failure: the device state is known (no unknown write)."""

    refusal: Mapping[str, Any] = {}  # the PPU's own reason, for the step record

    def __init__(self, reason: str, outcome: str = "FAIL", *,
                 failure_domain: str = TARGET_NOT_READY) -> None:
        super().__init__(reason)
        self.failure_domain = failure_domain
        self.reason = reason
        self.outcome = outcome


class _EvidenceInvalid(Exception):
    """A Run's evidence line is missing or does not verify: no ACK (CR08)."""


def _refusal(answer: Any) -> dict[str, Any]:
    """The PPU's own reason for a refused request, for the step record."""
    answer = answer if isinstance(answer, dict) else {}
    error = answer.get("error")
    named = error if isinstance(error, dict) else {"code": error}
    found = {key: answer.get(key) or named.get(key) for key in ("code", "message")}
    return {**{key: value[:300] for key, value in found.items() if type(value) is str},
            **{key: answer[key] for key in ("free_bytes", "required_bytes") if type(answer.get(key)) is int}}


class _OutcomeUnknown(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _SubmissionUnanswered(_OutcomeUnknown):
    """The one Job POST got no answer: the PPU may hold the Job or not.

    ``started`` is when the POST began; the Job deadline counts from it.
    """

    def __init__(self, started: float, elapsed_s: float, cause: Exception) -> None:
        super().__init__("JOB_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT")
        self.started = started
        self.elapsed_ms = round(elapsed_s * 1000)
        self.cause = type(cause).__name__


def default_routes_root() -> Path | None:
    """Explicit route root, else the shared Runtime Evidence Root contract.

    Never derived from this module's location (an installed wheel is not a data
    directory); ``None`` makes Programming Routes explicitly unavailable.
    """
    configured = os.environ.get(ROUTES_ENV, "").strip()
    if configured:
        return Path(configured)
    from plasma_web.runtime_evidence_root import default_runtime_evidence_root

    root = default_runtime_evidence_root()
    return None if root is None else root / ROUTES_RELATIVE


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _m0_timing(event: str, **fields: Any) -> None:
    """Opt-in local diagnostics; failure must never affect Job outcomes."""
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
        pass  # no diagnostic may change a programming decision


def _severity(outcome: Any) -> str:
    if outcome == "OUTCOME_UNKNOWN":
        return "ERROR"
    if outcome in ("FAIL", "BLOCKED", "PARTIAL"):
        return "WARN"
    return "INFO"


def _journal_start(record: Mapping[str, Any]) -> dict[str, Any]:
    """One start record as the journal stores it.

    A Batch start carries no PPU (ADR 5.8), and the record says so **in its
    own field**: ``start_scope`` is ``MANAGER_SCOPE`` and is the only thing
    that identifies a canonical start. ``ppu_alias`` is still written as a
    string because a Manager rolled back to a release that predates PR-C
    validates that field's type and would otherwise refuse to start rather
    than read its own journal. That string is a **placeholder, never an
    identity**: it is empty, it is never an alias, it authorises nothing, and
    this release reads it back as "no PPU". A rolled-back reader sees a PPU
    that matches nothing, which is the only safe reading available to it.
    """
    item = dict(record)
    if item.get("ppu_alias") is None:
        item["ppu_alias"] = ""
        item["start_scope"] = MANAGER_SCOPE
    return item


def check_job_timeout(value: object) -> int:
    """The one rule for the Job Timeout, for a Config, a Project and a START."""
    least, most = profile_v2.JOB_TIMEOUT_MIN_S, profile_v2.JOB_TIMEOUT_MAX_S
    if type(value) is not int or not least <= value <= most:
        raise ProgrammingError(422, "job_timeout_invalid",
                               f"job_timeout_s must be an integer from {least} to {most} (seconds)")
    return value


@dataclass
class _Plan:
    plan_id: str
    alias: str
    site: int
    created_monotonic: float
    bundle: bundle_v3.ProgrammingBundle | None
    route: bundle_v3.ProgrammingRoute
    payload: dict[str, Any]
    operation: str
    operations: list[str] | None
    resource_set_sha256: str
    image: bytes | None
    image_asset: dict[str, Any] | None
    binding: dict[str, Any]
    binding_sha256: str
    # Profile v2 inputs the Receipt's expected Execution Plan is rebuilt from.
    resource: dict[str, Any] | None = None
    capabilities: profile_v2.Snapshot | None = None


@dataclass(frozen=True)
class _Prepared:
    """The immutable part of a plan: the request, its Route and its Resources.

    A pure function of the request bytes and the Route files, so one Batch
    computes it once (WO-2 F2 M2) instead of once per Cycle: the Image is
    decoded and hashed once and the Route resolved once. It holds no PPU
    state and authorizes nothing; every plan still reads its PPU, and every
    Cycle still gets its own plan, Binding, start, run and Job.
    """
    spec: dict[str, Any]
    parsed: dict[str, Any]
    routes_fingerprint: str | None
    route: bundle_v3.ProgrammingRoute
    resources: tuple


class BatchPreparation:
    """Holds one Batch's ``_Prepared``; lives exactly as long as that Batch run.

    Reused only for the same request while the Route files are byte-identical
    to the ones it was resolved from; anything else prepares again. Memory
    only: a restarted Manager never inherits it.
    """

    def __init__(self, *, mock: bool = False) -> None:
        self.lock = threading.Lock()
        #: A Mock Batch resolves only Mock Routes; any other Batch never does.
        self.mock = mock
        self.prepared: _Prepared | None = None
        #: How many times this Batch actually prepared (tests / evidence).
        self.preparations = 0


def _words(*parts: Any) -> str:
    """A summary from its present parts (no "None" in a Console line)."""
    return " ".join(str(part) for part in parts
                    if part is not None and part is not False and part != "")


def _run_result_detail(run: "_Run") -> str:
    """RUN.RESULT summary: what the operator reads for one Job."""
    receipt, job = run.receipt or {}, run.job or {}
    job_id = receipt.get("job_id") or job.get("job_id")
    return _words(run.outcome, receipt.get("result_note") and f"— {receipt['result_note']}",
                  run.reason, job_id and f"JOB {job_id}",
                  receipt.get("safe_off_state") and f"SAFE_OFF {receipt['safe_off_state']}")


#: The Flash step fields a Receipt compares, per step (``_Manager._verify``).
STEP_FIELDS = {"erase": ("erase_address", "erase_length"),
               "program": ("write_address", "bytes_written", "image_sha256"),
               "verify": ("verify_address", "bytes_verified", "readback_sha256")}
#: Marks a logged Receipt that holds the Controller verdict only (D5): the
#: rest is the PPU's own Job record, rebuilt from the same group's
#: RUN.EVIDENCE line.
FROM_EVIDENCE = "from_evidence"
#: What ``Run.job`` holds of the PPU's Job. With a verdict Receipt RUN.RESULT
#: logs only its ID and state when RUN.EVIDENCE holds exactly the same values.
JOB_PROGRESS = ("job_id", "state", "stage", "stage_state", "stage_states", "stage_events",
                "attempt", "progress_percent", "bytes_done", "bytes_total")


def _receipt_from_job(verdict: Mapping[str, Any], job: Mapping[str, Any]) -> dict[str, Any]:
    """A full Receipt from the Controller ``verdict`` and the PPU's exact
    Job (RUN.EVIDENCE). It is the Receipt ``_verify`` built whenever the
    expected values are the ones the PPU proved it ran: a Receipt is only
    logged as a verdict when this rebuilds it exactly."""
    result = job.get("result") if isinstance(job.get("result"), dict) else {}
    details = result.get("details") if isinstance(result.get("details"), dict) else {}
    source = details.get(job.get("operation"))
    source = source if isinstance(source, dict) else {}
    steps = source.get("steps") if isinstance(source.get("steps"), dict) else {}
    echo = job.get("job_binding") if isinstance(job.get("job_binding"), dict) else {}
    original = (job.get("original_job_binding")
                if isinstance(job.get("original_job_binding"), dict) else {})
    # A read Job has no Flash steps (``operations`` is None).
    operations = (original.get("operations") if original.get("operation") != "read"
                  and isinstance(original.get("operations"), list) else None)
    observed_steps = None
    if operations is not None:
        observed_steps = {}
        for name in operations:
            step = steps.get(name) if isinstance(steps.get(name), dict) else {}
            keys = STEP_FIELDS.get(name, ())
            if name == "erase" and operations == ["erase"]:
                keys += ("blank_verified", "bytes_verified")
            observed_steps[name] = (dict(step) if "image_plan" in source
                                    else {key: step.get(key) for key in keys})
    verify = steps.get("verify") if isinstance(steps.get("verify"), dict) else {}
    checked = operations is not None and "verify" in operations
    receipt = {
        "job_id": job.get("job_id"), "job_state": job.get("state"),
        "site_id": job.get("site_id"), "operation": job.get("operation"),
        "operations": operations,
        "observed_operations": source.get("operations") if observed_steps is not None else None,
        "target": original.get("icpn"), "ppu_id": original.get("ppu_id"),
        "observed_image_sha256": result.get("image_sha256"),
        "observed_image_size": result.get("image_size"),
        "readback_sha256": verify.get("readback_sha256") if checked else None,
        "bytes_verified": verify.get("bytes_verified") if checked else None,
        "observed_steps": observed_steps, "range": original.get("range"),
        "expected_resource_set_sha256": original.get("resource_set_sha256"),
        "observed_resource_set_sha256": echo.get("resource_set_sha256"),
        "expected_job_binding_sha256": bundle_v3.sha256_hex(bundle_v3.canonical_json(original)),
        "observed_job_binding_sha256": echo.get("job_binding_sha256"),
        "expected_image_asset_sha256": original.get("image_asset_sha256"),
        "observed_image_asset_sha256": echo.get("image_asset_sha256"),
        "observed_profile_snapshot_sha256": echo.get("profile_snapshot_sha256"),
        "observed_provider_capabilities_sha256": echo.get("provider_capabilities_sha256"),
        "observed_execution_plan_sha256": echo.get("execution_plan_sha256"),
        "observed_target_finalization": echo.get("target_finalization"),
        "active_asset_set_sha256": echo.get("asset_set_sha256"),
        "active_generation": echo.get("generation"),
        "attempts": result.get("attempts"), "error": result.get("error"),
        "elapsed_ms": result.get("elapsed_ms"),
    }
    # The evidence exists only for a confirmed Job: what was expected is
    # what the PPU proved it ran.
    for name in ("profile_snapshot_sha256", "provider_capabilities_sha256",
                 "execution_plan_sha256", "image_sha256", "image_size"):
        receipt[f"expected_{name}"] = receipt[f"observed_{name}"]
    receipt["expected_steps"] = observed_steps
    if "image_plan" in source:
        receipt["image_plan"] = source["image_plan"]
    receipt.update((key, value) for key, value in verdict.items() if key != FROM_EVIDENCE)
    return receipt


def _receipt_verdict(receipt: Mapping[str, Any], job: Mapping[str, Any]) -> dict[str, Any]:
    """What RUN.RESULT logs as its Receipt (D5): the Controller verdict when
    the PPU's Job rebuilds the rest exactly, otherwise the whole Receipt."""
    rebuilt = _receipt_from_job({}, job)
    verdict = {key: value for key, value in receipt.items()
               if key not in rebuilt or rebuilt[key] != value}
    if set(rebuilt) - set(receipt) or _receipt_from_job(verdict, job) != dict(receipt):
        return dict(receipt)
    return {**verdict, FROM_EVIDENCE: True}


@dataclass
class _Run:
    run_id: str
    alias: str
    site: int
    plan: dict[str, Any]
    state: str = "accepted"
    outcome: str | None = None
    reason: str | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    steps: list[dict[str, Any]] = field(default_factory=list)
    activation: dict[str, Any] = field(default_factory=dict)
    job: dict[str, Any] | None = None
    receipt: dict[str, Any] | None = None
    job_submission_count: int = 0
    acknowledged: bool = False
    #: A Batch-owned Run stays retained until its lane consumed it (PERF-03R
    #: B05). PPU evidence ACK only retires PPU Status evidence, never this.
    lane_released: bool = False
    #: Where this Run's PPU evidence line is (CR08): file, offset, length,
    #: seq and its sha256, as the log recorded it.
    evidence_ref: dict[str, Any] | None = None
    #: The event log closed this Run (memory only): nothing more is logged
    #: about it and a restart does not load it.
    closed: bool = False
    #: When an ACK replay last left this Run's ACK pending (memory only).
    ack_tried_at: float = 0.0
    #: The evidence failure RUN.EVIDENCE_INVALID last logged (memory only).
    evidence_invalid: str | None = None
    #: The exact Receipt that ended this Job, until it is logged (memory only).
    exact_receipt: dict[str, Any] | None = None
    #: What the PPU recorded for this UNKNOWN Job, as last read (memory only;
    #: the acknowledgement logs it). It never changes the outcome.
    ppu_record: dict[str, Any] | None = None

    @property
    def lane_held(self) -> bool:
        return bool(self.plan.get("execution_owner_id")) and not self.lane_released

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": RUN_SCHEMA, "run_id": self.run_id, "ppu_alias": self.alias,
            "site_id": self.site, "plan": self.plan, "state": self.state,
            "outcome": self.outcome, "reason": self.reason,
            "created_at": self.created_at, "updated_at": self.updated_at,
            "steps": list(self.steps), "activation": dict(self.activation),
            "job": self.job, "receipt": self.receipt,
            "job_submission_count": self.job_submission_count,
            "auto_retry": "DISABLED", "acknowledged": self.acknowledged,
        }

    def journal_dict(self) -> dict[str, Any]:
        # Live progress belongs to RAM: only the Job ID and state are logged
        # before the Job is terminal.
        data = self.as_dict()
        del data["auto_retry"]
        data["plan"] = {key: self.plan[key] for key in PERSISTED_PLAN_FIELDS if key in self.plan}
        job = data["job"]
        if isinstance(job, dict) and job.get("state") not in JOB_TERMINAL:
            data["job"] = {key: job[key] for key in ("job_id", "state") if key in job}
        receipt = data["receipt"]
        if isinstance(receipt, dict):
            # ACK progress and the evidence digest are logged as their own
            # events (RUN.EVIDENCE, RUN.ACKED), not as receipt rewrites.
            data["receipt"] = {key: value for key, value in receipt.items() if key not in (
                "controller_debug_sha256", "evidence_ack")}
        data["lane_released"] = self.lane_released
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "_Run":
        run = cls(run_id=str(data["run_id"]), alias=str(data["ppu_alias"]),
                  site=int(data["site_id"]), plan=dict(data.get("plan") or {}))
        for name in ("state", "outcome", "reason", "created_at", "updated_at",
                     "job", "receipt"):
            setattr(run, name, data.get(name))
        run.steps = list(data.get("steps") or [])
        run.activation = dict(data.get("activation") or {})
        run.job_submission_count = int(data.get("job_submission_count") or 0)
        run.acknowledged = bool(data.get("acknowledged"))
        run.lane_released = bool(data.get("lane_released"))
        ref = data.get("evidence_ref")
        run.evidence_ref = dict(ref) if isinstance(ref, dict) else None
        if isinstance(run.receipt, dict):
            run.receipt = dict(run.receipt)
            if run.evidence_ref is not None:
                run.receipt["controller_debug_sha256"] = run.evidence_ref.get("sha256")
            if data.get("evidence_ack"):
                run.receipt.update(evidence_ack_pending=False, evidence_ack=data["evidence_ack"])
        return run


def _strict_base64(value: object, field: str = "image") -> bytes:
    if type(value) is not str or not value:
        raise ProgrammingError(400, f"{field}_invalid", f"{field}_base64 is required")
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError) as exc:
        raise ProgrammingError(400, f"{field}_invalid",
                               f"{field}_base64 is not strict base64") from exc



#: Structured C-3 Site Worker safety evidence: one shared judgment
#: (plasma_opf.site_safety), also used by the PPU Runtime.
#: A Run whose Job the Site Worker refused before any hardware access.
SITE_DENIED_BEFORE_HARDWARE = "SITE_DENIED_BEFORE_HARDWARE"
#: The same proof of an untouched Site, when the Image itself was refused: the
#: operator must decide about the file, so Continue cannot help and none waits.
TRUNCATION_REQUIRED = "TRUNCATION_REQUIRED"
IMAGE_REFUSALS = frozenset({TRUNCATION_REQUIRED, "IMAGE_HEX_REFUSED",
                            "TRUNCATION_APPROVAL_UNEXPECTED"})
#: Receipt ``safe_off_state``: what is known about the Site's end state,
#: kept apart from the programming result.
SAFE_OFF_VERIFIED = "VERIFIED"
SAFE_OFF_NOT_TOUCHED = "NOT_TOUCHED"
SAFE_OFF_NOT_VERIFIED = "NOT_VERIFIED"




def unknown_blocks(unknown_site: int, unknown_owner: str | None,
                   site: int | None, owner_id: str | None) -> bool:
    """Whether an unacknowledged OUTCOME_UNKNOWN blocks new work on ``site``.

    Its own Site: always, the operator has to deal with that DUT. The rest of
    the PPU: until another Batch asks. That Batch runs only under a new
    Reservation, which the PPU grants only after it proved its hardware safe.
    Work without a Batch has no such proof.
    """
    return (site is None or site == unknown_site or unknown_owner is None
            or owner_id is None or owner_id == unknown_owner)


def _job_site_safety(run: _Run, plan: _Plan, job: Mapping[str, Any],
                     result: Mapping[str, Any], binding_confirmed: bool) -> str | None:
    """The trusted safety class of ONE refused Job of this Run, or None.

    Beyond the Worker statement itself: the PPU Job is this Run's single
    terminal attempt, every identity (Job, Site, operation) agrees across the
    Job, its result and its error, and the PPU echoed the planned Binding.
    """
    error = result.get("error")
    context = error.get("context") if isinstance(error, dict) else None
    job_id = job.get("job_id")
    if not (isinstance(error, dict) and isinstance(context, dict)
            and binding_confirmed
            and job.get("state") in ("failed", "error", "cancelled", "timeout")
            and result.get("state") == job.get("state")
            and type(result.get("attempts")) is int and result.get("attempts") == 1
            and type(job_id) is str and error.get("job_id") == job_id
            and job.get("site_id") == run.site and error.get("site_id") == run.site
            and job.get("operation") == plan.operation):
        return None
    return site_safety_class(context, job_id=job_id, site_id=run.site,
                             operation=plan.operation)


def _site_worker_failure(run: _Run, plan: _Plan, job: Mapping[str, Any],
                         result: Mapping[str, Any]) -> dict[str, Any]:
    """The Site Worker result of ONE definite FAIL of this Job, or ``{}``.

    The C-3 Site Worker reports a FAIL with its SAFE_OFF observation in the
    PPU Job error (``context.site_worker_result``), not in ``details``. It is
    used only when every identity matches and nothing marks the outcome as
    unknown; a failed session close replaces this error with one that carries
    no Site Worker result, so a present one means the release was confirmed.
    """
    error = result.get("error")
    context = error.get("context") if isinstance(error, dict) else None
    worker = context.get("site_worker_result") if isinstance(context, dict) else None
    if not isinstance(worker, dict):
        return {}
    job_id = job.get("job_id")
    trusted = (job.get("state") in ("failed", "error") and result.get("state") == job.get("state")
               and type(result.get("attempts")) is int and result.get("attempts") == 1
               and not context.get("outcome_unknown")
               and type(job_id) is str and context.get("job_id") == job_id
               and error.get("job_id") == job_id
               and job.get("site_id") == run.site and error.get("site_id") == run.site
               and context.get("site_id") == run.site
               and job.get("operation") == plan.operation
               # Historical error contexts may omit the operation.
               and context.get("operation", plan.operation) == plan.operation
               and type(worker.get("site")) is int and worker.get("site") == run.site
               and worker.get("operation") == plan.operation
               and worker.get("result") == "FAIL"
               and type(worker.get("safe_off")) is bool)
    return dict(worker) if trusted else {}


def _ppu_record(state: str, reason: str | None = None, **facts: Any) -> dict[str, Any]:
    """RECORDED (this exact Job, proven), NO_PROOF or NOT_READ."""
    return {"state": state, "reason": reason, "job_state": None, "safe_off_state": None,
            "receipt_sha256": None, "read_at": _now(), **facts}


def _judge_unknown_receipt(run: _Run, job: object) -> dict[str, Any]:
    """What one PPU Receipt says about this UNKNOWN Run, for the operator.

    Judged only with what the Manager still holds after a restart. Anything
    that is not exactly this Run's one ended attempt proves nothing.
    """
    if not isinstance(job, dict):
        return _ppu_record("NO_PROOF", "RECEIPT_NOT_CONFIRMED")
    digest = production_log.record_digest(job)
    binding_sha = run.plan.get("job_binding_sha256")
    operation, job_id = run.plan.get("operation"), (run.job or {}).get("job_id")
    result = job.get("result") if isinstance(job.get("result"), dict) else {}
    echo = job.get("job_binding") if isinstance(job.get("job_binding"), dict) else {}
    original = job.get("original_job_binding")
    if not (type(job_id) is str and job.get("job_id") == job_id and result.get("job_id") == job_id
            and job.get("state") in JOB_TERMINAL and result.get("state") == job["state"]
            and job.get("site_id") == run.site and result.get("site_id") == run.site
            and job.get("operation") == operation
            and type(result.get("attempts")) is int and result["attempts"] == 1
            and binding_sha is not None and echo.get("job_binding_sha256") == binding_sha
            and isinstance(original, dict)
            and bundle_v3.sha256_hex(bundle_v3.canonical_json(original)) == binding_sha
            # The same echo fields as ``_verify``: a contradictory Receipt proves nothing.
            and all(echo.get(key) == original.get(key) for key in (
                "resource_set_sha256", "image_asset_sha256", "operation", "operations",
                "range", "site_id", "ppu_id"))):
        return _ppu_record("NO_PROOF", "RECEIPT_NOT_CONFIRMED", receipt_sha256=digest)
    details = result.get("details") if isinstance(result.get("details"), dict) else {}
    evidence = details.get(operation) if isinstance(details.get(operation), dict) else {}
    plan: Any = SimpleNamespace(operation=operation)
    failure = {} if evidence else _site_worker_failure(run, plan, job, result)
    safety = (None if evidence or failure
              else _job_site_safety(run, plan, job, result, True))
    verified = ((failure or evidence).get("safe_off") is True
                or safety == FAILED_SAFE_OFF_VERIFIED)
    return _ppu_record(
        "RECORDED", job_state=job["state"], receipt_sha256=digest,
        safe_off_state=(SAFE_OFF_VERIFIED if verified
                        else SAFE_OFF_NOT_TOUCHED if safety == PRE_HARDWARE_DENIED
                        else SAFE_OFF_NOT_VERIFIED))


def serves(route: bundle_v3.ProgrammingRoute, ppu_class: str) -> bool:
    """A Mock Route for a proven Mock PPU, any other Route for a proven physical one."""
    return ppu_class == (PPU_CLASS_MOCK if route.target["platform"] == PPU_CLASS_MOCK
                         else PPU_CLASS_PHYSICAL)

class BundleProgrammingWorkflow:
    def __init__(
        self,
        *,
        coordinator: Any,
        registry: Any,
        gateway_client_factory: Callable[[str, float], Any],
        gate: Any,
        request_timeout_s: float,
        routes_root: Path | None = None,
        journal_path: Path | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        spawn: Callable[[Callable[[], None]], None] | None = None,
        deployment_deadline_s: float = 300.0,
        job_deadline_s: float | None = None,
        poll_interval_s: float = 1.0,
        job_poll_interval_s: float | None = 1.0,
        status_observer: Any | None = None,
        established: bool = False,
    ) -> None:
        #: This Controller was used before: a missing log is a loss (#1950).
        self.established = established
        self.coordinator = coordinator
        self.registry = registry
        self.gateway_client_factory = gateway_client_factory
        self.status_observer = status_observer
        self.gate = gate
        self.request_timeout_s = request_timeout_s
        self.routes_root = routes_root
        self.customer_routes = CustomerRoutes(journal_path)
        self.journal_path = journal_path
        self.sleep = sleep
        self.monotonic = monotonic
        self.utc_ms: Callable[[], float] = lambda: time.time() * 1000
        self.spawn = spawn or (lambda target: threading.Thread(
            target=target, name="plasma-bundle-programming", daemon=True).start())
        self.deployment_deadline_s = deployment_deadline_s
        self.job_deadline_s = job_deadline_s
        self.poll_interval_s = poll_interval_s
        # Job and deployment status share the one-second observation cadence.
        # None keeps the general interval (tests that drive one fake clock).
        self.job_poll_interval_s = (poll_interval_s if job_poll_interval_s is None
                                    else job_poll_interval_s)
        self._lock = threading.RLock()
        # Volatile by design: a restarted Manager ends the Batch from its
        # journal; it never trusts or resumes an old Runtime reservation.
        self._batch_resources: dict[tuple[str, str], dict[str, Any]] = {}
        # Batch lanes remain independent. This only gathers simultaneously
        # ready submissions for one PPU command; no Site waits indefinitely.
        self._submission_lock = threading.Lock()
        self._submission_groups: dict[tuple[str, str, str, str, str, str], dict[str, Any]] = {}
        self.submission_gather_window_s = 0.075
        self.submission_follower_deadline_s = max(request_timeout_s, 18.0) + 15.0
        self._journal_failure: str | None = None
        self._control_failure: str | None = None
        #: The unified Controller production log (PERF-04-01): the one durable
        #: source of the Run/Start working set, history and console.
        self.production_log: production_log.ProductionLog | None = None
        self.shared_control_gate = None
        self._plans: dict[str, _Plan] = {}
        self._bundle_cache: dict[tuple, tuple] = {}
        #: How many times a Bundle / Resource Set was actually built. A Batch
        #: over several Sites of one PPU must not move this more than once.
        self._bundle_builds = 0
        self._bundle_build_lock = threading.Lock()
        self._runs: dict[str, _Run] = {}
        self._read_outputs: dict[str, bytes] = {}
        # Start admission records (journalled) and the Batch start IDs that
        # may still be admitted (memory only, like plans: a restart ends them).
        self._starts: dict[str, dict[str, Any]] = {}
        #: Runs whose evidence ACK is being sent now. Such an ACK is not yet a
        #: backlog, and is never sent twice concurrently.
        self._ack_inflight: set[str] = set()
        #: Runs whose evidence this process just wrote with their RESULT; their
        #: first ACK sends it without re-reading (R-EV2). Never persisted.
        self._fresh_evidence: set[str] = set()
        #: Batch start IDs that may still be admitted, by issue time. A Batch
        #: start is Manager-owned and carries no PPU (PR-C, ADR 5.8): the
        #: token is an idempotency guard, never an authority.
        self._pending_batch_starts: dict[str, float] = {}
        # Controller-local Programming Profiles (SQLite Catalog DB, Phase 3).
        from .programming_profiles import ProgrammingProfileService
        self.profiles = ProgrammingProfileService(self)
        # Official Configs, FPGA Images and Projects (#2052).
        from .programming_projects import ProjectService
        self.projects = ProjectService(self, journal_path)
        self._load_journal()

    # ------------------------------------------------------------------ journal
    def _load_journal(self) -> None:
        """Load the working set from the production log (PERF-04-01), the
        only Controller persistence. Legacy journals are never read."""
        if self.journal_path is None:
            return
        try:
            production_log.refuse_legacy_state(self.journal_path.parent, self.journal_path)
        except production_log.ProductionLogError as exc:
            raise RuntimeError(f"Refusing to start: {exc}") from exc
        try:
            log = production_log.ProductionLog(
                self.journal_path.parent / production_log.DIRECTORY_NAME,
                established=self.established)
        except production_log.ProductionLogError as exc:
            raise RuntimeError(f"Production log is unrecoverable; refusing to start: {exc}") from exc
        self.production_log = log
        self._load_records({"runs": list(log.entities("run").values()),
                            "starts": list(log.entities("start").values())},
                           tail_uncertain=log.tail_uncertain)

    def _rebuild_receipt(self, run: _Run) -> None:
        """A loaded Run's Receipt from its verdict and its evidence line (D5).
        Evidence that cannot be read or does not verify rebuilds nothing:
        the Receipt then lacks the Job identity and is never trusted (no
        Retry release, no ACK)."""
        receipt = run.receipt
        if not isinstance(receipt, dict) or not receipt.pop(FROM_EVIDENCE, False):
            return
        ref = run.evidence_ref or {}
        try:
            record = self.production_log.read_record(ref["file"], ref["offset"], ref["length"])
            evidence = record["data"]["evidence"]
            if (record["seq"] != ref["seq"] or evidence.get("run_id") != run.run_id
                    or production_log.record_digest(evidence) != ref["sha256"]):
                raise ValueError("evidence identity or digest mismatch")
            run.receipt = _receipt_from_job(receipt, evidence["job"])
            if set(run.job or ()) == {"job_id", "state"}:
                run.job = {k: evidence["job"].get(k) for k in JOB_PROGRESS}
        except (AttributeError, KeyError, TypeError, ValueError,
                production_log.ProductionLogError):
            return

    def _load_records(self, data: Any, *, tail_uncertain: bool = False) -> None:
        interrupted = []
        try:
            runs = data.get("runs") if isinstance(data, dict) else None
            for item in runs or []:
                run = _Run.from_dict(item)
                self._rebuild_receipt(run)
                if run.outcome is None:
                    run.state = "finished"
                    if run.job is None and not tail_uncertain:
                        # R3: the Job POST follows the durable RUN.INTENT; a
                        # Run without one in a cleanly ended log never sent it.
                        run.outcome = "BLOCKED"
                        run.reason = "MANAGER_RESTARTED_BEFORE_SUBMISSION"
                    else:
                        # Manager stopped mid-run (or the log tail is not
                        # provably uncommitted): device-side outcome is unknown.
                        run.outcome = "OUTCOME_UNKNOWN"
                        run.reason = ("RECOVERY_TAIL_UNCERTAIN" if tail_uncertain
                                      else "MANAGER_RESTARTED_DURING_RUN")
                    interrupted.append(run)
                self._runs[run.run_id] = run
            starts = data.get("starts") if isinstance(data, dict) else None
            for item in starts or []:
                if (type(item["start_id"]) is not str or type(item["ppu_alias"]) is not str
                        or item["kind"] not in ("run", "batch")
                        or item["state"] not in ("ISSUED", "CONSUMED", "VOIDED")):
                    raise ValueError("start record")
                record = dict(item)
                canonical = (record.get("start_scope") == MANAGER_SCOPE
                             or record["ppu_alias"] == "")
                if canonical:
                    # Manager-scoped: no PPU, and the placeholder is never
                    # allowed to become one. A run start always has a real
                    # PPU, so one claiming this scope is a broken record.
                    if record["kind"] != "batch" or record["ppu_alias"] != "":
                        raise ValueError("start record")
                    record["ppu_alias"] = None
                    record["start_scope"] = MANAGER_SCOPE
                elif not record["ppu_alias"]:
                    raise ValueError("start record")
                self._starts[item["start_id"]] = record
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError("Bundle programming journal is unreadable; refusing to start") from exc
        if interrupted:
            with self._lock:
                self._emit_locked([self._run_event(
                    run, "RUN.RESULT", _run_result_detail(run),
                    fields=("state", "outcome", "reason")) for run in interrupted])

    # --------------------------------------------------------- event log
    def _emit_locked(self, events: list[dict[str, Any]], *,
                     barrier: bool = False) -> list[dict[str, Any]]:
        """Append events (lock held). A failure latches: nothing new starts."""
        if self.production_log is None or not events:
            return []
        for item in list(events):
            data = item["data"]
            if data.get("entity") == "run" and data.get("close"):
                start = self._settle_run_start(self._runs.get(data["key"]))
                if start is not None:
                    events.append(start)
        try:
            return self.production_log.append(events, barrier=barrier)
        except Exception as exc:
            self._journal_failure = f"RUN_JOURNAL_{type(exc).__name__}"
            raise

    @staticmethod
    def _run_closable(run: _Run) -> bool:
        """R-RUN-CLOSE: terminal, any UNKNOWN acknowledged, ACK resolved and
        (Batch-owned) consumed by its lane. Only then may it leave the log's
        open set; nothing about it is logged afterwards."""
        return (run.outcome is not None
                and not (run.outcome == "OUTCOME_UNKNOWN" and not run.acknowledged)
                and not (isinstance(run.receipt, dict)
                         and run.receipt.get("evidence_ack_pending") is True)
                and not run.lane_held)

    def _run_event(self, run: _Run, name: str, detail: str, *, new: bool = False,
                   fields: Iterable[str] = (), severity: str | None = None,
                   **extra: Any) -> dict[str, Any]:
        """One Run event: the entity change it carries is named, never diffed."""
        data: dict[str, Any] = dict(extra)
        if name == "RUN.RESULT":
            exact, run.exact_receipt = run.exact_receipt, None  # an ACK retry reads the PPU
            if exact is not None:
                data["ppu_job"] = exact  # no RUN.EVIDENCE holds it: never a base for an ACK
        if not run.closed:
            data.update(entity="run", key=run.run_id)
            current = run.journal_dict()
            if new:
                data["new"] = current
            else:
                data["set"] = {name_: current[name_] for name_ in fields}
                if self._run_closable(run):
                    data["close"] = run.closed = True
        return production_log.event(
            name, f"RUN {run.run_id} PPU {run.alias} SITE {run.site} {detail}",
            category="PPU", severity=severity or _severity(run.outcome), **data)

    def _start_event(self, start_id: str, name: str, *, new: bool = False,
                     fields: Iterable[str] = ()) -> dict[str, Any]:
        record = _journal_start(self._starts[start_id])
        data: dict[str, Any] = {"entity": "start", "key": start_id}
        if new:
            data["new"] = record
        else:
            data["set"] = {field: record.get(field) for field in fields}
        outcome = record.get("outcome")
        return production_log.event(
            name, f"START {start_id} {str(record.get('kind', '')).upper()} {record.get('state')}"
            + (f" {outcome}" + (f" {record['reason']}" if record.get("reason") else "")
               if outcome else ""),
            category="USR", **data)

    def _settle_run_start(self, run: _Run | None) -> dict[str, Any] | None:
        """START.SETTLED for the external start of a Run that closes: its
        outcome stays reconcilable after the Run leaves memory (lock held)."""
        if run is None:
            return None
        return self._settle_start_locked(run.plan.get("plan_id"), run.outcome, run.reason)

    def _settle_start_locked(self, start_id: Any, outcome: str | None,
                             reason: str | None) -> dict[str, Any] | None:
        record = self._starts.get(start_id) if type(start_id) is str else None
        if record is None or record.get("state") != "CONSUMED" or record.get("outcome"):
            return None
        record.update(outcome=outcome, reason=reason, updated_at=_now())
        return self._start_event(start_id, "START.SETTLED", fields=("outcome", "reason"))

    def settle_start(self, start_id: Any, outcome: str | None,
                     reason: str | None) -> dict[str, Any] | None:
        """START.SETTLED for a finished Batch's start (the caller appends it)."""
        with self._lock:
            return self._settle_start_locked(start_id, outcome, reason)

    def _retain_locked(self) -> list[dict[str, Any]]:
        """Bounded memory: keep active, protected and the latest terminal
        Runs, and the latest start records. Returns START.CLOSED events for
        start records that leave the bounded set (the caller appends them)."""
        protected = [r for r in self._runs.values() if not r.closed]
        terminal = sorted((r for r in self._runs.values() if r.closed),
                          key=lambda r: r.created_at)[-MAX_RUNS_RETAINED:]
        keep = {r.run_id for r in protected + terminal}
        for run_id in [r for r in self._runs if r not in keep]:
            del self._runs[run_id]
        events = []
        excess = len(self._starts) - MAX_STARTS_RETAINED
        # A start that can still be used keeps its record (it names its owner);
        # voided ones leave first, so no client can push out others' outcomes.
        for stale in [] if excess <= 0 else sorted(
                (s for s in self._starts.values() if s["start_id"] not in self._pending_batch_starts),
                key=lambda s: (s["state"] != "VOIDED", s["issued_at"]))[:excess]:
            # A dropped record is never read as "not accepted": an unrecorded
            # start_id reconciles to OUTCOME_UNKNOWN.
            del self._starts[stale["start_id"]]
            events.append(production_log.event(
                "START.CLOSED", f"START {stale['start_id']} retention", category="USR",
                entity="start", key=stale["start_id"], close=True))
        return events

    def flush_log(self) -> bool:
        """Make pending event-log lines durable (poller round, CR09)."""
        log = self.production_log
        return False if log is None else log.flush_pending()

    def storage_refusal(self) -> str | None:
        """Capacity protection: why new work must not start, or None."""
        log = self.production_log
        return None if log is None else log.admission_refusal()

    def release_lane_runs(self, owner_id: str | None = None, *,
                          run_ids: Collection[str] | None = None,
                          active_owners: Collection[str] = ()) -> None:
        """The owning Batch consumed and archived these terminal Runs.

        Only then may they close. Active Runs are never released;
        ACK-pending and OUTCOME_UNKNOWN Runs stay open on their own.
        ``active_owners`` keeps every Run of a still-running Batch.
        """
        with self._lock:
            events = []
            for run in self._runs.values():
                owner = run.plan.get("execution_owner_id")
                if (not run.lane_held or run.outcome is None or owner in active_owners
                        or (owner_id is not None and owner != owner_id)
                        or (run_ids is not None and run.run_id not in run_ids)):
                    continue
                run.lane_released = True
                events.append(self._run_event(run, "RUN.LANE_RELEASED", "lane released",
                                              fields=("lane_released",), severity="INFO"))
            self._emit_locked(events)
            self._emit_locked(self._retain_locked())

    def _update(self, run: _Run, *, persist: bool = True,
                evidence: dict[str, Any] | None = None, **changes: Any) -> None:
        """Change a Run. ``persist`` logs the change; a terminal change
        (RUN.RESULT, B2a) is a barrier that also logs the Run's steps and Job,
        grouped with its ``evidence`` line (B2b) when there is one."""
        with self._lock:
            for key, value in changes.items():
                setattr(run, key, value)
            run.updated_at = _now()
            if persist:
                fields = list(changes)
                if "outcome" in changes:
                    fields += [f for f in ("state", "steps", "job") if f not in fields]
                name = "RUN.RESULT" if "outcome" in changes else "RUN.UPDATE"
                detail = (_run_result_detail(run) if "outcome" in changes
                          else " ".join(sorted(changes)))
                events = [self._run_event(run, name, detail, fields=fields)]
                change = events[0]["data"].get("set") or {}
                if evidence and isinstance(change.get("receipt"), dict):
                    # D5: the evidence in this group holds the PPU's record.
                    exact = evidence["data"]["evidence"]["job"]
                    change["receipt"] = _receipt_verdict(change["receipt"], exact)
                    if (change["receipt"].get(FROM_EVIDENCE)
                            and change["job"] == {k: exact.get(k) for k in JOB_PROGRESS}):
                        change["job"] = {k: exact[k] for k in ("job_id", "state")}
                written = self._emit_locked(events + ([evidence] if evidence else []),
                                            barrier="outcome" in changes)
                if evidence:
                    self._bind_evidence(run, written[1])
                    self._fresh_evidence.add(run.run_id)
                self._emit_locked(self._retain_locked())

    def _step(self, run: _Run, name: str, result: str, *, persist: bool = True, **detail: Any) -> None:
        """Record a step in memory; steps are logged with the Run's result."""
        del persist
        with self._lock:
            run.steps.append({"step": name, "result": result, "at": _now(), **detail})
            run.updated_at = _now()

    # ------------------------------------------------------------------ helpers
    def _record(self, alias: str):
        with shared_boundary("PROGRAMMING_REGISTRY_READ"):
            record = self.registry.record_by_alias(alias)
        if record is None:
            raise ProgrammingError(404, "ppu_not_found", "configured PPU alias was not found")
        return record

    def _observed_at(self, alias: str, endpoint: str) -> bool:
        """A removed PPU keeps its ACK pending; it never fails another PPU's observation."""
        record = self.registry.record_by_alias(alias)
        return record is not None and record.endpoint == endpoint

    def _require_commissioned(self, alias: str):
        record = self._record(alias)
        if getattr(record, "lifecycle", None) != "commissioned":
            raise ProgrammingError(409, "ppu_not_enabled",
                                   "PPU must complete Validate & Enable before programming")
        return record

    def ppu_class(self, alias: str) -> str:
        """Mock / physical / unknown, as the enrolled device proved it (M2)."""
        credentials = getattr(self.coordinator, "credentials", None)
        if credentials is None:
            return PPU_CLASS_UNKNOWN
        with shared_boundary("PROGRAMMING_CLASS_READ"):
            return credentials.ppu_class(alias)

    def _routes_dir(self) -> Path:
        root = self.routes_root if self.routes_root is not None else default_routes_root()
        if root is None:
            raise bundle_v3.BundleBuildError("ROUTE_ROOT_UNAVAILABLE")
        return root

    def routes(self) -> tuple[bundle_v3.ProgrammingRoute, ...]:
        try:
            return bundle_v3.load_routes(self._routes_dir())
        except (bundle_v3.BundleBuildError, ValueError) as exc:
            raise ProgrammingError(503, "programming_routes_unavailable",
                                   f"Programming Routes are unavailable: {exc}") from exc

    def _routes_fingerprint(self) -> str:
        """SHA256 over every Route file's name and bytes (no parsing).

        What a prepared Route was resolved from; any byte changed, added or
        removed makes a Batch prepare again. Content, never a stat tuple.
        """
        try:
            root = self._routes_dir()
            digest = hashlib.sha256()
            for path in sorted(root.glob("*.json")):
                raw = path.read_bytes()
                digest.update(path.name.encode("utf-8") + b"\0"
                              + len(raw).to_bytes(8, "big") + raw)
            return digest.hexdigest()
        except (bundle_v3.BundleBuildError, OSError, ValueError) as exc:
            raise ProgrammingError(503, "programming_routes_unavailable",
                                   f"Programming Routes are unavailable: {exc}") from exc

    def _gateway_get(self, client: Any, path: str) -> dict[str, Any]:
        if (path == "/api/status" and self.status_observer is not None
                and isinstance(getattr(client, "endpoint", None), str)):
            return self.status_observer.observe_status(
                client.endpoint, lambda: self._gateway_get_direct(client, path))
        return self._gateway_get_direct(client, path)

    def _gateway_get_direct(self, client: Any, path: str) -> dict[str, Any]:
        try:
            status, _headers, body = client.relay(
                "GET", path, headers={"Accept": "application/json"}, body=None,
                timeout_s=self.request_timeout_s, max_response_bytes=1024 * 1024)
        except (PPUHTTPError, TimeoutError, ConnectionError) as exc:
            raise _StepFailure(f"PPU_STATE_UNREADABLE_{type(exc).__name__}", outcome="BLOCKED",
                               failure_domain=TARGET_STATE_UNAVAILABLE) from exc
        if status != 200:
            raise _StepFailure(f"GATEWAY_READ_HTTP_{status}")
        try:
            value = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            raise _StepFailure("GATEWAY_RESPONSE_INVALID",
                               failure_domain=TARGET_STATE_UNAVAILABLE) from exc
        if not isinstance(value, dict):
            raise _StepFailure("GATEWAY_RESPONSE_INVALID")
        return value

    def _readiness(self, client: Any, site: int, site_interface: str | None,
                   execution_owner_id: str | None = None, alias: str | None = None) -> dict[str, Any]:
        started = self.monotonic() if os.environ.get("PLASMA_M0_TIMING") == "1" else None
        try:
            return self._readiness_checked(client, site, site_interface, execution_owner_id, alias)
        finally:
            if started is not None:
                _m0_timing("manager_readiness", site_id=site,
                           execution_owner_id=execution_owner_id,
                           duration_ms=round((self.monotonic() - started) * 1000, 3))

    def _readiness_checked(self, client: Any, site: int, site_interface: str | None,
                           execution_owner_id: str | None, alias: str | None) -> dict[str, Any]:
        get_started = self.monotonic() if os.environ.get("PLASMA_M0_TIMING") == "1" else None
        try:
            status = self._gateway_get(client, "/api/status")
        finally:
            if get_started is not None:
                _m0_timing("manager_readiness_http", site_id=site, endpoint="site_status",
                           duration_ms=round((self.monotonic() - get_started) * 1000, 3))
        return self._site_ready(status, site, site_interface, execution_owner_id, alias)

    def release_pending(self, alias: str, site: int, execution_owner_id: str) -> bool:
        """Whether ``/api/node`` still shows this Site as not released.

        It verifies no Bundle and admits nothing: every other answer, or none,
        is False and sends the caller to the full gates.
        """
        try:
            node = self._node(alias)
            if (not isinstance(node.get("sites"), list)  # an older PPU
                    or node["ppu"].get("operation_state") not in ("IDLE", "BUSY")):
                return False
            self._site_ready(node, site, None, execution_owner_id, alias)
        except _StepFailure as exc:
            return exc.reason == "SITE_NOT_READY_OR_BUSY"
        except Exception:  # noqa: BLE001 - the full gates classify it
            return False
        return False

    def _node(self, alias: str) -> dict[str, Any]:
        client = self.gateway_client_factory(self._record(alias).endpoint, self.request_timeout_s)
        return self._gateway_get_direct(client, "/api/node")

    def site_released(self, alias: str, site: int, execution_owner_id: str) -> bool:
        """Whether the PPU shows this Site, now, idle, without a Job, not
        sealed and under this Batch's Reservation. Any doubt is False."""
        try:
            node = self._node(alias)
            self._site_ready(node, site, None, execution_owner_id, alias)
            return (self._batch_session(alias, execution_owner_id) is not None
                    and str(site) not in node["ppu"]["sealed_sites"])
        except Exception:  # noqa: BLE001 - no answer is no permission
            return False

    def _site_ready(self, status: Mapping[str, Any], site: int, site_interface: str | None,
                    execution_owner_id: str | None, alias: str | None) -> dict[str, Any]:
        ppu = status.get("ppu") if isinstance(status.get("ppu"), dict) else {}
        session = self._batch_session(alias, execution_owner_id) if alias else None
        if session is not None:
            reservation = ppu.get("resource_reservation")
            if (not isinstance(reservation, dict)
                    or any(reservation.get(key) != session["reservation"].get(key)
                           for key in ("state", "ppu_id", "owner_id", "epoch",
                                       "asset_set_sha256", "generation", "resource_set_sha256"))):
                raise _StepFailure("RESOURCE_RESERVATION_CHANGED", outcome="BLOCKED")
        lease = ppu.get("execution") if isinstance(ppu.get("execution"), dict) else {}
        activation = ppu.get("runtime_activation")
        sites = status.get("sites")
        if not isinstance(sites, list):
            raise _StepFailure("PPU_STATUS_UNTRUSTED")
        matching = [item for item in sites if isinstance(item, dict) and item.get("site_id") == site]
        if len(matching) != 1 or len({item.get("site_id") for item in sites if isinstance(item, dict)}) != len(sites):
            raise _StepFailure("PPU_STATUS_UNTRUSTED")
        row = matching[0]
        # Only the canonical Batch's existing REST owner may share a lease.
        # A busy lease without exact owner evidence remains fail-closed.
        released = lease.get("busy") is False and lease.get("active_job_count") == 0
        owned = (execution_owner_id is not None and lease.get("busy") is True
                 and lease.get("owner_kind") == "rest_client"
                 and lease.get("owner_id") == execution_owner_id
                 and type(lease.get("active_job_count")) is int
                 and lease["active_job_count"] > 0)
        ready = (status.get("ok") is True and (released or owned)
                 and (not isinstance(activation, dict) or activation.get("active") is False)
                 and row.get("site_id") == site and row.get("enabled") is True
                 and row.get("state") == "idle" and row.get("current_job_id") is None
                 and row.get("queued_jobs") in (0, None))
        if not ready:
            # Another Execution Owner holds the PPU lease: a PPU conflict, not
            # this Site's release still pending. Runtime quiesce: maintenance.
            if lease.get("busy") is True and not owned:
                raise _StepFailure("PPU_BUSY")
            if isinstance(activation, dict) and activation.get("active") is not False:
                raise _StepFailure("PPU_RUNTIME_QUIESCED")
            raise _StepFailure("SITE_NOT_READY_OR_BUSY")
        # This Profile specifies its required execution interface, while the
        # actual Site interface is PPU-owned (never an IC-specific Site list).
        if site_interface is not None and row.get("interface") != site_interface:
            raise _StepFailure("SITE_INTERFACE_NOT_READY")
        resources = ppu.get("active_resources")
        if isinstance(resources, dict):
            resources = {**resources, "execution_capabilities": row.get("execution_capabilities")}
        return {"ppu_id": ppu.get("ppu_id"), "site_id": site, "state": "idle",
                "target": row.get("target"), "active_resources": resources}

    def _unknown_latched(self, alias: str, site: int | None = None,
                         owner_id: str | None = None) -> _Run | None:
        """The unacknowledged UNKNOWN Run that blocks this Site, or None."""
        for run in self._runs.values():
            if (run.alias == alias and run.outcome == "OUTCOME_UNKNOWN" and not run.acknowledged
                    and unknown_blocks(run.site, run.plan.get("execution_owner_id"),
                                       site, owner_id)):
                return run
        return None

    def _active_run(self, alias: str) -> _Run | None:
        for run in self._runs.values():
            if run.alias == alias and run.outcome is None:
                return run
        return None

    def _timed_bootstrap_read(self, alias: str, reader: Callable[[str], dict[str, Any]],
                              operation: str) -> dict[str, Any]:
        """Observe Bootstrap status/assets without modifying their verdict."""
        started = self.monotonic() if os.environ.get("PLASMA_M0_TIMING") == "1" else None
        try:
            return reader(alias)
        finally:
            if started is not None:
                _m0_timing("manager_bootstrap_read", ppu_alias=alias, operation=operation,
                           duration_ms=round((self.monotonic() - started) * 1000, 3))

    def _batch_session(self, alias: str, owner_id: str | None) -> dict[str, Any] | None:
        if owner_id is None:
            return None
        return self._batch_resources.get((owner_id, alias))

    def _reservation_write(self, alias: str, body: dict[str, Any]) -> dict[str, Any]:
        record = self._record(alias)
        client = self.gateway_client_factory(record.endpoint, self.request_timeout_s)
        signer = getattr(self.coordinator, "gateway_signer", None)
        if signer is not None and hasattr(client, "write_signer"):
            client.write_signer = signer(alias)
        status, _headers, payload = client.relay(
            "POST", "/api/resource-reservations",
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            body=json.dumps(body, sort_keys=True).encode(), timeout_s=self.request_timeout_s,
            max_response_bytes=65536)
        try:
            answer = json.loads(payload)
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise ProgrammingError(503, "resource_reservation_untrusted", "PPU reservation response invalid") from exc
        reservation = answer.get("reservation") if status == 200 and isinstance(answer, dict) else None
        if not isinstance(reservation, dict):
            error = answer.get("error") if isinstance(answer, dict) else None
            detail = error.get("message") if isinstance(error, dict) else None
            raise ProgrammingError(409, "resource_reservation_refused", "PPU refused Resource Reservation"
                                   + (f": {detail[:200]}" if isinstance(detail, str) else ""))
        return reservation

    def activate_batch_resource(self, alias: str, prepared: _Prepared, site: int, *,
                                step: Callable[..., None], owner_id: str | None = None,
                                platform_block: Callable[[], tuple[str, str] | None]
                                = lambda: None) -> tuple | None:
        """Make this Batch's Programming Resources Active BEFORE its Reservation (U1).

        Returns the identity it read when the Resources are already Active and
        verified by the PPU (reused untouched, and handed to the Reservation so
        a Batch still reads it once), or None when B1/B2/B3 ran. Otherwise the Batch must carry its own
        Bundle or Image and the PPU must be released (no run, no lease, Site
        idle); then the one Manager activation runs, never with an FPGA load.
        Nothing here touches a DUT. The Reservation acquired afterwards
        re-derives the identity under the PPU's own lock, so a change in
        between fails closed, and B3 needs the asset quiesce lease that a held
        Reservation refuses, so no activation can happen inside a Batch run.
        """
        self.refuse_customer_route(prepared.parsed["customer_route"], alias)
        _resource, resource_sha, built, _image, _asset = prepared.resources
        observed = self._batch_resource_identity(alias, site)
        active, _ppu_id, report = observed
        if report.get("state") == "VERIFIED":
            if not (active.get("state") == "ACTIVE"
                    and report.get("asset_set_sha256") == active.get("asset_set_sha256")):
                raise ProgrammingError(409, "active_set_report_inconsistent",
                                       "PPU Runtime and Bootstrap report different Active Sets")
            # The Resource Set names every file of an FPGA Image too; only the
            # Firmware may differ, and that travels with the Job (#2053).
            if report.get("resource_set_sha256") == resource_sha:
                return observed
        elif report.get("state") != "UNAVAILABLE":
            raise ProgrammingError(409, "ppu_runtime_resource_identity_unsupported",
                                   "PPU Resource identity report is not recognized")
        if built is None:
            raise ProgrammingError(409, "resource_activation_requires_image",
                                   "these Programming Resources must already be Active; "
                                   "program an Image first")
        if self._active_run(alias) is not None:
            raise _StepFailure("RUN_IN_PROGRESS", outcome="BLOCKED")
        # The existing gates, asked only when a Platform mutation is needed.
        blocked = platform_block() or self.target_block(alias, site, latch_owner_id=owner_id)
        if blocked is not None:
            raise _StepFailure(blocked[1], outcome="BLOCKED", failure_domain=blocked[0])
        try:
            self._activate_bundle(alias, built, step=step)
        except _OutcomeUnknown as exc:
            # B3 may have run: never resubmitted. The Bootstrap refuses a
            # second deployment while one runs, and the next Batch re-reads
            # the Active Set instead of assuming either result.
            raise _StepFailure(exc.reason, outcome="OUTCOME_UNKNOWN",
                               failure_domain=TARGET_TRANSACTION_UNKNOWN) from exc
        return None

    def programmer_block(self, alias: str, route: bundle_v3.ProgrammingRoute,
                         platform: Mapping[str, Any] | None,
                         expected: Mapping[str, Any] | None = None) -> tuple[str, str] | None:
        """Why this PPU must not be changed for a Batch of this Route: it could not
        run it. ``platform``: the status its Platform gate just read, if it did."""
        if programmer_identity.component_of(route) is None:
            return None
        try:
            programmer_identity.check(route, platform or self._timed_bootstrap_read(
                alias, self.coordinator.status, "status"), expected)
        except programmer_identity.ProgrammerRefused as exc:
            return TARGET_NOT_READY, exc.code.upper()
        return None

    def _batch_resource_identity(self, alias: str, site: int) -> tuple:
        """One Bootstrap asset read and one PPU status read: (Active Set, ppu_id, report)."""
        active = self._timed_bootstrap_read(alias, self.coordinator.assets, "assets")
        if active.get("state") == "RECOVERY_REQUIRED":
            raise _StepFailure("PPU_RECOVERY_REQUIRED", outcome="BLOCKED")
        record = self._record(alias)
        client = self.gateway_client_factory(record.endpoint, self.request_timeout_s)
        status = self._gateway_get(client, "/api/status")
        ppu = status.get("ppu") if isinstance(status.get("ppu"), dict) else {}
        ppu_id, report = self._resource_report(ppu.get("ppu_id"), ppu.get("active_resources"))
        return active, ppu_id, report

    def begin_batch_resource(self, alias: str, owner_id: str,
                             resource_sha: str, site: int, *,
                             observed: tuple | None = None,
                             dispatch_sites: int = 1,
                             expected_asset_set_sha256: str | None = None) -> None:
        """One identity read (or the one ``activate_batch_resource`` just made),
        then atomic PPU reservation on that identity."""
        if not self.gate.try_begin_managed_write(alias):
            raise ProgrammingError(409, "ppu_platform_update_owned", "a PPU Update owns this device")
        try:
            with self._lock:
                active, ppu_id, report = observed or self._batch_resource_identity(alias, site)
                expected = {"ppu_id": ppu_id, "asset_set_sha256": active.get("asset_set_sha256"),
                            "generation": report.get("generation"),
                            "resource_set_sha256": resource_sha}
                if (expected_asset_set_sha256 is not None
                        and expected["asset_set_sha256"] != expected_asset_set_sha256):
                    raise _StepFailure("FPGA_RESOLUTION_CHANGED", outcome="BLOCKED")
                if (active.get("state") != "ACTIVE" or report.get("state") != "VERIFIED"
                        or report.get("asset_set_sha256") != expected["asset_set_sha256"]
                        or report.get("resource_set_sha256") != resource_sha):
                    raise ProgrammingError(409, "resource_reservation_requires_active_set",
                                           "Batch Resource identity is not Active and verified")
                reservation = self._reservation_write(alias, {"action": "acquire", "owner_id": owner_id,
                                                          "expected": expected})
                if (reservation.get("state") != "ACTIVE" or
                        any(reservation.get(key) != value for key, value in expected.items()) or
                        reservation.get("owner_id") != owner_id or
                        type(reservation.get("token")) is not str or
                        type(reservation.get("epoch")) is not str):
                    raise ProgrammingError(503, "resource_reservation_untrusted", "PPU reservation identity invalid")
                self._batch_resources[(owner_id, alias)] = {
                    "assets": active, "reservation": reservation,
                    "dispatch_sites": dispatch_sites}
        finally:
            self.gate.end_managed_write(alias)

    def renew_batch_resource(self, alias: str, owner_id: str) -> None:
        session = self._batch_session(alias, owner_id)
        if session is None:
            raise ProgrammingError(409, "resource_reservation_missing", "Batch Resource Reservation is absent")
        original = session["reservation"]
        renewed = self._reservation_write(alias, {"action": "check", "owner_id": owner_id,
                                                  "token": original["token"]})
        if any(renewed.get(key) != original.get(key) for key in
               ("state", "ppu_id", "owner_id", "token", "epoch", "asset_set_sha256",
                "generation", "resource_set_sha256")):
            self._batch_resources.pop((owner_id, alias), None)
            raise ProgrammingError(409, "resource_reservation_changed", "Batch Resource changed")

    def batch_resource_hold_s(self, alias: str, owner_id: str) -> float:
        """How long after a renewal was asked for one more request still ends
        inside the PPU's own limit; 0 when the PPU did not name one."""
        session = self._batch_session(alias, owner_id)
        ttl_s = session["reservation"].get("ttl_s") if session is not None else None
        return max(0.0, ttl_s - self.request_timeout_s) if type(ttl_s) is int else 0.0

    def end_batch_resource(self, alias: str, owner_id: str) -> None:
        """Return only when the PPU itself confirmed the release."""
        session = self._batch_resources.pop((owner_id, alias), None)
        if session is None:
            raise ProgrammingError(409, "resource_reservation_missing", "Batch Resource Reservation is absent")
        released = self._reservation_write(alias, {"action": "release", "owner_id": owner_id,
                                                   "token": session["reservation"]["token"]})
        if released.get("state") != "RELEASED":
            raise ProgrammingError(503, "resource_reservation_untrusted", "PPU did not confirm the release")

    def pre_start_time_sync(self, alias: str, owner_id: str, ppu_id: str) -> dict[str, Any]:
        """Bring one PPU to this Controller's UTC; never changes Programming Admission.

        Offsets are PPU minus Controller, taken at the middle of a request and
        uncertain by half its duration. Only an offset beyond threshold plus
        uncertainty is corrected, by a difference and never by a time.
        """
        started = self.monotonic()
        result: dict[str, Any] = {
            "ppu_id": ppu_id, "status": "UNAVAILABLE", "source": "controller",
            "service": None, "before_offset_ms": None, "after_offset_ms": None,
            "uncertainty_ms": None, "adjustment_performed": False,
            "warning_code": "PPU_TIME_SYNC_UNAVAILABLE", "observed_at_utc": _now(),
        }
        adjusting = False
        try:
            threshold_ms = int(os.environ.get("PLASMA_PRESTART_TIME_SYNC_THRESHOLD_MS", "100"))
            budget_ms = int(os.environ.get("PLASMA_PRESTART_TIME_SYNC_BUDGET_MS", "1000"))
            if not 1 <= threshold_ms <= 1000 or not 100 <= budget_ms <= 5000:
                raise ValueError("time sync configuration out of range")
            session = self._batch_session(alias, owner_id)
            token = session["reservation"]["token"] if session is not None else None
            record = self._record(alias)
            client = self.gateway_client_factory(record.endpoint, self.request_timeout_s)
            signer = getattr(self.coordinator, "gateway_signer", None)
            if signer is not None and hasattr(client, "write_signer"):
                client.write_signer = signer(alias)

            def ask(adjust_ms: int) -> tuple[str, float | None, float]:
                """One request: its status, the PPU's offset and the uncertainty."""
                sent_utc_ms, sent = self.utc_ms(), time.monotonic()
                status, _headers, payload = client.relay(
                    "POST", "/api/pre-start-time-sync",
                    headers={"Accept": "application/json", "Content-Type": "application/json"},
                    body=json.dumps({"owner_id": owner_id, "token": token,
                                     "threshold_ms": threshold_ms, "budget_ms": budget_ms,
                                     "adjust_ms": adjust_ms}, sort_keys=True).encode(),
                    timeout_s=budget_ms / 1000 + 0.2,
                    max_response_bytes=65536)
                half_ms = (time.monotonic() - sent) * 500
                answer = json.loads(payload)
                seen = answer.get("time_sync") if status == 200 and isinstance(answer, dict) else None
                done = "ADJUSTED" if adjust_ms else "OBSERVED"
                if (not isinstance(seen, dict) or seen.get("ppu_id") != ppu_id
                        or seen.get("status") not in {done, "SKIPPED_BUSY", "TIMEOUT",
                                                      "FAILED", "UNSUPPORTED"}
                        or seen.get("adjustment_performed") is not (seen["status"] == "ADJUSTED")):
                    raise ValueError("untrusted PPU time sync response")
                if seen["status"] != done:
                    result.update(status=seen["status"], warning_code=seen.get("warning_code"))
                    return seen["status"], None, half_ms
                if type(seen.get("ppu_utc_ms")) is not int:
                    raise ValueError("PPU time sync response has no time")
                return done, seen["ppu_utc_ms"] - sent_utc_ms - half_ms, half_ms

            status, before, uncertainty = ask(0)
            if status == "OBSERVED":
                result.update(before_offset_ms=round(before, 3), uncertainty_ms=round(uncertainty, 3))
                if abs(round(before)) <= threshold_ms + uncertainty:
                    result.update(status="SYNCED", after_offset_ms=round(before, 3), warning_code=None)
                else:
                    adjusting = True
                    status, after, uncertainty = ask(-round(before))
                    adjusting = False
                    if status == "ADJUSTED":
                        held = abs(after) <= threshold_ms + uncertainty
                        result.update(status="CORRECTED" if held else "FAILED",
                                      after_offset_ms=round(after, 3),
                                      uncertainty_ms=round(uncertainty, 3),
                                      adjustment_performed=True,
                                      warning_code=None if held else "OFFSET_REMAINS_HIGH")
        except TimeoutError as exc:
            result.update(status="TIMEOUT", warning_code=type(exc).__name__.upper())
        except PPUTransportError as exc:
            cause = exc.__cause__
            timed_out = isinstance(cause, TimeoutError) or isinstance(
                getattr(cause, "reason", None), TimeoutError)
            result.update(status="TIMEOUT" if timed_out else "UNAVAILABLE",
                          warning_code="PPU_TIME_SYNC_TIMEOUT" if timed_out
                          else "PPU_TIME_SYNC_TRANSPORT_ERROR")
        except Exception as exc:  # noqa: BLE001 - optional observation only
            result.update(status="UNAVAILABLE", warning_code=type(exc).__name__.upper())
        if adjusting:  # sent, but no proven answer: the clock may have moved or not
            result["warning_code"] = "ADJUSTMENT_UNCONFIRMED"
        result["elapsed_ms"] = round((self.monotonic() - started) * 1000, 3)
        return result

    def target_block(self, alias: str, site: int, *,
                     execution_owner_id: str | None = None,
                     latch_owner_id: str | None = None,
                     evidence: dict[str, Any] | None = None) -> tuple[str, str] | None:
        """Why this Target may not be operated now, and WHOSE failure it is.

        Read-only. The PPU must be reachable, its Site idle with no Job and no
        foreign execution lease, no run of this Site active or PPU OUTCOME_UNKNOWN,
        and the Active Asset Set must not require recovery. Any doubt blocks
        it.

        Remote unreadiness/transport is local. Shared store/configuration
        failures carry their source boundary through this method; an unknown
        failure origin is shared, never silently downgraded to a PPU fault.

        ``evidence``, when given, is cleared and, only if nothing blocks,
        filled with the Active Set and Site readiness this call read, so the
        plan made immediately afterwards need not read them again.
        ``latch_owner_id`` names the asking Batch to ``unknown_blocks`` only:
        everything else is then read afresh, not from its Reservation.
        """
        if evidence is not None:
            evidence.clear()
        with self._lock:
            if self._unknown_latched(alias, site, execution_owner_id or latch_owner_id):
                return TARGET_NOT_READY, "OUTCOME_UNKNOWN_UNRESOLVED"
            active = [r for r in self._runs.values() if r.alias == alias and r.outcome is None]
            if any(r.site == site
                   or not r.plan.get("execution_owner_id")
                   or (execution_owner_id is not None
                       and r.plan.get("execution_owner_id") != execution_owner_id)
                   for r in active):
                return TARGET_NOT_READY, "RUN_IN_PROGRESS"
            owner = (execution_owner_id or
                     (active[0].plan.get("execution_owner_id") if active else None))
        try:
            record = self._record(alias)
        except ProgrammingError as exc:
            return TARGET_NOT_READY, exc.code.upper()
        if getattr(record, "lifecycle", None) != "commissioned":
            return TARGET_NOT_READY, "PPU_NOT_ENABLED"
        try:
            session = self._batch_session(alias, execution_owner_id)
            active = (session["assets"] if session is not None else
                      self._timed_bootstrap_read(alias, self.coordinator.assets, "assets"))
            if active.get("state") == "RECOVERY_REQUIRED":
                return TARGET_NOT_READY, "PPU_RECOVERY_REQUIRED"
            with shared_boundary("GATEWAY_CLIENT_CONFIGURATION"):
                client = self.gateway_client_factory(record.endpoint, self.request_timeout_s)
            ready = self._readiness(client, site, None, owner, alias)
        except _StepFailure as exc:
            return exc.failure_domain, exc.reason
        except (BootstrapManagerError, PPUHTTPError) as exc:
            return TARGET_STATE_UNAVAILABLE, f"PPU_STATE_UNREADABLE_{type(exc).__name__}"
        except Exception as exc:
            return SHARED_CONTROL_FAILURE, f"SITE_AUTHORITY_UNJUDGEABLE_{type(exc).__name__}"
        if evidence is not None:
            evidence.update(alias=alias, site=site, owner_id=owner, at=self.monotonic(),
                            assets=active, ready=ready)
            if session is not None:
                reservation = session["reservation"]
                evidence["platform_reservation"] = (reservation["token"], reservation["epoch"])
        return None

    def retry_block(self, alias: str, site: int, owner_id: str | None = None) -> str | None:
        """``target_block`` as a bare reason (None: nothing blocks a retry)."""
        verdict = self.target_block(alias, site, latch_owner_id=owner_id)
        return None if verdict is None else verdict[1]

    # --------------------------------------------------------------------- API
    def routes_for(self, *, mock: bool) -> tuple[bundle_v3.ProgrammingRoute, ...]:
        """The Routes a Mock (or a non-Mock) Batch may resolve. A Mock Route
        never serves a Physical PPU and a Physical Route never a Mock PPU."""
        return tuple(route for route in self.routes()
                     if (route.target.get("platform") == PPU_CLASS_MOCK) == mock)

    def refuse_customer_route(self, route: bundle_v3.ProgrammingRoute | None, alias: str) -> None:
        """A customer Route runs only on a PPU whose class is proven, read now,
        and is that of the Route. An official Route is not touched here."""
        if route is not None and not serves(route, self.ppu_class(alias)):
            raise ProgrammingError(403, "customer_route_ppu_class",
                                   "the PPU is not proven to be of the class this customer "
                                   "Programming Route is for; nothing was started")

    def list_routes(self, alias: str | None = None) -> dict[str, Any]:
        ppu_class = PPU_CLASS_UNKNOWN if alias is None else self.ppu_class(alias)
        mock = ppu_class == PPU_CLASS_MOCK
        answer = {"ok": True, "routes": [r.summary() for r in self.routes_for(mock=mock)]}
        if ppu_class != PPU_CLASS_UNKNOWN:  # never offered without a proof (refuse_customer_route)
            answer["customer_routes"] = [
                entry for entry in self.customer_routes.list() if entry["status"] != "VALID"
                or (entry["target"]["platform"] == PPU_CLASS_MOCK) == mock]
        return answer

    def _ppu_resources(self, alias: str, site: int) -> tuple[str, dict[str, Any]]:
        """PPU id + the Resource identity the PPU derived from its Active Set."""
        record = self._record(alias)
        try:
            with shared_boundary("GATEWAY_CLIENT_CONFIGURATION"):
                client = self.gateway_client_factory(record.endpoint, self.request_timeout_s)
            status = self._gateway_get(client, "/api/status")
        except SharedControlError:
            raise
        except (_StepFailure, PPUHTTPError) as exc:
            raise ProgrammingError(503, "ppu_resource_identity_unknown",
                                   "PPU Resource identity could not be read; nothing was changed") from exc
        ppu = status.get("ppu") if isinstance(status.get("ppu"), dict) else {}
        report = ppu.get("active_resources")
        sites = status.get("sites")
        matching = [item for item in sites if isinstance(item, dict) and item.get("site_id") == site] if isinstance(sites, list) else []
        if len(matching) != 1 or not isinstance(report, dict):
            raise ProgrammingError(503, "ppu_resource_identity_unknown", "PPU Site Resource identity is missing")
        return self._resource_report(ppu.get("ppu_id"), {
            **report, "execution_capabilities": matching[0].get("execution_capabilities")})

    @staticmethod
    def _resource_report(ppu_id: object, report: object) -> tuple[str, dict[str, Any]]:
        if not isinstance(report, dict) or report.get("state") == "UNSUPPORTED":
            raise ProgrammingError(409, "ppu_runtime_resource_identity_unsupported",
                                   "PPU Runtime does not report a verified Resource identity (OFE-1B)")
        if type(ppu_id) is not str or not ppu_id:
            raise ProgrammingError(503, "ppu_resource_identity_unknown", "PPU identity is missing")
        return ppu_id, report

    def _route_resources(self, route: bundle_v3.ProgrammingRoute, **kwargs) -> tuple:
        # Pure local computation only; remote planning stays lane-independent.
        with self._bundle_build_lock:
            return self._build_route_resources(route, **kwargs)

    def _build_route_resources(self, route: bundle_v3.ProgrammingRoute, *,
                         image: bytes | None, archive: bytes | None,
                         filename: str | None) -> tuple:
        """Bundle v3, the Resource Set and the Image Asset for one Route.

        All three are pure functions of the Route and the submitted bytes, so
        a Batch that walks several Sites behind the same Route computes them
        once and reuses them. What is reused is the COMPUTATION, never its
        authorisation: the caller still reads the Platform state, the PPU's
        Active Generation and its Resource Identity for every Site, and every
        Site still gets its own plan, Job Binding and Job.
        """
        key = (bundle_v3.sha256_hex(bundle_v3.canonical_json(route.summary())),
               None if archive is None else bundle_v3.sha256_hex(archive),
               None if image is None else bundle_v3.sha256_hex(image),
               filename)
        with self._lock:
            cached = self._bundle_cache.get(key)
        if cached is not None:
            return cached
        built = image_asset = None
        derived = image
        if archive is not None:
            # Bundle source: the user's own canonical Bundle, never rebuilt
            # under another identity and never trusted for its declarations.
            built, derived = bundle_v3.route_bundle_from_archive(route, archive)
        elif image is not None:
            built = bundle_v3.build_user_image_bundle(route, image, filename=filename)
        resource = built.resource_set if built else bundle_v3.resource_set_descriptor(route)
        resource_sha = built.resource_set_sha256 if built else bundle_v3.resource_set_sha256(resource)
        if derived is not None:
            image_asset = bundle_v3.image_asset_descriptor(
                resource, derived,
                image_format=bundle_v3.named_image_format(built.image_filename))
        value = (resource, resource_sha, built, derived, image_asset)
        with self._lock:
            self._bundle_builds += 1
            while len(self._bundle_cache) >= MAX_BUNDLE_CACHE:
                self._bundle_cache.pop(next(iter(self._bundle_cache)))
            self._bundle_cache[key] = value
        return value

    def _parse_request(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Everything a programming request can be judged on by itself.

        No PPU, registry, Route or Bundle is touched here. A Batch has to be
        able to call a request invalid before it reads any Target's readiness,
        so an illegal operations list or an unusable Image is refused even
        when every PPU in the Target Set happens to be unready.
        """
        allowed = {"icpn", "site_id", "operation", "operations", "image_base64",
                   "image_filename", "bundle_base64", "address", "length",
                   "target_finalization", "profile", "route_id", "customer_route",
                   "truncation_approval", "programmer", "job_timeout_s"}
        if not isinstance(body, Mapping) or not {"icpn", "site_id"} <= set(body) \
                or len({"operation", "operations"} & set(body)) != 1 or set(body) - allowed:
            raise ProgrammingError(400, "invalid_request",
                                   "plan requires icpn, site_id, exactly one of operations "
                                   "(erase/program/verify list) or operation (read) "
                                   "and its image_base64, bundle_base64 or address/length")
        icpn, site = body["icpn"], body["site_id"]
        operations: list[str] | None = None
        if "operations" in body:
            # The formal model: one programming Job with the user's ordered list.
            try:
                operations = bundle_v3.normalize_operations(body["operations"])
            except bundle_v3.BundleBuildError as exc:
                raise ProgrammingError(
                    422 if str(exc) == "JOB_OPERATIONS_ERASE_VERIFY_UNSUPPORTED" else 400,
                    "operations_invalid",
                    "Erase + Verify without Program is not supported: Verify compares the IC "
                    "with the Programming Image, which an erased IC can never equal"
                    if str(exc) == "JOB_OPERATIONS_ERASE_VERIFY_UNSUPPORTED" else
                    "operations must be a non-empty erase -> program -> verify list "
                    "in that order without repeats") from exc
            operation = PROGRAMMING
        else:
            operation = body["operation"]
            if operation in bundle_v3.SEQUENCE_OPERATIONS:
                raise ProgrammingError(
                    400, "invalid_request",
                    f"{operation} is a step of one programming Job; send operations: "
                    f"[\"{operation}\"] instead of a separate operation")
        if type(icpn) is not str or not icpn.strip() or len(icpn) > 96:
            raise ProgrammingError(400, "invalid_request", "icpn is invalid")
        # Programming Profile v2 Completion Policy: NO_RESET unless this
        # request asks for another one explicitly; a read never resets.
        finalization = body.get("target_finalization", profile_v2.DEFAULT_FINALIZATION)
        if finalization not in profile_v2.FINALIZATIONS:
            raise ProgrammingError(400, "invalid_request",
                                   "target_finalization must be one of "
                                   + ", ".join(profile_v2.FINALIZATIONS))
        if operations is None and finalization != profile_v2.DEFAULT_FINALIZATION:
            raise ProgrammingError(422, "read_finalization_denied",
                                   "an independent read always ends with NO_RESET")
        # A user Programming Profile arrives here only as the exact revision a
        # Batch froze at its start (programming_profiles.freeze), re-verified.
        profile = None
        if "profile" in body:
            from .programming_profiles import frozen_snapshot
            frozen_snapshot(body["profile"])
            profile = body["profile"]
        # Which Programming Resources, apart from which IC. A customer Route
        # arrives here only as the exact document a Batch froze at its start.
        route_id = body.get("route_id")
        if "route_id" in body and (type(route_id) is not str or "customer_route" in body
                                   or bundle_v3.SAFE_NAME.fullmatch(route_id) is None):
            raise ProgrammingError(400, "invalid_request", "route_id is invalid")
        # The plan SHA256 of the dropped bytes the operator accepted (Intel HEX).
        approval = body.get("truncation_approval")
        if "truncation_approval" in body and (
                type(approval) is not str or bundle_v3.HEX64.fullmatch(approval) is None):
            raise ProgrammingError(400, "invalid_request", "truncation_approval is invalid")
        job_timeout = check_job_timeout(body.get("job_timeout_s", profile_v2.JOB_TIMEOUT_S))
        customer_route = None
        if "customer_route" in body:
            try:
                customer_route = parse_frozen(body["customer_route"])
            except (CustomerRouteError, bundle_v3.BundleBuildError) as exc:
                raise ProgrammingError(422, "customer_route_invalid", str(exc)) from exc
        self._require_site(site)
        # The Operation is the user's choice; the Manager never rewrites it.
        if operations is None and (type(operation) is not str
                                   or operation != "read"):
            raise ProgrammingError(400, "invalid_request",
                                   "operation must be read; programming requires operations[]")
        image_operation = (bundle_v3.operations_take_image(operations)
                           if operations is not None
                           else operation in bundle_v3.IMAGE_OPERATIONS)
        label = "+".join(operations) if operations is not None else operation
        image: bytes | None = None
        archive: bytes | None = None
        address = length = None
        if image_operation:
            # Exactly one Programming Source: a Programming Image or a user Bundle.
            sources = {"image_base64", "bundle_base64"} & set(body)
            if len(sources) != 1 or {"address", "length"} & set(body) \
                    or ("bundle_base64" in body and "image_filename" in body):
                raise ProgrammingError(400, "invalid_request",
                                       f"{label} requires exactly one of image_base64 or "
                                       "bundle_base64 and takes its range from the Image")
            if "bundle_base64" in body:
                archive = _strict_base64(body["bundle_base64"], "bundle")
                if len(archive) > bundle_v3.MAX_BUNDLE_ARCHIVE_BYTES:
                    raise ProgrammingError(413, "bundle_too_large",
                                           "Bundle exceeds the Console upload limit")
            else:
                image = _strict_base64(body["image_base64"])
                if not 0 < len(image) <= bundle_v3.MAX_IMAGE_BYTES:
                    raise ProgrammingError(413, "image_too_large",
                                           "image exceeds the Console upload limit")
        else:
            if {"image_base64", "image_filename", "bundle_base64"} & set(body) \
                    or not {"address", "length"} <= set(body):
                raise ProgrammingError(400, "invalid_request",
                                       f"{label} requires explicit address and length and no image")
            address, length = body["address"], body["length"]
            if any(type(v) is not int or isinstance(v, bool) or v < 0 for v in (address, length)):
                raise ProgrammingError(400, "invalid_request", "address and length must be integers")
        return {"icpn": icpn, "site": site, "operations": operations,
                "operation": operation, "image_operation": image_operation,
                "label": label, "image": image, "archive": archive,
                "filename": body.get("image_filename"),
                "address": address, "length": length, "target_finalization": finalization,
                "profile": profile, "route_id": route_id, "customer_route": customer_route,
                "truncation_approval": approval, "job_timeout_s": job_timeout,
                # Only a Project names one (programming_projects); no request may.
                "programmer": body.get("programmer")}

    @staticmethod
    def _require_site(site: object) -> int:
        if type(site) is not int or isinstance(site, bool) or not 1 <= site <= 64:
            raise ProgrammingError(400, "invalid_request", "site_id is invalid")
        return site

    def validate_specification(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Validate a Batch-level programming specification. Touches no PPU.

        A Batch carries no Site of its own, so a Site in range stands in for
        one. Nothing Site-specific is decided here, and each Target's own Site
        was already validated with the Target Set.
        """
        return self._parse_request({**dict(body), "site_id": 1})

    def prepare(self, body: Mapping[str, Any], *, mock: bool = False,
                parsed: dict[str, Any] | None = None) -> _Prepared:
        """The Batch-once part of a plan. Touches no PPU and authorizes nothing.

        ``parsed``: this very body, already parsed by ``validate_specification``."""
        if not isinstance(body, Mapping):
            raise ProgrammingError(400, "invalid_request", "plan body must be an object")
        spec = {k: v for k, v in body.items() if k != "site_id"}
        # Fingerprint BEFORE loading: a Route edited in between only makes the
        # next Cycle prepare again, never reuse what it did not resolve.
        fingerprint = self._routes_fingerprint()
        return self._prepare_parsed(spec, parsed or self._parse_request({**spec, "site_id": 1}),
                                    fingerprint, mock=mock)

    def _prepared_for(self, preparation: BatchPreparation, body: Mapping[str, Any],
                      parsed: dict[str, Any] | None = None) -> _Prepared:
        """This Batch's preparation, prepared again only when it went stale."""
        spec = {k: v for k, v in body.items() if k != "site_id"}
        fingerprint = self._routes_fingerprint()
        with preparation.lock:
            prepared = preparation.prepared
            if (prepared is None or prepared.spec != spec
                    or prepared.routes_fingerprint != fingerprint):
                prepared = self.prepare(body, mock=preparation.mock, parsed=parsed)
                preparation.prepared = prepared
                preparation.preparations += 1
            return prepared

    def _prepare_parsed(self, spec: dict[str, Any], parsed: dict[str, Any],
                        fingerprint: str | None, *, mock: bool = False) -> _Prepared:
        icpn, operations = parsed["icpn"], parsed["operations"]
        customer = parsed["customer_route"]
        routes = (customer,) if customer is not None else tuple(
            route for route in self.routes_for(mock=mock)
            if parsed["route_id"] in (None, route.route_id))
        required = operations or [parsed["operation"]]
        if parsed["profile"] is not None:
            # The selected Profile names its base Route; it never re-resolves.
            from .programming_profiles import frozen_snapshot
            frozen = parsed["profile"]
            base = next((r for r in routes if r.route_id == frozen["base_route_id"]), None)
            if base is None or base.icpn != icpn.strip():
                raise ProgrammingError(422, "profile_route_unavailable",
                                       "the Profile's base Route is not available for this "
                                       "IC and PPU class")
            try:
                routes = (profile_v2.apply_profile(base, frozen_snapshot(frozen)),)
            except profile_v2.ProfileV2Error as exc:
                raise ProgrammingError(422, "profile_invalid", exc.code) from exc
        if not bundle_v3.resolve_routes(routes, icpn=icpn.strip()):
            raise ProgrammingError(422, "programming_route_not_found",
                                   "no Programming Route declares this IC")
        # The Route is the one whose Profile declares every basic operation of
        # this Job.
        matches = bundle_v3.resolve_routes(routes, icpn=icpn.strip(),
                                           operations=required)
        if not matches:
            raise ProgrammingError(
                422, "operation_not_in_profile",
                "no Programming Profile for this IC declares " + ", ".join(required))
        if len(matches) > 1:
            raise ProgrammingError(409, "programming_route_ambiguous",
                                   "more than one Programming Route matches; refusing to guess")
        route = matches[0]
        try:
            resources = self._route_resources(
                route, image=parsed["image"], archive=parsed["archive"],
                filename=parsed["filename"])
        except bundle_v3.BundleBuildError as exc:
            code = {"BUNDLE_RESOURCE_NOT_ROUTE": "bundle_resource_not_qualified",
                    "IMAGE_ASSET_FORMAT_UNSUPPORTED": "image_format_unsupported",
                    }.get(str(exc), "bundle_incompatible")
            raise ProgrammingError(422, code, str(exc)) from exc
        try:
            # The range is judged here for any PPU and Site; each plan binds its own.
            bundle_v3.job_image_binding(
                resources[0], resources[4], ppu_id="any", site_id=1,
                operation=parsed["operation"], address=parsed["address"],
                length=parsed["length"], operations=operations,
                truncation_approval=parsed["truncation_approval"])
        except bundle_v3.BundleBuildError as exc:
            raise ProgrammingError(422, "job_binding_invalid", str(exc)) from exc
        # Certain before START for a BIN Image. The addresses of an Intel HEX file
        # are read by the PPU only, which makes the same check for every Image.
        asset = resources[4]
        if asset is not None and asset["format"] != "intel_hex" and "program" in required:
            needed = bundle_v3.least_programming_time_s(resources[0], asset["size"])
            if needed > parsed["job_timeout_s"]:
                raise ProgrammingError(
                    422, "pacing_exceeds_job_time",
                    f"the programming pacing alone needs {needed:.0f} s for this Image, but one "
                    f"Job has {parsed['job_timeout_s']} s; nothing was started")
        return _Prepared(spec, parsed, fingerprint, route, resources)

    def _batch_platform_proof(self, alias: str, evidence: Mapping[str, Any] | None):
        """Reuse only the Platform read bound to this Batch's live reservation."""
        if not evidence or evidence.get("alias") != alias:
            return None
        session = self._batch_session(alias, evidence.get("owner_id"))
        proven = evidence.get("platform")
        credentials = getattr(self.coordinator, "credentials", None)
        if not (session is not None and isinstance(proven, dict)
                and proven.get("ppu_alias") == alias and credentials is not None
                and evidence.get("platform_reservation") == (
                    session["reservation"]["token"], session["reservation"]["epoch"])):
            return None
        current = credentials.public_state(alias)
        if not all(current.get(key) == (proven.get("pairing") or {}).get(key)
                   for key in ("device_id", "controller_generation", "controller_id", "updated_at")):
            return None
        return proven

    def plan(self, alias: str, body: Mapping[str, Any], *,
             preparation: BatchPreparation | None = None,
             evidence: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """One fresh plan (and journalled start) for one Site.

        ``preparation``: a Batch's Batch-once ``_Prepared`` is reused instead
        of re-decoding, re-hashing and re-resolving the same request.
        ``evidence``: the Active Set and Site readiness the Batch lane's
        admission read immediately before; used only for this alias / Site
        and only while younger than ``PLAN_EVIDENCE_MAX_AGE_S``. The initial
        PPU Platform proof may be shared across Sites while this Batch's
        Reservation and Controller identity remain unchanged. The Run re-reads
        everything it submits on (PREFLIGHT, Active Set, pre-submit readiness
        + Resource).
        """
        if preparation is None:
            parsed = self._parse_request(body)
            site = parsed["site"]
            self._require_commissioned(alias)
            prepared = self._prepare_parsed({}, parsed, None)
        else:
            if not isinstance(body, Mapping):
                raise ProgrammingError(400, "invalid_request", "plan body must be an object")
            site = self._require_site(body.get("site_id"))
            self._require_commissioned(alias)
            prepared = self._prepared_for(preparation, body)
        parsed = prepared.parsed
        self.refuse_customer_route(parsed["customer_route"], alias)
        operations, operation = parsed["operations"], parsed["operation"]
        archive = parsed["archive"]
        address, length = parsed["address"], parsed["length"]
        route = prepared.route
        resource, resource_sha, built, image, image_asset = prepared.resources
        session = self._batch_session(alias, evidence.get("owner_id") if evidence else None)
        proven = self._batch_platform_proof(alias, evidence)
        platform = (proven if proven is not None else
                    self._timed_bootstrap_read(alias, self.coordinator.status, "status"))
        pairing = platform.get("pairing") or {}
        authentication = pairing.get("authentication")
        if authentication == "NOT_PAIRED" and pairing.get("paired") is not True:
            raise ProgrammingError(409, "bootstrap_pairing_required",
                                   "Platform maintenance pairing is required before programming")
        if authentication == "REJECTED":
            raise ProgrammingError(409, "bootstrap_authentication_rejected",
                                   "PPU rejected the enrolled Controller credential")
        if authentication == "UNAVAILABLE":
            raise ProgrammingError(503, "bootstrap_authentication_unavailable",
                                   "PPU authentication could not be verified")
        if (authentication != "PROVEN" or pairing.get("paired") is not True
                or pairing.get("device_match") is not True
                or pairing.get("device_authenticated") is not True):
            raise ProgrammingError(409, "bootstrap_authentication_invalid",
                                   "PPU authentication evidence is invalid")
        runtime = (platform.get("bootstrap") or {}).get("runtime") or {}
        if runtime.get("state") != "runtime_active":
            raise ProgrammingError(409, "ppu_runtime_not_active", "PPU Runtime is not active")
        try:
            programmer = programmer_identity.check(route, platform, parsed["programmer"])
        except programmer_identity.ProgrammerRefused as exc:
            raise ProgrammingError(409, exc.code, f"{exc}; nothing was started") from exc
        reuse = (evidence is not None and evidence.get("alias") == alias
                 and evidence.get("site") == site
                 and type(evidence.get("at")) in (int, float)
                 and 0 <= self.monotonic() - evidence["at"] <= PLAN_EVIDENCE_MAX_AGE_S
                 and isinstance(evidence.get("assets"), dict)
                 and isinstance(evidence.get("ready"), dict))
        active = (evidence["assets"] if reuse else session["assets"] if session else
                  self._timed_bootstrap_read(alias, self.coordinator.assets, "assets"))
        if active.get("state") == "RECOVERY_REQUIRED":
            raise ProgrammingError(409, "ppu_recovery_required",
                                   "PPU Active Asset Set requires explicit recovery")
        ppu_id, report = (self._resource_report(evidence["ready"].get("ppu_id"),
                                                evidence["ready"].get("active_resources"))
                          if reuse else self._ppu_resources(alias, site))
        if report.get("state") == "VERIFIED":
            if not (active.get("state") == "ACTIVE"
                    and report.get("asset_set_sha256") == active.get("asset_set_sha256")):
                raise ProgrammingError(409, "active_set_report_inconsistent",
                                       "PPU Runtime and Bootstrap report different Active Sets")
            resource_reuse = report.get("resource_set_sha256") == resource_sha
        elif report.get("state") == "UNAVAILABLE":
            # No provable Resource identity (e.g. EMPTY or a non-canonical Set):
            # never skip deployment on a guess.
            resource_reuse = False
        else:
            raise ProgrammingError(409, "ppu_runtime_resource_identity_unsupported",
                                   "PPU Resource identity report is not recognized")
        if not resource_reuse:
            # Every plan belongs to a Batch, which activates its Resources
            # before its Reservation (U1); a plan never activates (U2).
            raise ProgrammingError(409, "batch_resource_not_active",
                                   "the Batch's Programming Resources are no longer Active "
                                   "on this PPU; nothing was submitted")
        try:
            binding = bundle_v3.job_image_binding(
                resource, image_asset, ppu_id=ppu_id, site_id=site, operation=operation,
                address=address, length=length, operations=operations,
                truncation_approval=parsed["truncation_approval"])
        except bundle_v3.BundleBuildError as exc:
            raise ProgrammingError(422, "job_binding_invalid", str(exc)) from exc
        binding_sha = bundle_v3.sha256_hex(bundle_v3.canonical_json(binding))
        plan_id = secrets.token_hex(16)
        # Programming Profile v2: the Profile derived from this Resource Set,
        # the capabilities the PPU's installed Site interface reports and the
        # requested Completion Policy must form a valid Execution Plan before
        # anything is sent. The PPU re-derives all of it at Job admission.
        try:
            capabilities = profile_v2.parse_provider_execution_capabilities(
                report.get("execution_capabilities"))
            execution = profile_v2.managed_execution_identity(
                resource, capabilities, job_id=plan_id, job_binding=binding,
                asset_set_sha256=active.get("asset_set_sha256"),
                target_finalization=parsed["target_finalization"])
        except profile_v2.ProfileV2Error as exc:
            raise ProgrammingError(422, "execution_plan_denied",
                                   f"the Programming Profile cannot run this Job: {exc.code}") from exc
        execution.pop("execution_plan_sha256")  # the PPU's Plan binds its own Job ID
        payload = {
            "schema": PLAN_SCHEMA, "plan_id": plan_id, "ppu_alias": alias,
            "site_id": site, "operation": operation,
            # The ordered list one programming Job runs (null: read).
            "operations": operations,
            "source": ("bundle" if archive is not None
                       else "image" if image is not None else "range"),
            "route": route.summary(),
            # As the PPU reported it and this Controller accepted it (null: none used).
            "programmer": programmer,
            "bundle": None if built is None else built.summary(),
            "resource": {
                "resource_set_sha256": resource_sha,
                "ppu_reported": {k: report.get(k) for k in (
                    "state", "asset_set_sha256", "generation", "resource_set_sha256")},
                "reuse": resource_reuse,
            },
            "image_asset": None if image_asset is None else {
                "image_asset_sha256": bundle_v3.image_asset_sha256(image_asset),
                "sha256": image_asset["sha256"], "size": image_asset["size"],
                "load_address": image_asset["load_address"], "format": image_asset["format"]},
            "job_binding": binding, "job_binding_sha256": binding_sha,
            "execution": execution, "job_timeout_s": parsed["job_timeout_s"],
            # The Batch-frozen user Profile revision (None: built-in Route Profile).
            "profile": None if parsed["profile"] is None else {
                key: parsed["profile"][key] for key in (
                    "profile_id", "revision", "display_name", "base_route_id",
                    "snapshot_sha256")},
            "active_asset_set": {"state": active.get("state"),
                                 "asset_set_sha256": active.get("asset_set_sha256")},
            # Kept for readers of the plan schema: a plan never activates (U2).
            "activation_required": False,
            "fpga_load": False,
            "steps": ["RESOURCE_REUSE", f"{operation.upper()}_JOB", "VERIFY_RECEIPT"]
                     + (["FETCH_READ_OUTPUT"] if operation == "read" else []),
            "catalog_gate": "NOT_USED",
            "confirm_required": CONFIRM_TOKEN,
        }
        with self._lock:
            now = self.monotonic()
            for key in [k for k, p in self._plans.items() if now - p.created_monotonic > PLAN_TTL_S]:
                del self._plans[key]
            if sum(p.alias == alias for p in self._plans.values()) >= MAX_PLANS_PER_PPU:
                # Never evict a valid unconsumed Plan. Expiry/explicit void
                # remain the only ways to discard an unstarted Plan.
                raise ProgrammingError(409, "programming_plan_capacity",
                                       "PPU pending Plan capacity reached")
            self._plans[plan_id] = _Plan(
                plan_id, alias, site, now, built, route, payload, operation=operation,
                operations=operations, resource_set_sha256=resource_sha, image=image, image_asset=image_asset,
                binding=binding, binding_sha256=binding_sha, resource=resource,
                capabilities=capabilities)
            if preparation is not None:
                # A Batch-internal plan is no external start (D4): the Batch
                # start was consumed durably, and R3 proves a Run without a
                # durable RUN.INTENT unsent.
                return {"ok": True, "plan": payload}
            # The plan_id is the run's start_id: its issue is logged durably
            # so a start that never arrives can later be proven "not accepted".
            self._starts[plan_id] = {
                "start_id": plan_id, "kind": "run", "ppu_alias": alias, "site_id": site,
                "ppu_id": ppu_id, "operation": operation, "operations": operations,
                "job_binding_sha256": binding_sha, "state": "ISSUED",
                "run_id": None, "batch_id": None, "issued_at": _now(), "updated_at": _now()}
            try:
                # Bounded: the oldest start records leave with START.CLOSED.
                self._emit_locked([self._start_event(plan_id, "START.ISSUED", new=True)]
                                  + self._retain_locked(), barrier=True)
            except BaseException:
                self._plans.pop(plan_id, None)
                self._starts.pop(plan_id, None)
                raise
        return {"ok": True, "plan": payload}

    def _check_shared_control(self):
        reason = shared_control_reason(self.shared_control_gate)
        if reason is not None:
            self._control_failure = reason
        if self._journal_failure is not None or self._control_failure is not None:
            raise ProgrammingError(503, "manager_shared_control_failure",
                                   self._journal_failure or self._control_failure)
        refusal = self.storage_refusal()
        if refusal is not None:
            raise ProgrammingError(507, "production_log_storage_unavailable", refusal)

    def start(self, alias: str, body: Mapping[str, Any], *,
              execution_owner_id: str | None = None,
              job_key: Mapping[str, Any] | None = None,
              mock_runtime: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(body, Mapping) or set(body) != {"plan_id", "confirm"}:
            raise ProgrammingError(400, "invalid_request", "run requires only plan_id and confirm")
        if body["confirm"] != CONFIRM_TOKEN:
            raise ProgrammingError(400, "confirmation_required",
                                   "explicit programming confirmation is required")
        self._require_commissioned(alias)
        with self._lock:
            self._check_shared_control()
            plan = self._plans.get(body["plan_id"]) if type(body["plan_id"]) is str else None
            if (plan is None or plan.alias != alias
                    or self.monotonic() - plan.created_monotonic > PLAN_TTL_S):
                raise ProgrammingError(404, "programming_plan_not_found",
                                       "programming plan (Bundle) is missing or expired; prepare again")
            latched = self._unknown_latched(alias, plan.site, execution_owner_id)
            if latched is not None:
                raise ProgrammingError(409, "programming_outcome_unknown_unresolved",
                                       f"run {latched.run_id} ended OUTCOME_UNKNOWN; reconcile and acknowledge first")
            # Backlog = durable ACK intents not being sent right now (lost or
            # failed). A first in-flight ACK per finished Site is not backlog.
            # Per physical PPU (#1871): a failed or removed one stops no other,
            # and a new alias gives the same one no new allowance.
            pending_ack = sum(
                isinstance(r.receipt, dict) and r.receipt.get("evidence_ack_pending") is True
                and r.receipt["ppu_id"] == plan.binding["ppu_id"]
                and r.run_id not in self._ack_inflight for r in self._runs.values())
            if pending_ack >= MAX_RUNS_RETAINED:
                raise ProgrammingError(503, "terminal_evidence_ack_backlog",
                                       "durable terminal evidence ACK backlog requires reconciliation")
            active = [r for r in self._runs.values() if r.alias == alias and r.outcome is None]
            if active and (execution_owner_id is None or any(
                    r.site == plan.site
                    or r.plan.get("execution_owner_id") != execution_owner_id
                    or r.plan.get("resource") != plan.payload["resource"]
                    or r.plan.get("image_asset") != plan.payload["image_asset"]
                    or r.plan.get("active_asset_set") != plan.payload["active_asset_set"]
                    for r in active)):
                raise ProgrammingError(409, "programming_run_in_progress",
                                       "an incompatible programming run is in progress on this PPU")
            if execution_owner_id is not None:
                plan.payload["execution_owner_id"] = execution_owner_id
                if job_key is not None:
                    # CR07: the Run names its Batch, PPU, Site, Cycle and attempt.
                    plan.payload["job_key"] = dict(job_key)
            if mock_runtime is not None:
                if self.ppu_class(alias) != PPU_CLASS_MOCK or execution_owner_id is None:
                    raise ProgrammingError(403, "mock_runtime_class_required",
                                           "Mock runtime settings require a Mock Batch")
                plan.payload["mock_runtime"] = dict(mock_runtime)
            # One plan, one run: a consumed plan can never be re-submitted.
            del self._plans[plan.plan_id]
            run = _Run(run_id=secrets.token_hex(16), alias=alias, site=plan.site,
                       plan=plan.payload)
            self._runs[run.run_id] = run
            # Admission is journalled together with the run, before anything
            # is spawned and before the answer (which may be lost) is sent.
            events = [self._run_event(run, "RUN.ACCEPTED", "ACCEPTED", new=True,
                                      image_sha256=(plan.payload.get("image_asset") or {}).get("sha256"))]
            known = plan.plan_id in self._starts
            if execution_owner_id is None or known:
                # An external (issued) start is consumed durably (B0) before
                # anything is spawned and before the answer, which may be
                # lost, is sent. A Batch's own Runs have no start (D4).
                record = self._starts.setdefault(plan.plan_id, {
                    "start_id": plan.plan_id, "kind": "run", "ppu_alias": alias,
                    "site_id": plan.site, "ppu_id": plan.binding.get("ppu_id"),
                    "operation": plan.operation, "operations": plan.operations,
                    "job_binding_sha256": plan.binding_sha256, "batch_id": None,
                    "issued_at": _now()})
                record.update(state="CONSUMED", run_id=run.run_id, updated_at=_now())
                events.append(self._start_event(
                    plan.plan_id, "START.CONSUMED", new=not known,
                    fields=("state", "run_id", "updated_at")))
            try:
                # A Batch Run needs no barrier here: RUN.INTENT is (R3).
                self._emit_locked(events, barrier=execution_owner_id is None or known)
            except BaseException:
                # Not journalled: nothing is spawned and no run is kept. The
                # start record stays CONSUMED in memory (reconciles UNKNOWN).
                del self._runs[run.run_id]
                raise
        self.spawn(lambda: self._execute(run, plan))
        return {"ok": True, "run": run.as_dict()}

    # ------------------------------------------------ start outcome reconciliation
    def issue_batch_start(self, body: Mapping[str, Any],
                          caller: Machine | None = None) -> dict[str, Any]:
        """Issue the start_id one Batch start must carry. Submits nothing.

        The Batch is owned by the Manager, not by a PPU, so the token it is
        admitted with is not issued under one either (ADR 5.8). Issuing it
        plans nothing, reads no PPU and authorises nothing: every Target of
        the Batch has its own authority verified at admission (ADR 5.3).
        """
        if not isinstance(body, Mapping) or dict(body) != {"kind": "batch"}:
            raise ProgrammingError(400, "invalid_request", "a start ID is issued for kind=batch only")
        with self._lock:
            now = self.monotonic()
            for key in [k for k, at in self._pending_batch_starts.items()
                        if now - at > PLAN_TTL_S]:
                del self._pending_batch_starts[key]
            # Never at the cost of another client's start: excess is refused.
            owners = [self._starts[key].get("submitted_by") for key in self._pending_batch_starts]
            if (len(owners) >= MAX_PENDING_BATCH_STARTS or caller is not None and (
                    owners.count(caller.actor) >= MAX_PENDING_STARTS_PER_MACHINE
                    or len(owners) - owners.count(None) >= MAX_PENDING_MACHINE_STARTS)):
                raise ProgrammingError(
                    429, "programming_start_capacity",
                    "too many unused start IDs; use or void one, or wait until one expires. "
                    "Nothing was issued")
            start_id = secrets.token_hex(16)
            self._pending_batch_starts[start_id] = now
            self._starts[start_id] = {
                "start_id": start_id, "kind": "batch", "ppu_alias": None,
                "start_scope": MANAGER_SCOPE, "site_id": None,
                "targets": None,
                "ppu_id": None, "operation": PROGRAMMING, "operations": None,
                "job_binding_sha256": None, "state": "ISSUED",
                "run_id": None, "batch_id": None, "issued_at": _now(), "updated_at": _now(),
                **({"submitted_by": caller.actor} if caller else {})}
            try:
                # Bounded: the oldest start records leave with START.CLOSED.
                self._emit_locked([self._start_event(start_id, "START.ISSUED", new=True)]
                                  + self._retain_locked(), barrier=True)
            except BaseException:
                self._pending_batch_starts.pop(start_id, None)
                self._starts.pop(start_id, None)
                raise
            return {"ok": True, "start": {"start_id": start_id, "kind": "batch",
                                          "ppu_alias": None, "expires_in_s": PLAN_TTL_S}}

    def _batch_start_startable(self, start_id: object) -> bool:
        issued_at = self._pending_batch_starts.get(start_id) if type(start_id) is str else None
        return issued_at is not None and self.monotonic() - issued_at <= PLAN_TTL_S

    def require_batch_start(self, start_id: object, caller: Machine | None = None) -> None:
        with self._lock:
            if (not self._batch_start_startable(start_id)
                    or not owned(self._starts.get(start_id), caller)):
                raise ProgrammingError(
                    409, "programming_start_not_startable",
                    "this start ID is unknown, was already used, was voided or "
                    "expired; nothing was started")

    def consume_batch_start(self, start_id: str, batch_id: str,
                            targets: list[dict[str, Any]],
                            operation: str = PROGRAMMING) -> None:
        """One start ID admits one Batch; journalled before the Batch exists.

        The record carries the whole Target Set, because that is what was
        admitted. A Batch admitted with some Targets BLOCKED has still
        consumed this ID: those Targets need a NEW start, never a replay.
        """
        with self._lock:
            self.require_batch_start(start_id)
            del self._pending_batch_starts[start_id]
            record = self._starts.setdefault(start_id, {
                "start_id": start_id, "kind": "batch", "ppu_alias": None,
                "start_scope": MANAGER_SCOPE, "ppu_id": None,
                "operation": PROGRAMMING, "operations": None, "job_binding_sha256": None,
                "run_id": None, "issued_at": _now()})
            sites = [site for target in targets for site in target["site_ids"]]
            # A Read Memory Batch (U2) is admitted as "read", never "programming".
            record.update(state="CONSUMED", batch_id=batch_id, operation=operation,
                          targets=[dict(target) for target in targets],
                          site_id=sites[0] if len(sites) == 1 else None,
                          updated_at=_now())
            self._emit_locked([self._start_event(
                start_id, "START.CONSUMED",
                fields=("state", "batch_id", "operation", "targets", "site_id"))], barrier=True)

    def void_start(self, start_id: str, body: Mapping[str, Any],
                   caller: Machine | None = None) -> dict[str, Any]:
        """Operator: a start that was never admitted may never be admitted.

        Removes only an unconsumed plan / Batch start ID. It cannot touch a
        run, a Batch, a Job or a PPU, and it refuses an admitted start. The
        PPU, if the start has one, is read off the journalled record: a Batch
        start has none, and a caller naming one could not prove anything.
        """
        if not isinstance(body, Mapping) or dict(body) != {"void": VOID_TOKEN}:
            raise ProgrammingError(400, "invalid_request", f"void requires void={VOID_TOKEN}")
        with self._lock:
            record = self._starts.get(start_id)
            if record is None or not owned(record, caller):
                raise ProgrammingError(404, "programming_start_not_found",
                                       "no start with this ID is recorded")
            admitted = any((run.plan or {}).get("plan_id") == start_id
                           for run in self._runs.values())
            if record["state"] != "ISSUED" or admitted:
                raise ProgrammingError(409, "programming_start_not_voidable",
                                       "only a start that was never admitted can be voided")
            self._plans.pop(start_id, None)
            self._pending_batch_starts.pop(start_id, None)
            record.update(state="VOIDED", updated_at=_now())
            self._emit_locked([self._start_event(start_id, "START.VOIDED", fields=("state",))])
        return self.reconcile_start(start_id)

    def reconcile_start(self, start_id: str,
                        find_batch: Callable[[str], dict[str, Any] | None] | None = None,
                        caller: Machine | None = None) -> dict[str, Any]:
        """What became of one Start. Read-only: journal and memory only.

        Never contacts a PPU, never submits, retries or acknowledges. A Site
        being idle or a plan being gone is not evidence here; ``NOT_ACCEPTED``
        needs a journalled issue record that was never consumed AND a start
        that can no longer be admitted. Anything unprovable is OUTCOME_UNKNOWN.

        The PPU is an ANSWER here, never a question: it is read off the run,
        the Batch Target Set or the journalled record. A Batch start has none.
        """
        batch = find_batch(start_id) if find_batch is not None else None
        with self._lock:
            record = self._starts.get(start_id)
            run = next((r for r in self._runs.values()
                        if (r.plan or {}).get("plan_id") == start_id), None)
            if not owned(batch or record, caller):
                batch = record = run = None  # answered like an ID that was never recorded
            view: dict[str, Any] = {
                "schema": START_SCHEMA, "start_id": start_id, "ppu_alias": None,
                "kind": None, "state": "OUTCOME_UNKNOWN", "reason": None, "outcome": None,
                "identity": None, "run": None, "batch": None, "acknowledged": None,
                "unknown_run_id": None, "expires_in_s": None,
                "read_only": True, "auto_retry": "DISABLED",
            }

            def unknown(reason: str) -> dict[str, Any]:
                view.update(state="OUTCOME_UNKNOWN", reason=reason)
                return {"ok": True, "reconciliation": view}

            if run is not None:
                plan = run.plan or {}
                if record is not None and record["ppu_alias"] != run.alias:
                    return unknown("START_IDENTITY_MISMATCH")
                if record is not None and (
                        record["kind"] != "run" or record["state"] != "CONSUMED"
                        or record.get("run_id") != run.run_id
                        or record.get("site_id") != run.site
                        or record.get("job_binding_sha256") != plan.get("job_binding_sha256")):
                    return unknown("JOURNAL_INCONSISTENT")
                binding = plan.get("job_binding") if isinstance(plan.get("job_binding"), dict) else {}
                view.update(ppu_alias=run.alias)
                view.update(kind="run", run=run.as_dict(), outcome=run.outcome, identity={
                    "ppu_alias": run.alias, "site_id": run.site, "ppu_id": binding.get("ppu_id"),
                    "operation": plan.get("operation"), "operations": plan.get("operations"),
                    "job_binding_sha256": plan.get("job_binding_sha256")})
                if run.outcome is None:
                    view.update(state="ACCEPTED_RUNNING", reason="RUN_IN_PROGRESS")
                elif run.outcome == "OUTCOME_UNKNOWN":
                    view.update(reason=run.reason or "RUN_OUTCOME_UNKNOWN",
                                acknowledged=run.acknowledged, unknown_run_id=run.run_id)
                elif run.outcome in ("PASS", "FAIL", "BLOCKED"):
                    view.update(state="TERMINAL_CONFIRMED", reason=run.reason)
                else:
                    return unknown("RUN_OUTCOME_UNRECOGNIZED")
                return {"ok": True, "reconciliation": view}
            if batch is not None:
                targets = batch.get("targets") or []
                aliases = [target["ppu_alias"] for target in targets]
                sites = [site for target in targets for site in target["site_ids"]]
                if batch.get("start_id") != start_id or not aliases:
                    return unknown("START_IDENTITY_MISMATCH")
                if record is not None and (
                        record["kind"] != "batch" or record["state"] != "CONSUMED"
                        or record.get("batch_id") != batch.get("batch_id")
                        or record.get("targets") != targets):
                    return unknown("JOURNAL_INCONSISTENT")
                # One Target: the Batch has a PPU. Several: it has none, and
                # saying otherwise would name a PPU the Batch does not belong to.
                single = aliases[0] if len(aliases) == 1 else None
                view.update(ppu_alias=single)
                attempts = [attempt for unit in batch.get("units") or []
                            for attempt in unit.get("attempts") or []]
                view.update(kind="batch", batch=batch, outcome=batch.get("outcome"), identity={
                    "ppu_alias": single, "site_id": sites[0] if len(sites) == 1 else None,
                    "targets": targets, "ppu_id": None,
                    "operation": batch.get("operation") or PROGRAMMING,
                    "operations": batch.get("operations"),
                    "job_binding_sha256": (attempts[-1].get("job_binding_sha256")
                                           if attempts else None)})
                outcome = batch.get("outcome")
                if outcome is None:
                    view.update(state="ACCEPTED_RUNNING", reason="BATCH_IN_PROGRESS")
                elif outcome == "OUTCOME_UNKNOWN":
                    current = batch.get("current_run")
                    view.update(reason=batch.get("reason") or "BATCH_OUTCOME_UNKNOWN")
                    if isinstance(current, dict) and current.get("outcome") == "OUTCOME_UNKNOWN":
                        view.update(acknowledged=bool(current.get("acknowledged")),
                                    unknown_run_id=current.get("run_id"))
                elif outcome in ("PASS", "FAIL", "PARTIAL", "BLOCKED"):
                    view.update(state="TERMINAL_CONFIRMED", reason=batch.get("reason"))
                else:
                    return unknown("BATCH_OUTCOME_UNRECOGNIZED")
                return {"ok": True, "reconciliation": view}
            if record is None:
                return unknown("START_NOT_RECORDED")
            view.update(ppu_alias=record["ppu_alias"])
            view.update(kind=record["kind"], identity={
                "ppu_alias": record["ppu_alias"], "site_id": record.get("site_id"),
                "targets": record.get("targets"),
                "ppu_id": record.get("ppu_id"), "operation": record.get("operation"),
                "operations": record.get("operations"),
                "job_binding_sha256": record.get("job_binding_sha256")})
            if record["state"] == "VOIDED":
                view.update(state="NOT_ACCEPTED", reason="START_VOIDED_BEFORE_ADMISSION")
            elif record["state"] == "CONSUMED":
                settled = record.get("outcome")
                if settled in ("PASS", "FAIL", "PARTIAL", "BLOCKED"):
                    # The Run / Batch closed; its start kept the outcome.
                    view.update(state="TERMINAL_CONFIRMED", reason=record.get("reason"),
                                outcome=settled)
                elif settled == "OUTCOME_UNKNOWN":
                    view.update(reason=record.get("reason") or "RUN_OUTCOME_UNKNOWN",
                                outcome=settled)
                else:
                    # Admitted, but the run / Batch record is gone: never "not run".
                    return unknown("ADMITTED_RECORD_MISSING")
            else:
                now = self.monotonic()
                plan_held = self._plans.get(start_id)
                left = None
                if record["kind"] == "run" and plan_held is not None:
                    left = PLAN_TTL_S - (now - plan_held.created_monotonic)
                elif record["kind"] == "batch" and self._batch_start_startable(start_id):
                    left = PLAN_TTL_S - (now - self._pending_batch_starts[start_id])
                if left is not None and left >= 0:
                    # A delayed Start request could still be admitted.
                    view.update(state="ACCEPTANCE_PENDING", reason="START_STILL_ADMISSIBLE",
                                expires_in_s=int(left))
                else:
                    view.update(state="NOT_ACCEPTED",
                                reason="START_NEVER_ADMITTED_AND_NO_LONGER_ADMISSIBLE")
            return {"ok": True, "reconciliation": view}

    def run_status(self, alias: str, run_id: str) -> dict[str, Any]:
        with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.alias != alias:
                raise ProgrammingError(404, "programming_run_not_found", "programming run was not found")
            return {"ok": True, "run": run.as_dict()}

    def unknown_runs(self) -> dict[str, Any]:
        """Every open UNKNOWN Run, from memory: no PPU is asked. Read-only."""
        with self._lock:
            rows = [self._unknown_row(run) for run in sorted(
                self._runs.values(), key=lambda run: (run.created_at, run.alias, run.site))
                if run.outcome == "OUTCOME_UNKNOWN" and not run.acknowledged]
        classes: dict[str, str] = {}
        for row in rows:
            alias = row["ppu_alias"]
            if alias not in classes:
                try:
                    classes[alias] = self.ppu_class(alias)
                except ProgrammingError:
                    classes[alias] = PPU_CLASS_UNKNOWN
            row["ppu_class"] = classes[alias]
        return {"ok": True, "unknown_runs": rows}

    @staticmethod
    def _unknown_row(run: _Run) -> dict[str, Any]:
        return {"run_id": run.run_id, "ppu_alias": run.alias, "site_id": run.site,
                "job_id": (run.job or {}).get("job_id"), "reason": run.reason,
                "created_at": run.created_at, "updated_at": run.updated_at,
                "batch_id": run.plan.get("execution_owner_id"), "ppu_record": run.ppu_record}

    def unknown_run(self, run_id: str) -> dict[str, Any]:
        """One open UNKNOWN Run with what its PPU recorded (#1857).

        Reads the exact Receipt, once it is proven never again. The Run stays
        OUTCOME_UNKNOWN: nothing is acknowledged, resubmitted or logged here.
        """
        with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.outcome != "OUTCOME_UNKNOWN" or run.acknowledged:
                raise ProgrammingError(404, "programming_run_not_found",
                                       "open OUTCOME_UNKNOWN run was not found")
            known, job_id = run.ppu_record, (run.job or {}).get("job_id")
        if known is None or known["state"] != "RECORDED":
            found = self._read_unknown_receipt(run, job_id)
            with self._lock:
                if not run.acknowledged:  # never other than what was logged
                    run.ppu_record = found
        with self._lock:
            return {"ok": True, "unknown_run": self._unknown_row(run)}

    def _read_unknown_receipt(self, run: _Run, job_id: str | None) -> dict[str, Any]:
        if job_id is None:
            return _ppu_record("NO_PROOF", "NO_JOB_ID")
        try:
            client = self.gateway_client_factory(
                self._record(run.alias).endpoint, self.request_timeout_s)
            job = self._gateway_get_direct(
                client, "/api/jobs/" + quote(job_id, safe="") + "/receipt").get("job")
        except _StepFailure as exc:
            if exc.reason == "GATEWAY_READ_HTTP_404":
                return _ppu_record("NO_PROOF", "RECEIPT_MISSING")
            return _ppu_record("NOT_READ", "PPU_NOT_READ")
        except Exception:  # noqa: BLE001 - the operator can still acknowledge
            return _ppu_record("NOT_READ", "PPU_NOT_READ")
        return _judge_unknown_receipt(run, job)

    def acknowledge(self, alias: str, run_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(body, Mapping) or set(body) != {"acknowledge"} or body["acknowledge"] != ACK_TOKEN:
            raise ProgrammingError(400, "invalid_request",
                                   f"acknowledge requires acknowledge={ACK_TOKEN}")
        with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.alias != alias:
                raise ProgrammingError(404, "programming_run_not_found", "programming run was not found")
            if run.outcome != "OUTCOME_UNKNOWN":
                raise ProgrammingError(409, "programming_run_not_unknown",
                                       "only OUTCOME_UNKNOWN runs require acknowledgement")
            run.acknowledged = True
            run.updated_at = _now()
            self._emit_locked([self._run_event(
                run, "RUN.UNKNOWN_ACKNOWLEDGED", "OUTCOME_UNKNOWN acknowledged",
                fields=("acknowledged",),
                ppu_record=run.ppu_record or _ppu_record("NOT_READ", "PPU_NOT_READ"))], barrier=True)
            self._emit_locked(self._retain_locked())
            return {"ok": True, "run": run.as_dict()}

    # ---------------------------------------------------------------- execution
    def _execute(self, run: _Run, plan: _Plan) -> None:
        try:
            self._execute_run(run, plan)
        except Exception as exc:
            # Even a failed terminal journal write must leave an observable
            # unknown, never a permanently running thread with no result.
            with self._lock:
                run.state, run.outcome = "finished", "OUTCOME_UNKNOWN"
                run.reason = f"RUN_CONTROL_FAILURE_{type(exc).__name__}"
                run.updated_at = _now()
                try:
                    self._emit_locked([self._run_event(
                        run, "RUN.RESULT", _run_result_detail(run),
                        fields=("state", "outcome", "reason", "steps", "job"))])
                except Exception:
                    pass  # failure latch prevents any subsequent Start

    def _execute_run(self, run: _Run, plan: _Plan) -> None:
        try:
            record = self._record(run.alias)
            with shared_boundary("GATEWAY_CLIENT_CONFIGURATION"):
                client = self.gateway_client_factory(record.endpoint, self.request_timeout_s)
            # LOM-P2A-2 G13: Job submission is signed under the enrolled controller.
            signer = getattr(self.coordinator, "gateway_signer", None)
            if signer is not None and hasattr(client, "write_signer"):
                client.write_signer = signer(run.alias)
            self._update(run, state="preflight", persist=False)
            session = self._batch_session(run.alias, plan.payload.get("execution_owner_id"))
            active = (session["assets"] if session is not None else
                      self._timed_bootstrap_read(run.alias, self.coordinator.assets, "assets"))
            expected_set = plan.payload["active_asset_set"]["asset_set_sha256"]
            if not (active.get("state") == "ACTIVE"
                    and active.get("asset_set_sha256") == expected_set):
                raise _StepFailure("ACTIVE_SET_CHANGED_SINCE_PLAN")
            self._update(run, state="submitting", persist=False)
            started = self.monotonic() if os.environ.get("PLASMA_M0_TIMING") == "1" else None
            try:
                ready = self._readiness(client, run.site,
                                None if plan.route.flash_profile is None else plan.route.site_interface,
                                plan.payload.get("execution_owner_id"), run.alias)
            finally:
                if started is not None:
                    _m0_timing("manager_presubmit_readiness", run_id=run.run_id,
                               plan_id=plan.plan_id, ppu_alias=run.alias, site_id=run.site,
                               duration_ms=round((self.monotonic() - started) * 1000, 3))
            # U4: this one readiness read, immediately before the single
            # submission, is the run's preflight. An earlier identical read
            # (two PPU HTTP calls and one full Active Set verification per
            # attempt) proved nothing this one does not prove later.
            self._step(run, "PREFLIGHT", "PASS", persist=False)
            # The PPU itself must prove the Resources the Job is bound to.
            report = ready.get("active_resources")
            if not (isinstance(report, dict) and report.get("state") == "VERIFIED"
                    and report.get("asset_set_sha256") == expected_set
                    and report.get("resource_set_sha256") == plan.resource_set_sha256
                    and ready.get("ppu_id") == plan.binding["ppu_id"]):
                raise _StepFailure("RESOURCE_IDENTITY_NOT_CONFIRMED")
            if plan.route.flash_profile is None:
                try:
                    caps = profile_v2.parse_provider_execution_capabilities(
                        report.get("execution_capabilities"))
                except profile_v2.ProfileV2Error as exc:
                    raise _StepFailure("PROVIDER_CAPABILITIES_NOT_CONFIRMED", outcome="BLOCKED") from exc
                if plan.capabilities is None or caps.sha256 != plan.capabilities.sha256:
                    raise _StepFailure("PROVIDER_CAPABILITIES_CHANGED", outcome="BLOCKED")
            self._step(run, "RESOURCE_REUSE", "PPU_VERIFIED", persist=False,
                       asset_set_sha256=expected_set,
                       resource_set_sha256=plan.resource_set_sha256,
                       generation=report.get("generation"))
            try:
                job_id, unanswered = self._submit_once(run, plan, client), None
            except _SubmissionUnanswered as exc:
                # Never sent again: only the recorded Job ID is looked up.
                job_id, unanswered = run.job["job_id"], exc
                self._record_unanswered(run, plan, exc)
            job = self._poll_job(run, client, job_id, unanswered)
            self._verify(run, plan, job, client)
        except _OutcomeUnknown as exc:
            self._update(run, state="finished", outcome="OUTCOME_UNKNOWN", reason=exc.reason)
        except _StepFailure as exc:
            self._update(run, state="finished", outcome=exc.outcome, reason=exc.reason)
        except SharedControlError as exc:
            with self._lock:
                self._control_failure = str(exc)
            self._update(run, state="finished", outcome="BLOCKED", reason="manager_shared_control_failure")
        except ProgrammingError as exc:
            self._update(run, state="finished", outcome="BLOCKED", reason=exc.code)
        except Exception as exc:  # noqa: BLE001 - any unexpected error is reported, never retried
            with self._lock:
                run.state, run.outcome = "finished", "OUTCOME_UNKNOWN"
                run.reason = f"UNEXPECTED_{type(exc).__name__}"
                run.updated_at = _now()
                try:
                    self._emit_locked([self._run_event(
                        run, "RUN.RESULT", _run_result_detail(run),
                        fields=("state", "outcome", "reason", "steps", "job"))])
                except Exception:
                    pass  # failure latch prevents any subsequent Start


    def _activate_bundle(self, alias: str, bundle: bundle_v3.ProgrammingBundle, *,
                         step: Callable[..., None], began: Callable[[], None] = lambda: None,
                         on_queued: Callable[[dict[str, Any]], None] = lambda _a: None) -> None:
        """B1 upload -> B2 admit -> B3 activate one Bundle (never an FPGA load).

        The one implementation of Manager-driven activation. A failure up to
        B2, or the PPU's own refusal of B3, is definitive (``_StepFailure``);
        any other failure once B3 may have been submitted is
        ``_OutcomeUnknown`` and is never resubmitted.
        """
        archive, digest = bundle.archive, bundle.archive_sha256

        def rejected(reason: str, answer: Any) -> _StepFailure:
            step("B1_UPLOAD", "FAIL", **_refusal(answer))
            return _StepFailure(reason)
        if not self.gate.try_begin_platform_launch(alias):
            raise _StepFailure("PPU_CONTROL_PLANE_BUSY", outcome="BLOCKED")
        try:
            began()
            try:
                status, created = self.coordinator.create_upload(
                    alias, {"size": len(archive), "sha256": digest, "reuse": True})
                upload = created.get("upload") if isinstance(created, dict) else None
                upload_id = upload.get("upload_id") if isinstance(upload, dict) else None
                if status not in (200, 201) or type(upload_id) is not str:
                    raise rejected("B1_UPLOAD_REJECTED", created)
                # The PPU still holds these bytes and has just hashed them.
                reused = upload.get("state") == "committed" and upload.get("sha256") == digest
                for offset in range(0, 0 if reused else len(archive), UPLOAD_CHUNK_BYTES):
                    part = archive[offset:offset + UPLOAD_CHUNK_BYTES]
                    status, receipt = self.coordinator.append_chunk(alias, upload_id, {
                        "offset": offset, "data_base64": base64.b64encode(part).decode("ascii"),
                        "sha256": bundle_v3.sha256_hex(part)})
                    got = receipt.get("upload") if isinstance(receipt, dict) else None
                    if status != 200 or not isinstance(got, dict) or got.get("received_bytes") != offset + len(part):
                        raise rejected("B1_CHUNK_REJECTED", receipt)
                if not reused:
                    status, created = self.coordinator.commit_upload(alias, upload_id)
                got = created.get("upload") if isinstance(created, dict) else None
                if status != 200 or not isinstance(got, dict) or got.get("state") != "committed" \
                        or got.get("sha256") != digest:
                    raise rejected("B1_COMMIT_REJECTED", created)
                step("B1_UPLOAD", "PASS", upload_id=upload_id, size=len(archive), reused=reused)
                status, admitted = self.coordinator.start_deployment(
                    alias, {"kind": "bundle", "upload_id": upload_id, "archive_sha256": digest})
                b2 = admitted.get("deployment") if isinstance(admitted, dict) else None
                if status not in (200, 202) or not isinstance(b2, dict) or b2.get("state") != "admitted" \
                        or type(b2.get("transaction_id")) is not str:
                    raise _StepFailure("B2_ADMISSION_REJECTED")
                admission_tx = b2["transaction_id"]
                step("B2_ADMIT", "PASS", transaction_id=admission_tx)
            except _StepFailure:
                raise
            except Exception as exc:  # B1/B2 never activate anything: definitive failure.
                raise _StepFailure(f"B1_B2_FAILED_{type(exc).__name__}") from exc
            # From here only the PPU's own refusal is definitive: B3 may have started.
            b3_tx = self._submit_deployment(alias, {
                "kind": "bundle", "upload_id": upload_id, "archive_sha256": digest,
                "admission_transaction_id": admission_tx, "mode": "activate",
                "fpga_load": False}, admission_tx, "B3", step)
            on_queued({"upload_id": upload_id, "admission_transaction_id": admission_tx,
                    "b3_transaction_id": b3_tx, "mode": "activate", "fpga_load": False})
        finally:
            self.gate.end_platform_launch(alias)
        try:
            self._await_deployment(alias, b3_tx, "B3")
        except _StepFailure as exc:
            step("B3_ACTIVATE", "FAIL", transaction_id=b3_tx, **exc.refusal)
            raise
        step("B3_ACTIVATE", "PASS", transaction_id=b3_tx)

    def _submit_deployment(self, alias: str, body: Mapping[str, Any], replaces: str,
                           prefix: str, step: Callable[..., None]) -> str:
        """Send one B3 or FPGA switch and return its transaction ID. Never sends twice.

        ``replaces``: the admission or plan transaction that the request names.
        Without a usable answer the PPU's own record is read (#1918): only a
        record that ``is_submission`` proves is this request. While it is still
        ``replaces``, the PPU may yet accept the request, so it is read again
        within the age limit of ``_await_deployment``. Anything else is UNKNOWN.
        """
        try:
            status, answer = self.coordinator.start_deployment(alias, body)
            sent = answer.get("deployment") if isinstance(answer, dict) else None
            if (status not in (200, 202) or not isinstance(sent, dict)
                    or type(sent.get("transaction_id")) is not str):
                raise ValueError("the answer names no transaction")
            step(f"{prefix}_SUBMIT", "QUEUED", transaction_id=sent["transaction_id"])
            return sent["transaction_id"]
        except BootstrapRequestRefused as exc:
            step(f"{prefix}_SUBMIT", "BLOCKED", code=exc.code)
            raise _StepFailure(f"{prefix}_SUBMISSION_REFUSED", outcome="BLOCKED") from exc
        except Exception as exc:  # noqa: BLE001 - the PPU may have accepted it
            lost = exc
        step(f"{prefix}_SUBMIT", "UNANSWERED", error=type(lost).__name__)
        unknown = _OutcomeUnknown(f"{prefix}_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT")
        deadline = self.monotonic() + self.poll_interval_s + 4 * self.request_timeout_s
        while True:
            try:
                record = self._timed_bootstrap_read(
                    alias, self.coordinator.deployment_record, "deployment")
            except Exception as exc:  # noqa: BLE001 - judged here
                if not isinstance(exc, BootstrapManagerError) or isinstance(exc, BootstrapCredentialError):
                    raise unknown from exc
            else:
                found = record.get("transaction_id") if isinstance(record, dict) else None
                if type(found) is str and found != replaces and is_submission(record, body):
                    step(f"{prefix}_SUBMIT", "FOUND", transaction_id=found)
                    return found
                if found != replaces:
                    raise unknown from lost
            if self.monotonic() >= deadline:
                raise unknown from lost
            self.sleep(self.poll_interval_s)

    def _await_deployment(self, alias: str, transaction_id: str, prefix: str,
                          deadline_s: float | None = None) -> dict[str, Any]:
        """Poll one submitted Bootstrap transaction to a proven terminal state.

        Only ``succeeded`` with PASS evidence returns; ``failed`` is definitive;
        anything else (unreadable, another transaction, unknown state, deadline)
        is ``_OutcomeUnknown`` and is never resubmitted. Only the PPU's
        authenticated record counts. A failed read is no evidence, not a
        verdict (#1850): it is read again within the age limit of the last
        successful read, which failures never extend. A refused credential or
        device identity is a verdict at once.
        """
        read_at = self.monotonic()
        deadline = read_at + (self.deployment_deadline_s if deadline_s is None else deadline_s)
        max_age = self.poll_interval_s + 4 * self.request_timeout_s
        while True:
            started = self.monotonic()
            try:
                deployment = self._timed_bootstrap_read(
                    alias, self.coordinator.deployment_record, "deployment") or {}
            except Exception as exc:
                if (not isinstance(exc, BootstrapManagerError) or isinstance(exc, BootstrapCredentialError)
                        or self.monotonic() >= min(deadline, read_at + max_age)):
                    raise _OutcomeUnknown(f"{prefix}_STATE_UNKNOWN_DO_NOT_RESUBMIT") from exc
                self.sleep(self.poll_interval_s)
                continue
            read_at = started
            if deployment.get("transaction_id") != transaction_id:
                raise _OutcomeUnknown(f"{prefix}_TRANSACTION_IDENTITY_UNKNOWN")
            state = deployment.get("state")
            if state == "succeeded":
                result = deployment.get("result")
                if not isinstance(result, dict) or result.get("result") != "PASS":
                    raise _OutcomeUnknown(f"{prefix}_SUCCESS_EVIDENCE_MISSING")
                return deployment
            if state in ("failed",):
                failure = _StepFailure(f"{prefix}_FAILED")
                result = deployment.get("result")
                storage = result.get("storage") if isinstance(result, dict) else None
                failure.refusal = _refusal({"code": deployment.get("error_code"),
                                            **(storage if isinstance(storage, dict) else {})})
                raise failure
            if state not in ("queued", "running"):
                raise _OutcomeUnknown(f"{prefix}_STATE_{str(state).upper()}")
            if self.monotonic() >= deadline:
                raise _OutcomeUnknown(f"{prefix}_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT")
            self.sleep(self.poll_interval_s)

    def resolve_batch_fpga(self, alias: str, site_ids: list[int], operations: list[str], *,
                           step: Callable[..., None],
                           expected_asset_set_sha256: str | None = None,
                           platform_block: Callable[[], tuple[str, str] | None]
                           = lambda: None) -> bool:
        """ADR-0004: make the loaded FPGA Image fit this Batch BEFORE its Reservation.

        Plan (read-only on the PPU): ``reuse`` returns False untouched;
        ``refuse`` blocks this PPU with the Coordinator's code; ``switch``
        submits the one owner-authorized execute and polls it like B3, then
        returns True. Unless the PPU itself refused it, a failure after
        submission is ``_OutcomeUnknown``. Neither is resubmitted. Nothing here
        touches a DUT.
        """
        status, planned = self.coordinator.start_deployment(alias, {
            "kind": "fpga-resolve",
            "requirement": {"site_ids": list(site_ids), "operations": list(operations)}})
        record = planned.get("deployment") if isinstance(planned, dict) else None
        result = record.get("result") if isinstance(record, dict) else None
        plan = result.get("plan") if isinstance(result, dict) else None
        if status != 200:
            raise _StepFailure("FPGA_RESOLVE_PLAN_REJECTED", outcome="BLOCKED")
        if (not isinstance(plan, dict)
                or result.get("stage") != "fpga_resolution_plan"
                or plan.get("decision") not in {"reuse", "switch", "refuse"}
                or type(plan.get("code")) is not str):
            raise _StepFailure("FPGA_RESOLVE_PLAN_INVALID", outcome="BLOCKED")
        if (expected_asset_set_sha256 is not None and plan["decision"] != "refuse"
                and plan.get("asset_set_sha256") != expected_asset_set_sha256):
            raise _StepFailure("FPGA_RESOLUTION_CHANGED", outcome="BLOCKED")
        if plan["decision"] == "reuse":
            step("FPGA_RESOLVE", "PASS", decision="reuse", image_id=plan.get("image_id"))
            return False
        if plan["decision"] == "refuse":
            step("FPGA_RESOLVE", "BLOCKED", decision="refuse", code=plan["code"])
            raise _StepFailure(plan["code"], outcome="BLOCKED")
        plan_tx, digest = record.get("transaction_id"), plan.get("asset_set_sha256")
        if record.get("state") != "fpga_planned" or type(plan_tx) is not str \
                or type(digest) is not str:
            raise _StepFailure("FPGA_RESOLVE_PLAN_INVALID", outcome="BLOCKED")
        step("FPGA_RESOLVE", "PLANNED", decision="switch", image_id=plan.get("image_id"),
             asset_set_sha256=digest, transaction_id=plan_tx)
        # The same gates as a B3 activation, asked only because the PL changes.
        # Without a Batch owner: a load reaches the pins of every Site, so an
        # unacknowledged OUTCOME_UNKNOWN on any of them still blocks it.
        if self._active_run(alias) is not None:
            raise _StepFailure("RUN_IN_PROGRESS", outcome="BLOCKED")
        blocked = platform_block() or self.target_block(alias, site_ids[0])
        if blocked is not None:
            raise _StepFailure(blocked[1], outcome="BLOCKED", failure_domain=blocked[0])
        if not self.gate.try_begin_platform_launch(alias):
            raise _StepFailure("PPU_CONTROL_PLANE_BUSY", outcome="BLOCKED")
        try:
            try:
                # From here only the PPU's own refusal is definitive: the switch may run.
                switch_tx = self._submit_deployment(alias, {
                    "kind": "fpga-resolve", "plan_transaction_id": plan_tx,
                    "asset_set_sha256": digest}, plan_tx, "FPGA_SWITCH", step)
            finally:
                self.gate.end_platform_launch(alias)
            self._await_deployment(alias, switch_tx, "FPGA_SWITCH",
                                   max(self.deployment_deadline_s, FPGA_SWITCH_RESULT_S))
        except _OutcomeUnknown as exc:
            # The Bootstrap refuses another plan while this transaction is
            # running or unreconciled, so the next Batch cannot resubmit it.
            raise _StepFailure(exc.reason, outcome="OUTCOME_UNKNOWN",
                               failure_domain=TARGET_TRANSACTION_UNKNOWN) from exc
        step("FPGA_RESOLVE", "PASS", decision="switch", image_id=plan.get("image_id"),
             transaction_id=switch_tx)
        return True

    def _submit_once(self, run: _Run, plan: _Plan, client: Any) -> str:
        # Job Image source (OFE-1B): the user's Operation + exact Binding; the
        # Image travels once with the Job, never as a new Resource Bundle.
        payload: dict[str, Any] = {
            "site_id": run.site, "job_id": new_job_id(),
            "timeout_s": float(plan.payload["job_timeout_s"]),
            "target": plan.route.icpn, "provider": plan.route.provider_id,
            "profile": plan.route.profile_id, "job_binding": plan.binding,
            "execution_intent": {key: plan.payload["execution"][key] for key in (
                "target_finalization", "profile_snapshot_sha256",
                "provider_capabilities_sha256")},
            # A programming Job is addressed by its list, never by one operation.
            **({"operation": plan.operation} if plan.operations is None
               else {"operations": plan.operations}),
        }
        # U7: the PPU admits a Programming Job only under the Batch's ACTIVE
        # Resource Reservation; without one nothing is sent (BLOCKED, not UNKNOWN).
        session = self._batch_session(run.alias, plan.payload.get("execution_owner_id"))
        if session is None:
            raise _StepFailure("RESOURCE_RESERVATION_MISSING", outcome="BLOCKED")
        payload["execution_owner_id"] = plan.payload["execution_owner_id"]
        payload["resource_reservation_token"] = session["reservation"]["token"]
        if plan.payload.get("mock_runtime") is not None:
            payload["mock_runtime"] = plan.payload["mock_runtime"]
        # A Batch reservation supplies the maximum number of initially ready
        # lanes. A short bounded gather window never waits for an unready Site.
        key = (run.alias, payload["execution_owner_id"],
               payload["resource_reservation_token"],
               plan.binding["ppu_id"], plan.resource_set_sha256,
               json.dumps(plan.image_asset, sort_keys=True) if plan.image is not None else "")
        with self._submission_lock:
            group = self._submission_groups.get(key)
            leader = group is None
            if leader:
                group = {"entries": [], "ready": threading.Event(),
                         "done": threading.Event(), "results": {}}
                self._submission_groups[key] = group
            group["entries"].append((run, plan, payload, client))
            if len(group["entries"]) >= min(32, session.get("dispatch_sites", 1)):
                group["ready"].set()
        if leader:
            entries = []
            try:
                if session.get("dispatch_sites", 1) > 1:
                    group["ready"].wait(self.submission_gather_window_s)
                with self._submission_lock:
                    self._submission_groups.pop(key, None)
                    entries = list(group["entries"])
                group["results"] = self._dispatch_job_command(entries)
            except BaseException as exc:
                # A leader exit cannot leave followers waiting or authorize a
                # resend after the durable intent/send boundary became unclear.
                group["results"] = {entry[0].run_id: (
                    exc if isinstance(exc, Exception) else
                    _OutcomeUnknown("JOB_COMMAND_LEADER_UNKNOWN_DO_NOT_RESUBMIT"))
                    for entry in (entries or group["entries"])}
            finally:
                with self._submission_lock:
                    self._submission_groups.pop(key, None)
                group["done"].set()
        else:
            if not group["done"].wait(self.submission_follower_deadline_s):
                raise _OutcomeUnknown("JOB_COMMAND_FOLLOWER_DEADLINE_DO_NOT_RESUBMIT")
        outcome = group["results"][run.run_id]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def _dispatch_job_command(self, entries: list[tuple[Any, Any, dict[str, Any], Any]]) -> dict[str, Any]:
        """Persist every intent, send one shared Image, judge each Site's ACK."""
        alias = entries[0][0].alias
        if not self.gate.try_begin_managed_write(alias):
            raise _StepFailure("PPU_PLATFORM_MAINTENANCE_STARTING", outcome="BLOCKED")
        try:
            with self._lock:
                self._check_shared_control()
                if any(self._unknown_latched(alias, run.site, run.plan.get("execution_owner_id"))
                       for run, _, _, _ in entries):
                    raise _StepFailure("OUTCOME_UNKNOWN_UNRESOLVED", outcome="BLOCKED")
                sites = [run.site for run, _, _, _ in entries]
                job_ids = [payload.get("job_id") for _, _, payload, _ in entries]
                owners = {payload.get("execution_owner_id") for _, _, payload, _ in entries}
                tokens = {payload.get("resource_reservation_token") for _, _, payload, _ in entries}
                ppu_ids = {plan.binding["ppu_id"] for _, plan, _, _ in entries}
                resources = {plan.resource_set_sha256 for _, plan, _, _ in entries}
                image_ids = {json.dumps(plan.image_asset, sort_keys=True)
                             if plan.image is not None else "" for _, plan, _, _ in entries}
                if (not 1 <= len(entries) <= 32 or len(sites) != len(set(sites))
                        or len(job_ids) != len(set(job_ids))
                        or any(type(job_id) is not str or not job_id for job_id in job_ids)
                        or any(run.alias != alias or payload.get("site_id") != run.site
                               for run, _, payload, _ in entries)
                        or len(owners) != 1 or None in owners
                        or len(tokens) != 1 or None in tokens
                        or len(ppu_ids) != 1 or len(resources) != 1
                        or len(image_ids) != 1):
                    raise _StepFailure("JOB_COMMAND_IDENTITY_INVALID", outcome="BLOCKED")
                owner = next(iter(owners))
                session = self._batch_session(alias, owner)
                if (session is None or session["reservation"].get("token")
                        != next(iter(tokens))):
                    raise _StepFailure("RESOURCE_RESERVATION_CHANGED", outcome="BLOCKED")
                for run, plan, payload, _ in entries:
                    run.job_submission_count = 1
                    run.job = {
                        "job_id": payload["job_id"], "site_id": run.site,
                        "plan_id": plan.plan_id,
                        "job_binding_sha256": plan.binding_sha256,
                        "batch_id": payload["execution_owner_id"],
                        "state": "submission_intent"}
                    run.updated_at = _now()
                # B1: every Submission Intent of this command is durable
                # before the one POST that may create the Jobs.
                # For a Work Order the same line reserves the unit's quota.
                self._emit_locked([self._run_event(
                    run, "RUN.INTENT", f"JOB {run.job['job_id']} intent",
                    fields=("job", "job_submission_count"), severity="INFO",
                    **({"reservation": run.plan["job_key"]["reservation"]}
                       if (run.plan.get("job_key") or {}).get("reservation") else {}))
                    for run, _, _, _ in entries], barrier=True)
            command = {"jobs": [payload for _, _, payload, _ in entries]}
            image = entries[0][1].image
            if image is not None:
                command["image_asset"] = entries[0][1].image_asset
                command["asset_base64"] = base64.b64encode(image).decode("ascii")
            started = self.monotonic()
            try:
                status, _headers, body = entries[0][3].relay(
                    "POST", "/api/jobs",
                    headers={"Accept": "application/json", "Content-Type": "application/json"},
                    body=json.dumps(command, sort_keys=True).encode("utf-8"),
                    timeout_s=max(self.request_timeout_s, 18.0), max_response_bytes=65536)
            except (PPUHTTPError, TimeoutError, ConnectionError) as exc:
                raise _SubmissionUnanswered(started, self.monotonic() - started, exc) from exc
            except Exception as exc:
                # For the diagnosis only, logged with RUN.RESULT: one error type
                # covers a Job never sent and an answer without a valid proof.
                # Only our own fixed texts: others can quote a request header.
                detail = str(exc)[:200] if isinstance(exc, BootstrapManagerError) else None
                for run, plan, payload, _ in entries:
                    self._step(run, f"{plan.operation.upper()}_SUBMIT", "UNKNOWN",
                               job_id=payload["job_id"], error=type(exc).__name__, detail=detail,
                               elapsed_ms=round((self.monotonic() - started) * 1000))
                raise _OutcomeUnknown("JOB_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT") from exc
            finally:
                _m0_timing("manager_submit_http", ppu_alias=alias,
                           site_ids=sites, jobs_per_command=len(entries),
                           duration_ms=round((self.monotonic() - started) * 1000, 3))
        finally:
            self.gate.end_managed_write(alias)
        if status != 202:
            try:
                rejection = json.loads(body)
            except (TypeError, ValueError):
                rejection = None
            if (400 <= status < 500 and isinstance(rejection, dict)
                    and rejection.get("ok") is False
                    and rejection.get("submission_state") == "not_dispatched"
                    and isinstance(rejection.get("error"), dict)):
                raise _StepFailure(f"JOB_SUBMISSION_REJECTED_HTTP_{status}")
            raise _OutcomeUnknown(f"JOB_SUBMISSION_HTTP_{status}_DO_NOT_RESUBMIT")
        try:
            response = json.loads(body)
            if not isinstance(response, dict) or response.get("ok") is not True:
                raise ValueError("PPU Job response is not successful")
            admissions = response.get("admissions")
            if not isinstance(admissions, list):
                raise ValueError("admissions missing")
        except (TypeError, ValueError, AttributeError) as exc:
            raise _OutcomeUnknown("JOB_ADMISSION_MALFORMED_DO_NOT_RESUBMIT") from exc
        expected_sites = {run.site for run, _, _, _ in entries}
        expected_jobs = {payload["job_id"] for _, _, payload, _ in entries}
        if any(not isinstance(row, dict) or type(row.get("site_id")) is not int
               or row["site_id"] not in expected_sites
               or type(row.get("job_id")) is not str
               or row["job_id"] not in expected_jobs for row in admissions):
            raise _OutcomeUnknown("JOB_ADMISSION_EXTRA_OR_INVALID_DO_NOT_RESUBMIT")
        results: dict[str, Any] = {}
        acknowledged = []
        for run, plan, payload, _ in entries:
            matches = [row for row in admissions if row["site_id"] == run.site]
            if (len(matches) != 1 or matches[0]["job_id"] != payload["job_id"]
                    or sum(row["job_id"] == payload["job_id"] for row in admissions) != 1):
                results[run.run_id] = _OutcomeUnknown("JOB_ADMISSION_IDENTITY_UNKNOWN_DO_NOT_RESUBMIT")
                continue
            row = matches[0]
            if type(row.get("accepted")) is not bool:
                results[run.run_id] = _OutcomeUnknown("JOB_ADMISSION_VERDICT_UNKNOWN_DO_NOT_RESUBMIT")
                continue
            if row["accepted"] is False:
                error = row.get("error")
                if (row.get("not_enqueued") is True and row.get("job") is None
                        and isinstance(error, dict)
                        and error.get("job_id") == payload["job_id"]
                        and type(error.get("site_id")) is int
                        and error["site_id"] == run.site
                        and error.get("error_code") in {code.value for code in ErrorCode}
                        and type(error.get("error_type")) is str and error["error_type"]
                        and type(error.get("message")) is str and error["message"]
                        and type(error.get("recoverable")) is bool
                        and error.get("error_code") != ErrorCode.DUPLICATE_JOB.value):
                    if (error.get("error_code") == ErrorCode.PPU_BUSY.value
                            and isinstance(error.get("context"), dict)
                            and error["context"].get("receipt_backpressure") is True):
                        results[run.run_id] = _StepFailure("PPU_RECEIPT_BACKPRESSURE", outcome="BLOCKED")
                    elif (isinstance(error.get("context"), dict)
                          and type(error["context"].get("job_id_admission")) is str):
                        # Controller/PPU clock disagreement: nothing ran (PERF-04-03).
                        results[run.run_id] = _StepFailure("PPU_JOB_ID_ADMISSION_WINDOW", outcome="BLOCKED")
                    elif error.get("error_code") == ErrorCode.PPU_BUSY.value:
                        # Never enqueued: this IC was not touched, so no FAIL (#1918).
                        stalled = (isinstance(error.get("context"), dict)
                                   and error["context"].get("receipt_storage_timeout") is True)
                        results[run.run_id] = _StepFailure(
                            "PPU_STORAGE_NOT_ANSWERING" if stalled else "PPU_BUSY_NOT_STARTED",
                            outcome="BLOCKED")
                    else:
                        results[run.run_id] = _StepFailure("JOB_SUBMISSION_REJECTED_BY_PPU")
                else:
                    results[run.run_id] = _OutcomeUnknown("JOB_REJECTION_UNTRUSTED_DO_NOT_RESUBMIT")
                continue
            job = row.get("job")
            if (row.get("not_enqueued") is not None or row.get("error") is not None
                    or not isinstance(job, dict)
                    or job.get("job_id") != payload["job_id"]
                    or type(job.get("site_id")) is not int or job["site_id"] != run.site
                    or job.get("state") not in {state.value for state in JobState}):
                results[run.run_id] = _OutcomeUnknown("JOB_ID_UNKNOWN_DO_NOT_RESUBMIT")
                continue
            job_id = payload["job_id"]
            _m0_timing("manager_submit_ack", run_id=run.run_id,
                       plan_id=plan.plan_id, job_id=job_id,
                       ppu_alias=run.alias, site_id=run.site)
            acknowledged.append((run, plan, job_id, job["state"]))
            results[run.run_id] = job_id
        if acknowledged:
            with self._lock:
                for run, plan, job_id, state in acknowledged:
                    run.state = "running"
                    run.job = {"job_id": job_id, "state": state}
                    run.steps.append({"step": f"{plan.operation.upper()}_SUBMIT",
                                      "result": "ACCEPTED", "at": _now(),
                                      "job_id": job_id})
                    run.updated_at = _now()
                self._emit_locked([self._run_event(
                    run, "RUN.SUBMITTED", f"JOB {job_id} {state}", fields=("state", "job"),
                    severity="INFO") for run, _, job_id, state in acknowledged])
        return results

    def _record_unanswered(self, run: _Run, plan: _Plan, lost: _SubmissionUnanswered) -> None:
        """Keep the lost answer on the Run, whatever its result will be."""
        with self._lock:
            run.steps.append({"step": f"{plan.operation.upper()}_SUBMIT",
                              "result": "UNANSWERED", "at": _now(),
                              "job_id": run.job["job_id"], "error": lost.cause,
                              "elapsed_ms": lost.elapsed_ms})
            run.updated_at = _now()
            self._emit_locked([self._run_event(
                run, "RUN.SUBMIT_UNANSWERED",
                f"JOB {run.job['job_id']} {lost.cause} after {lost.elapsed_ms} ms; "
                f"looking up the same Job", fields=("steps",), severity="WARN")])

    def _record_found(self, run: _Run, job: Mapping[str, Any]) -> None:
        """The PPU holds the Job whose POST got no answer."""
        with self._lock:
            run.state = "running"
            run.job = {"job_id": job["job_id"], "state": job.get("state")}
            run.steps.append({"step": f"{run.plan['operation'].upper()}_SUBMIT",
                              "result": "FOUND", "at": _now(), "job_id": job["job_id"]})
            run.updated_at = _now()
            self._emit_locked([self._run_event(
                run, "RUN.SUBMITTED", f"JOB {job['job_id']} {job.get('state')} found by Job ID",
                fields=("state", "job", "steps"), severity="INFO")])

    def _poll_job(self, run: _Run, client: Any, job_id: str,
                  unanswered: _SubmissionUnanswered | None = None) -> dict[str, Any]:
        """Observe one submitted Job, read-only, until it is terminal.

        ``unanswered``: its POST got no answer. Until the PPU shows the Job,
        a missing or unreadable Job proves neither that it runs nor that it
        does not, so the lookup goes on up to the same Job deadline.
        """
        limit = (run.plan["job_timeout_s"] + JOB_RESULT_MARGIN_S
                 if self.job_deadline_s is None else self.job_deadline_s)
        deadline = (self.monotonic() if unanswered is None else unanswered.started) + limit
        admitted_at = time.monotonic()
        endpoint = getattr(client, "endpoint", None)
        observer = self.status_observer if isinstance(endpoint, str) else None
        version = 0

        def pause() -> None:
            # The interval is unchanged; a newer shared observation ends it early.
            if observer is None:
                self.sleep(self.job_poll_interval_s)
            else:
                observer.wait_status(endpoint, version, self.job_poll_interval_s)

        def observed(status: Mapping[str, Any], terminal: Any) -> Any:
            """This Job in one observation, else its exact persisted Receipt."""
            if not isinstance(terminal, list):
                raise ValueError("terminal evidence is missing")
            matched = [item for item in terminal if isinstance(item, dict)
                       and item.get("job_id") == job_id]
            if len(matched) > 1:
                raise ValueError("duplicate terminal evidence")
            if matched:
                return matched[0]
            sites = status.get("sites")
            rows = ([item for item in sites if isinstance(item, dict)
                     and item.get("site_id") == run.site]
                    if isinstance(sites, list) else [])
            if len(rows) != 1:
                raise ValueError("Site observation is missing")
            latest = rows[0].get("latest_job")
            if (isinstance(latest, dict) and latest.get("job_id") == job_id
                    and latest.get("state") in ("queued", "running")):
                return latest
            run.exact_receipt = self._gateway_get(
                client, "/api/jobs/" + quote(job_id, safe="") + "/receipt").get("job")
            return run.exact_receipt

        while True:
            try:
                # FleetPoller owns periodic HTTP production; Job lanes consume
                # its shared observation, even when their wakeups are staggered.
                if observer is None:
                    status = self._gateway_get(client, "/api/status")
                else:
                    version, status = observer.latest_status(endpoint, after=admitted_at)
                if status is None:
                    if self.monotonic() >= deadline:
                        raise _OutcomeUnknown("JOB_RESULT_UNKNOWN_DO_NOT_RESUBMIT")
                    pause()
                    continue
                if status.get("node_role") != "ppu":
                    job = observed(status, status.get("terminal_evidence"))
                else:
                    try:  # /api/node: Site rows, no terminal evidence
                        job = observed(status, [])
                    except Exception:
                        if unanswered is not None:
                            raise  # not found yet: no full Status per lookup
                        # A Job ends in Runtime memory before its Receipt is
                        # durable, so an unreadable Receipt proves nothing:
                        # the full Status holds that terminal evidence.
                        try:
                            status = self._gateway_get(client, "/api/status")
                        except Exception:
                            # As one failed Fleet read: the observation age
                            # and the Job deadline still end it as UNKNOWN.
                            if self.monotonic() >= deadline:
                                raise
                            pause()
                            continue
                        job = observed(status, status.get("terminal_evidence"))
            except Exception as exc:
                if unanswered is not None and isinstance(
                        exc, (_StepFailure, _OutcomeUnknown, PPUHTTPError)):
                    if self.monotonic() >= deadline:
                        raise unanswered from exc
                    self.sleep(self.job_poll_interval_s)
                    continue
                raise _OutcomeUnknown("JOB_STATUS_UNKNOWN_DO_NOT_RESUBMIT") from exc
            if not isinstance(job, dict) or job.get("job_id") != job_id:
                raise _OutcomeUnknown("JOB_STATUS_IDENTITY_UNKNOWN")
            if unanswered is not None:
                self._record_found(run, job)
                unanswered = None
            progress = {k: job.get(k) for k in JOB_PROGRESS}
            # Progress and stage are volatile. Preserve the accepted Job ID in
            # the journal; terminal evidence still crosses the durable barrier.
            with self._lock:
                terminal = job.get("state") in JOB_TERMINAL
                run.job = progress
                run.updated_at = _now()
            if terminal:
                return job
            if job.get("state") not in ("queued", "running") or self.monotonic() >= deadline:
                raise _OutcomeUnknown("JOB_RESULT_UNKNOWN_DO_NOT_RESUBMIT")
            pause()

    # --------------------------------------------------------------- read output
    def _read_output_path(self, run_id: str) -> Path | None:
        if self.journal_path is None:
            return None
        return self.journal_path.with_name("programming-read-outputs") / f"{run_id}.bin"

    def _store_read_output(self, run: _Run, data: bytes) -> None:
        self._read_outputs[run.run_id] = data
        while len(self._read_outputs) > MAX_READ_OUTPUTS_RETAINED:
            del self._read_outputs[next(iter(self._read_outputs))]
        path = self._read_output_path(run.run_id)
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(name, 0o600)
            os.replace(name, path)
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise
        kept = sorted(path.parent.glob("*.bin"), key=lambda item: item.stat().st_mtime)
        for stale in kept[:-MAX_READ_OUTPUTS_RETAINED]:
            stale.unlink(missing_ok=True)

    def _fetch_read_output(self, client: Any, job: Mapping[str, Any], *, length: int,
                           sha256: object) -> tuple[bytes | None, str | None]:
        """Fetch the Job's one output file through the PPU Gateway and prove it.

        Reading the file is repeatable and changes nothing on the PPU; any
        doubt about its bytes is a FAIL of the read, never a guess.
        """
        result = job.get("result") if isinstance(job.get("result"), dict) else {}
        files = result.get("output_files")
        if not (isinstance(files, list) and len(files) == 1 and type(files[0]) is str):
            return None, "READ_OUTPUT_MISSING"
        name = files[0].rsplit("/", 1)[-1]
        try:
            status, _headers, body = client.relay(
                "GET", f"/api/jobs/{quote(str(job.get('job_id')), safe='')}/files/"
                       f"{quote(name, safe='')}",
                headers={"Accept": "application/octet-stream"}, body=None,
                timeout_s=self.request_timeout_s, max_response_bytes=READ_OUTPUT_MAX_BYTES)
        except Exception:  # noqa: BLE001 - a read-only fetch; the Job itself is over
            return None, "READ_OUTPUT_FETCH_FAILED"
        if status != 200:
            return None, f"READ_OUTPUT_HTTP_{status}"
        if len(body) != length or bundle_v3.sha256_hex(body) != sha256:
            return None, "READ_OUTPUT_INTEGRITY_MISMATCH"
        return bytes(body), None

    def read_output(self, alias: str, run_id: str) -> tuple[bytes, dict[str, Any]]:
        """The verified bytes of a PASS read run, re-hashed before every download."""
        with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.alias != alias:
                raise ProgrammingError(404, "programming_run_not_found",
                                       "programming run was not found")
            receipt = run.receipt if isinstance(run.receipt, dict) else {}
            output = receipt.get("read_output")
            if run.outcome != "PASS" or not isinstance(output, dict):
                raise ProgrammingError(409, "read_output_unavailable",
                                       "only a PASS Read Memory run has a downloadable output")
            data = self._read_outputs.get(run_id)
        if data is None:
            path = self._read_output_path(run_id)
            try:
                data = path.read_bytes() if path is not None else None
            except OSError:
                data = None
        if (data is None or len(data) != output.get("bytes")
                or bundle_v3.sha256_hex(data) != output.get("sha256")):
            raise ProgrammingError(410, "read_output_unavailable",
                                   "the Read Memory output is no longer retained; read again")
        return data, dict(output)

    def _verify(self, run: _Run, plan: _Plan, job: dict[str, Any], client: Any = None) -> None:
        result = job.get("result") if isinstance(job.get("result"), dict) else {}
        details = result.get("details") if isinstance(result.get("details"), dict) else {}
        # The Job kind's own evidence block: programming / read.
        evidence = details.get(plan.operation) if isinstance(details.get(plan.operation), dict) else {}
        # A definite Site Worker FAIL carries no details block; its SAFE_OFF
        # observation travels in the PPU Job error instead.
        failure = {} if evidence else _site_worker_failure(run, plan, job, result)
        safe_off = failure.get("safe_off") if failure else evidence.get("safe_off")
        # A definite FAIL after every listed step (a failed finalization) keeps
        # its Flash evidence in the Site Worker result.
        source = evidence or failure
        steps = source.get("steps") if isinstance(source.get("steps"), dict) else {}
        echo = job.get("job_binding") if isinstance(job.get("job_binding"), dict) else {}
        binding = plan.binding
        job_range = binding["range"]
        binding_confirmed = (
            echo.get("job_binding_sha256") == plan.binding_sha256
            and echo.get("resource_set_sha256") == plan.resource_set_sha256
            and echo.get("image_asset_sha256") == binding["image_asset_sha256"]
            and echo.get("operation") == plan.operation
            and echo.get("operations") == plan.operations
            and echo.get("range") == job_range
            and echo.get("site_id") == run.site
            and echo.get("ppu_id") == binding["ppu_id"])
        # Programming Profile v2 identity: the Plan the PPU admitted must be the
        # one this Manager rebuilds from its own frozen inputs and the Job ID.
        planned = plan.payload.get("execution") or {}
        requested = planned.get("target_finalization")
        expected_plan_sha = None
        if plan.resource is not None and plan.capabilities is not None \
                and type(job.get("job_id")) is str:
            try:
                expected_plan_sha = profile_v2.managed_execution_identity(
                    plan.resource, plan.capabilities, job_id=job["job_id"],
                    job_binding=binding,
                    asset_set_sha256=plan.payload["active_asset_set"]["asset_set_sha256"],
                    target_finalization=requested)["execution_plan_sha256"]
            except profile_v2.ProfileV2Error:
                expected_plan_sha = None
        execution_identity = {
            "expected_profile_snapshot_sha256": planned.get("profile_snapshot_sha256"),
            "observed_profile_snapshot_sha256": echo.get("profile_snapshot_sha256"),
            "expected_provider_capabilities_sha256": planned.get("provider_capabilities_sha256"),
            "observed_provider_capabilities_sha256": echo.get("provider_capabilities_sha256"),
            "expected_execution_plan_sha256": expected_plan_sha,
            "observed_execution_plan_sha256": echo.get("execution_plan_sha256"),
            "observed_target_finalization": echo.get("target_finalization"),
        }
        plan_confirmed = (
            expected_plan_sha is not None
            and echo.get("execution_plan_sha256") == expected_plan_sha
            and echo.get("profile_snapshot_sha256") == planned.get("profile_snapshot_sha256")
            and echo.get("provider_capabilities_sha256")
            == planned.get("provider_capabilities_sha256")
            and echo.get("target_finalization") == requested)
        # Requested vs executed vs observed Completion Policy. Only what the
        # Provider reported counts; the Manager judges ``verified`` itself.
        reported = source.get("finalization") if isinstance(source.get("finalization"), dict) else {}
        executed = (reported.get("execution")
                    if reported.get("execution") in profile_v2.FINALIZATION_EXECUTIONS
                    else "UNKNOWN")
        observed_state = (reported.get("observed_target_state")
                          if reported.get("observed_target_state") in profile_v2.OBSERVED_STATES
                          else "UNKNOWN")
        finalization = {
            "requested": requested, "reported_requested": reported.get("requested"),
            "execution": executed, "observed_target_state": observed_state,
            "verified": (requested in profile_v2.FINALIZATIONS and profile_v2.finalization_record(
                requested, observed_state)["verified"]),
        }
        finalization_ok = (reported.get("requested") == requested and executed == (
            "NOT_REQUESTED" if requested == profile_v2.DEFAULT_FINALIZATION else "SUCCEEDED"))
        # A refused run carries no details and no Worker result: its
        # structured safety statement is the only evidence (never the code).
        safety = (None if evidence or failure
                  else _job_site_safety(run, plan, job, result, binding_confirmed))
        if safety == FAILED_SAFE_OFF_VERIFIED:
            safe_off = True
        expected_sha = None if plan.image is None else bundle_v3.sha256_hex(plan.image)
        expected_size = None if plan.image is None else len(plan.image)
        # The Job Binding range is the write window; flash_base is only the
        # bank start. The PPU reports the range it actually executed.
        address, length = job_range["address"], job_range["length"]
        operations = plan.operations
        erase_length = None
        if operations is not None and "erase" in operations and plan.route.flash_profile is not None:
            unit = plan.route.flash_profile["erase_granularity"]
            erase_length = -(-length // unit) * unit
        expected_range: dict[str, Any] | None = None
        observed_range: dict[str, Any] | None = None

        def step(name: str) -> dict[str, Any]:
            return steps.get(name) if isinstance(steps.get(name), dict) else {}

        # Expected (Manager plan) / Observed (PPU) per listed step.
        expected_steps: dict[str, Any] | None = None
        observed_steps: dict[str, Any] | None = None
        if operations is not None:
            expected_steps, observed_steps = {}, {}
            if "erase" in operations:
                expected_steps["erase"] = {"erase_address": address, "erase_length": erase_length}
                if operations == ["erase"]:
                    expected_steps["erase"].update(blank_verified=True, bytes_verified=length)
                observed_steps["erase"] = {k: step("erase").get(k) for k in expected_steps["erase"]}
            if "program" in operations:
                expected_steps["program"] = {"write_address": address, "bytes_written": length,
                                             "image_sha256": expected_sha}
                observed_steps["program"] = {k: step("program").get(k)
                                             for k in expected_steps["program"]}
            if "verify" in operations:
                expected_steps["verify"] = {"verify_address": address, "bytes_verified": length,
                                            "readback_sha256": expected_sha}
                observed_steps["verify"] = {k: step("verify").get(k)
                                            for k in expected_steps["verify"]}
        # Intel HEX: only the Programmer decodes the file, so the expected ranges
        # come from its plan, judged against this Job's own frozen facts.
        denial = result["error"]["context"]["site_worker_safety"] if safety else {}
        hexed = (plan.payload.get("image_asset") or {}).get("format") == "intel_hex"
        image_plan = plan_sha = None
        if hexed:
            try:
                image_plan = source.get("image_plan") or (
                    denial.get("image_plan") if denial.get("code") == TRUNCATION_REQUIRED else None)
                plan_sha = bundle_v3.check_image_plan(
                    image_plan, image_sha256=expected_sha, icpn=plan.route.icpn,
                    resource_set_sha256=plan.resource_set_sha256, window=(address, length),
                    erase_unit=plan.route.flash_profile["erase_granularity"])
            except bundle_v3.BundleBuildError:
                image_plan = None
            expected_steps = ({name: None for name in operations} if image_plan is None
                              else bundle_v3.image_plan_steps(image_plan, operations))
            observed_steps = {name: step(name) for name in operations}
        approval = binding.get("truncation_approval")
        dropped = image_plan["dropped"] if image_plan else []
        read_output: dict[str, Any] | None = None
        read_error: str | None = None
        read_bytes: bytes | None = None
        read_range_ok = True
        if plan.operation == "read":
            read_range_ok = (evidence.get("read_address") == address
                             and evidence.get("read_length") == length
                             and evidence.get("bytes_read") == length
                             and type(evidence.get("sha256")) is str)
            if (read_range_ok and evidence.get("safe_off") is True
                    and evidence.get("result") == "PASS" and job.get("state") == "success"):
                read_bytes, read_error = self._fetch_read_output(
                    client, job, length=length, sha256=evidence.get("sha256"))
            else:
                read_error = "READ_OUTPUT_NOT_FETCHED"
            read_output = {"address": address, "bytes": length,
                           "sha256": evidence.get("sha256"),
                           "filename": f"read-{plan.route.icpn}-0x{address:08x}-{length}.bin",
                           "available": read_bytes is not None}
        if operations is not None and "verify" in operations:
            readback_sha = step("verify").get("readback_sha256")
            bytes_verified = step("verify").get("bytes_verified")
        else:
            readback_sha = bytes_verified = None
        receipt = {
            "schema": RECEIPT_SCHEMA,
            "job_id": job.get("job_id"), "job_state": job.get("state"),
            "site_id": job.get("site_id"), "operation": job.get("operation"),
            "operations": operations,
            "observed_operations": (evidence.get("operations") if operations is not None
                                    else None),
            "target": plan.route.icpn, "ppu_id": binding["ppu_id"],
            "expected_image_sha256": expected_sha, "expected_image_size": expected_size,
            "observed_image_sha256": result.get("image_sha256"),
            "observed_image_size": result.get("image_size"),
            "readback_sha256": readback_sha,
            "bytes_verified": bytes_verified,
            "expected_flash_range": expected_range, "observed_flash_range": observed_range,
            "expected_steps": expected_steps, "observed_steps": observed_steps,
            "range": dict(job_range), "read_output": read_output,
            "expected_resource_set_sha256": plan.resource_set_sha256,
            "observed_resource_set_sha256": echo.get("resource_set_sha256"),
            "expected_job_binding_sha256": plan.binding_sha256,
            "observed_job_binding_sha256": echo.get("job_binding_sha256"),
            "expected_image_asset_sha256": binding["image_asset_sha256"],
            "observed_image_asset_sha256": echo.get("image_asset_sha256"),
            **execution_identity,
            "finalization": finalization,
            # Traceability (Programming Profile v2 Phase 3): the Batch-frozen
            # Profile revision, the Provider settings the planned Execution
            # Plan carries and what the Provider reported it applied.
            "programming_profile": plan.payload.get("profile"),
            "provider_settings": {
                "planned": planned.get("provider_settings"),
                "reported": (source.get("provider_settings")
                             if isinstance(source.get("provider_settings"), dict) else None),
                "adapter_khz": source.get("adapter_khz"),
                # What the program itself reported about its Flash work (#2052).
                **({"effective": effective} if (effective := {
                    key: value for part in ("flash_write", "flash_waits")
                    if isinstance(source.get(part), dict)
                    for key, value in source[part].items()}) else {}),
            },
            "active_asset_set_sha256": echo.get("asset_set_sha256"),
            "active_generation": echo.get("generation"),
            "resource_reuse": True,
            "safe_off": safe_off,
            "safe_off_source": ("site_worker_failure" if failure
                                else "job_details" if evidence
                                else "site_worker_safety" if safety else None),
            # The Site's end state, separate from the programming result:
            # NOT_TOUCHED only for a trusted refusal before any hardware access.
            "safe_off_state": (SAFE_OFF_VERIFIED if safe_off is True
                               else SAFE_OFF_NOT_TOUCHED if safety == PRE_HARDWARE_DENIED
                               else SAFE_OFF_NOT_VERIFIED),
            "site_safety": ({"class": safety, "code": result["error"]["context"]
                             ["site_worker_safety"]["code"]} if safety else None),
            "flash_result": failure.get("result") if failure else evidence.get("result"),
            # Flash evidence on its own, apart from the Completion Policy: every
            # planned step observed exactly as expected (null: a read Job).
            "flash_steps_verified": (None if operations is None else all(
                observed_steps[name] == expected_steps[name] for name in operations)),
            "attempts": result.get("attempts"), "error": result.get("error"),
            "elapsed_ms": result.get("elapsed_ms"),
        }
        if hexed:
            # The file's SHA256 above, the decoded content here: never one value.
            receipt.update(image_plan=image_plan, image_plan_sha256=plan_sha,
                           truncated=bool(dropped), truncation_approval=approval)
        if operations is not None and plan.image is not None:
            # Verify is the user's choice; without it nothing was read back.
            # null: it was asked for and the PPU showed no evidence of it.
            receipt["verification"] = ("NOT_PERFORMED" if "verify" not in operations
                                       else "PERFORMED" if step("verify") else None)
        # An erase-only / read Job carries no Image: the PPU reports none.
        image_ok = (result.get("image_sha256") == expected_sha
                    and (result.get("image_size") == expected_size
                         if plan.image is not None else not result.get("image_size")))
        # SAFE_OFF first so an unsafe end state is always the reported reason.
        checks = [
            (safe_off is True or safety == PRE_HARDWARE_DENIED, "SAFE_OFF_NOT_VERIFIED"),
            # A requested finalization that failed after the Flash steps is its
            # own reason: never a PASS and never a blind retry (Batch).
            (executed != "FAILED", "FINALIZATION_FAILED"),
            (plan.operation in RECEIPT_OPERATIONS, "OPERATION_RECEIPT_UNSUPPORTED"),
            (job.get("state") == "success" and result.get("state") == "success", "JOB_NOT_SUCCESS"),
            (job.get("site_id") == run.site and job.get("operation") == plan.operation,
             "JOB_IDENTITY_MISMATCH"),
            (binding_confirmed, "JOB_BINDING_NOT_CONFIRMED"),
            (plan_confirmed, "EXECUTION_PLAN_NOT_CONFIRMED"),
            (finalization_ok, "FINALIZATION_NOT_CONFIRMED"),
            (image_ok, "IMAGE_IDENTITY_MISMATCH"),
            (result.get("attempts") == 1, "JOB_ATTEMPTS_NOT_ONE"),
        ]
        if operations is not None:
            checks += [
                (evidence.get("result") == "PASS", "PROGRAMMING_NOT_PASS"),
                # Exactly the planned list ran: nothing skipped, nothing added.
                (evidence.get("operations") == operations and set(steps) == set(operations),
                 "OPERATIONS_MISMATCH"),
                ("erase" not in operations or erase_length is not None, "ERASE_RANGE_UNSUPPORTED"),
                (not hexed or (image_plan is not None
                               and approval == (plan_sha if dropped else None)),
                 "IMAGE_PLAN_NOT_CONFIRMED"),
                *[(observed_steps[name] == expected_steps[name],
                   f"{name.upper()}_EVIDENCE_MISMATCH") for name in operations],
            ]
        else:
            checks += [
                (evidence.get("result") == "PASS", "READ_NOT_PASS"),
                (read_range_ok, "READ_RANGE_MISMATCH"),
                (read_error is None, read_error or "READ_OUTPUT_MISSING"),
            ]
        failed = [reason for ok, reason in checks if not ok]
        outcome = "PASS" if not failed else "FAIL"
        if safety == PRE_HARDWARE_DENIED and job.get("state") in ("failed", "error"):
            # Nothing was executed on the Site: not a programming FAIL and no
            # Cycle result. The Batch pauses it for the operator (no resend).
            refusal = str(denial.get("code")).partition(":")[0]
            refused = hexed and refusal in IMAGE_REFUSALS and (
                refusal != TRUNCATION_REQUIRED or bool(dropped))
            outcome = "BLOCKED"
            failed = [refusal if refused else SITE_DENIED_BEFORE_HARDWARE]
        if outcome == "PASS":
            # What a plain PASS would hide; every display shows it as it is.
            note = ", ".join(text for text, applies in (
                ("TRUNCATED", dropped),
                ("VERIFY NOT_PERFORMED", receipt.get("verification") == "NOT_PERFORMED"),
            ) if applies)
            if note:
                receipt["result_note"] = note
        if outcome == "PASS" and read_bytes is not None:
            try:
                self._store_read_output(run, read_bytes)
            except OSError:
                outcome, failed = "FAIL", ["READ_OUTPUT_STORE_FAILED"]
                receipt["read_output"]["available"] = False
        elif read_output is not None:
            read_output["available"] = False
        if plan.operation == "read":
            self._step(run, "FETCH_READ_OUTPUT",
                       "PASS" if read_output and read_output["available"] else "FAIL",
                       persist=False, bytes=length, sha256=evidence.get("sha256"))
        self._step(run, "VERIFY_RECEIPT", outcome, persist=False, failed_checks=failed)
        # Custody only (#1987): the ACK hands the evidence of a trusted Job over.
        # Whether SAFE_OFF was proven is stated in it, never required by it.
        receipt["evidence_ack_pending"] = bool(
            binding_confirmed and plan_confirmed
            and job.get("site_id") == run.site
            and job.get("operation") == plan.operation
            and job.get("state") in JOB_TERMINAL
            and result.get("state") == job.get("state"))
        # B2a+B2b: the PPU's exact evidence joins the RESULT in one durable
        # group, so a torn tail never holds a result without its evidence.
        evidence = (self._evidence_event(run, client, receipt, outcome)
                    if receipt["evidence_ack_pending"] else None)
        # Logged with the result when no evidence line holds it.
        run.exact_receipt = (run.exact_receipt or job) if evidence is None else None
        with self._lock:
            # Claimed in the same step that makes the intent durable, so a
            # concurrent admission never counts this first ACK as backlog.
            claimed = run.run_id not in self._ack_inflight
            self._ack_inflight.add(run.run_id)
            try:
                self._update(run, state="finished", outcome=outcome,
                             reason=None if not failed else failed[0], receipt=receipt,
                             evidence=evidence)
            except BaseException:
                if claimed:
                    self._ack_inflight.discard(run.run_id)
                raise
        if claimed:
            self._ack_terminal_evidence(run, client, claimed=True)

    def open_items(self, alias: str) -> dict[str, int]:
        """What removing this PPU leaves open (#1871)."""
        with self._lock:
            runs = [run for run in self._runs.values() if run.alias == alias]
            return {"pending_acks": sum(map(self._ack_pending, runs)),
                    "unknown_runs": sum(run.outcome == "OUTCOME_UNKNOWN" and not run.acknowledged
                                        for run in runs)}

    @staticmethod
    def _ack_pending(run: _Run) -> bool:
        return (isinstance(run.receipt, dict)
                and run.receipt.get("evidence_ack_pending") is True)

    def removed_ppu_acks(self) -> dict[str, Any]:
        """The pending evidence ACKs of PPUs that are no longer registered. Read-only."""
        with self._lock:
            aliases = sorted({run.alias for run in self._runs.values() if self._ack_pending(run)})
        return {"ok": True, "removed_ppus": [
            {"ppu_alias": alias, **self.open_items(alias)} for alias in aliases
            if self.registry.record_by_alias(alias) is None]}

    def close_without_ack(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """A person ends the pending ACKs of a PPU that was removed for good.

        ``CLOSED_WITHOUT_ACK`` is never an ACK: nothing is sent to a PPU, whose
        Receipts stay open should it return. Result and evidence stay as they
        are, and an UNKNOWN keeps needing its own acknowledgement.
        """
        fields = {"ppu_alias", "reason", "close"}
        if (not isinstance(body, Mapping) or not fields <= set(body)
                or set(body) - fields - {"actor"} or body["close"] != CLOSE_TOKEN):
            raise ProgrammingError(400, "invalid_request",
                                   f"this requires ppu_alias, reason and close={CLOSE_TOKEN}")
        alias, reason, actor = body["ppu_alias"], body["reason"], body.get("actor", "manager-api")
        if (type(alias) is not str or any(
                type(text) is not str or not text.strip() or len(text) > limit
                or not text.isprintable() for text, limit in ((reason, 200), (actor, 128)))
                or actor.startswith(ACTOR_PREFIX)):
            raise ProgrammingError(400, "invalid_request", "a readable reason is required")
        with self._lock:
            runs = [run for run in self._runs.values()
                    if run.alias == alias and self._ack_pending(run)]
            if not runs:
                raise ProgrammingError(404, "pending_ack_not_found",
                                       "no pending evidence ACK of this PPU was found")
            if self.registry.record_by_alias(alias) is not None:
                raise ProgrammingError(409, "ppu_still_registered",
                                       "this PPU is registered; its evidence ACKs are still delivered")
            if any(run.run_id in self._ack_inflight for run in runs):
                raise ProgrammingError(409, "evidence_ack_in_flight",
                                       "an evidence ACK of this PPU is being sent; try again")
            events = []
            for run in runs:
                run.receipt.update(evidence_ack_pending=False, evidence_ack=CLOSED_WITHOUT_ACK)
                run.updated_at = _now()
                event = self._run_event(
                    run, "RUN.CLOSED_WITHOUT_ACK", "PPU removed; evidence ACK never confirmed",
                    severity="WARN", actor=actor, reason=reason.strip(),
                    full_receipt_kept=run.evidence_ref is not None)
                if "set" in event["data"]:
                    event["data"]["set"] = {"evidence_ack": CLOSED_WITHOUT_ACK}
                events.append(event)
            self._emit_locked(events, barrier=True)
            self._emit_locked(self._retain_locked())
        return {"ok": True, "ppu_alias": alias, "closed": [run.run_id for run in runs]}

    def has_open_work(self, endpoint: str) -> bool:
        """Whether a Run of this PPU is unsettled, UNKNOWN or not yet ACKed.

        A PPU Receipt without a Run here is not this Manager's work: it can
        never ACK it, and the PPU keeps it.
        """
        with self._lock:
            aliases = {run.alias for run in self._runs.values()
                       if run.outcome is None
                       or (run.outcome == "OUTCOME_UNKNOWN" and not run.acknowledged)
                       or (isinstance(run.receipt, dict)
                           and run.receipt.get("evidence_ack_pending") is True)}
        return any(self._observed_at(alias, endpoint) for alias in aliases)

    def retry_terminal_evidence_acks(self, endpoint: str) -> None:
        """Replay durable confirmation intents from the periodic observer.

        Every PPU's observation waits for this call, so no attempt starts once
        one ``request_timeout_s`` is spent. What is left stays pending for the
        next round, least recently tried first: one Receipt that keeps timing
        out never starves the others.
        """
        with self._lock:
            pending = [r for r in self._runs.values() if isinstance(r.receipt, dict)
                       and r.receipt.get("evidence_ack_pending") is True]
        started = time.monotonic()
        for run in sorted(pending, key=lambda r: r.ack_tried_at):
            if not self._observed_at(run.alias, endpoint):
                continue
            if time.monotonic() - started >= self.request_timeout_s:
                return
            client = self.gateway_client_factory(endpoint, self.request_timeout_s)
            signer = getattr(self.coordinator, "gateway_signer", None)
            if signer is not None and hasattr(client, "write_signer"):
                client.write_signer = signer(run.alias)
            self._ack_terminal_evidence(run, client)
            run.ack_tried_at = time.monotonic()

    def _ack_terminal_evidence(self, run: _Run, client: Any, *, claimed: bool = False) -> None:
        if not claimed:
            with self._lock:
                if run.run_id in self._ack_inflight:
                    return  # the concurrent sender owns this attempt
                self._ack_inflight.add(run.run_id)
        try:
            self._ack_terminal_evidence_once(run, client)
        finally:
            with self._lock:
                self._ack_inflight.discard(run.run_id)

    def _evidence_event(self, run: _Run, client: Any, receipt: Mapping[str, Any],
                        outcome: str | None) -> dict[str, Any] | None:
        """``RUN.EVIDENCE``: the PPU's exact Job plus identity (D5), or None
        when the PPU's record does not match the receipt (never ACKed)."""
        if self.journal_path is None or self.production_log is None:
            return None  # volatile Manager storage cannot authorize PPU cleanup
        exact = run.exact_receipt
        if exact is None:
            try:
                exact = self._gateway_get_direct(client, "/api/jobs/" +
                    quote(receipt["job_id"], safe="") + "/receipt").get("job")
            except Exception:  # noqa: BLE001 - retried by the ACK path
                return None
        if (not isinstance(exact, dict) or exact.get("job_id") != receipt["job_id"]
                or exact.get("site_id") != run.site
                or exact.get("state") != receipt["job_state"]
                or (exact.get("job_binding") or {}).get("job_binding_sha256")
                != receipt["observed_job_binding_sha256"]
                or not isinstance(exact.get("original_job_binding"), dict)
                or bundle_v3.sha256_hex(bundle_v3.canonical_json(exact["original_job_binding"]))
                != receipt["observed_job_binding_sha256"]
                or not isinstance(exact.get("stage_events"), list)
                or not isinstance(exact.get("attempt_history"), list)
                or not isinstance(exact.get("result"), dict)):
            return None
        evidence = {"ppu_alias": run.alias, "ppu_id": receipt["ppu_id"],
                    "site_id": run.site, "job_id": receipt["job_id"],
                    "run_id": run.run_id, "outcome": outcome, "job": exact}
        digest = production_log.record_digest(evidence)
        return production_log.event(
            "RUN.EVIDENCE", f"RUN {run.run_id} PPU {run.alias} SITE {run.site} JOB "
            f"{receipt['job_id']} {outcome} sha256 {digest}",
            category="DAT", severity=_severity(outcome), entity="run", key=run.run_id,
            ref="evidence_ref", evidence=evidence, evidence_sha256=digest)

    @staticmethod
    def _bind_evidence(run: _Run, line: Mapping[str, Any]) -> None:
        """The Run's reference to its durable evidence line (R-EV1)."""
        digest = line["data"]["evidence_sha256"]
        run.evidence_ref = {"file": line["file"], "offset": line["offset"],
                            "length": line["length"], "seq": line["seq"], "sha256": digest}
        run.receipt["controller_debug_sha256"] = digest

    def _ack_terminal_evidence_once(self, run: _Run, client: Any) -> None:
        receipt = run.receipt
        if self._journal_failure is not None:
            return
        if (run.outcome not in {"PASS", "FAIL", "BLOCKED"} or not isinstance(receipt, dict)
                or receipt.get("evidence_ack_pending") is not True):
            return
        try:
            if run.evidence_ref is None:
                # The evidence could not join the RESULT group (B2b): fetch it now.
                evidence = self._evidence_event(run, client, receipt, run.outcome)
                if evidence is None:
                    return
                with self._lock:
                    # B2: evidence and its digest in one durable line before
                    # any ACK; it is written once and never re-serialized.
                    self._bind_evidence(run, self._emit_locked([evidence], barrier=True)[0])
            elif run.run_id in self._fresh_evidence:
                # R-EV2: the first ACK right after the RESULT+EVIDENCE group
                # commit sends the evidence it just wrote; it is not re-read.
                self._fresh_evidence.discard(run.run_id)
            else:
                # CR08: any other ACK (retry, restart, across rotation) reads
                # and verifies that one evidence line first, every time.
                self._verify_evidence(run)
            if self.production_log is None:
                return
            self.production_log.verify_durable()
            body = {"ppu_id": receipt["ppu_id"], "site_id": run.site,
                    "job_id": receipt["job_id"], "verified_outcome": run.outcome,
                    "safe_off_verified": receipt["safe_off"] is True,
                    "debug_evidence_sha256": run.evidence_ref["sha256"]}
            status, _, raw = client.relay(
                "POST", "/api/jobs/" + quote(body["job_id"], safe="") + "/evidence-ack",
                headers={"Content-Type": "application/json"}, body=json.dumps(body).encode(),
                timeout_s=self.request_timeout_s, max_response_bytes=65536)
            reply = json.loads(raw)
            if status != 200 or reply.get("ok") is not True:
                return
        except Exception:
            # Evidence that does not verify was logged (RUN.EVIDENCE_INVALID);
            # otherwise the durable result remains and a lost ACK is safely
            # repeatable. Either way the PPU keeps its Receipt.
            return
        with self._lock:
            receipt["evidence_ack_pending"] = False
            # EXPIRED: the PPU holds no record for this Job. Nothing is
            # left to release there, but that is not a PPU-verified ACK.
            receipt["evidence_ack"] = ("EXPIRED" if reply.get("evidence_ack") == "EXPIRED"
                                       else "ACKNOWLEDGED")
            event = self._run_event(run, "RUN.ACKED", f"EVIDENCE ACK {receipt['evidence_ack']}",
                                    severity="INFO")
            if "set" in event["data"]:
                event["data"]["set"] = {"evidence_ack": receipt["evidence_ack"]}
            self._emit_locked([event])
            self._emit_locked(self._retain_locked())

    def _verify_evidence(self, run: _Run) -> None:
        """Read the Run's evidence line and check its identity and digest
        (R-EV3). No result is cached: a changed file is seen at once. On any
        mismatch no ACK is sent and RUN.EVIDENCE_INVALID is logged, once for
        the same failure (R-EV4)."""
        ref = run.evidence_ref or {}
        receipt = run.receipt or {}
        try:
            record = self.production_log.read_record(ref["file"], ref["offset"], ref["length"])
            data = record["data"]
            evidence = data.get("evidence")
            if (record["seq"] != ref["seq"] or record["event"] != "RUN.EVIDENCE"
                    or data.get("key") != run.run_id or not isinstance(evidence, dict)
                    or evidence.get("run_id") != run.run_id
                    or evidence.get("ppu_id") != receipt.get("ppu_id")
                    or evidence.get("site_id") != run.site
                    or evidence.get("job_id") != receipt.get("job_id")
                    or data.get("evidence_sha256") != ref["sha256"]
                    or production_log.record_digest(evidence) != ref["sha256"]):
                raise ValueError("evidence identity or digest mismatch")
        except (KeyError, TypeError, ValueError, production_log.ProductionLogError) as exc:
            reason = str(exc)[:200]
            with self._lock:
                try:
                    if run.evidence_invalid != reason:
                        self._emit_locked([production_log.event(
                            "RUN.EVIDENCE_INVALID",
                            f"RUN {run.run_id} PPU {run.alias} SITE {run.site} evidence not "
                            f"verifiable; no ACK", category="DAT", severity="ERROR",
                            run_id=run.run_id, evidence_ref=ref, reason=reason)],
                            barrier=True)
                        run.evidence_invalid = reason
                except Exception:
                    pass
            raise _EvidenceInvalid(str(exc)) from exc
        run.evidence_invalid = None
