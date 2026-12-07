"""Manager-owned Batch coordinator over a Target Set: safe Retry and Stop.

One Batch = an ordered Target Set (``[{ppu_alias, site_ids}]``) spanning one
or more PPUs, one programming Job specification (an ordered erase / program /
verify ``operations`` list with its Programming Image or Bundle) and a policy
``{repeat, replace_ic_before_next_cycle, retry_limit, stop_policy}``. ICPN and
Image are Batch-level and never vary per Site.

Manual Repeat (WP-02): ``repeat`` (1..10000) is the number of logical Cycles
EACH selected Site runs in this one Batch (the Manual Session). A Cycle is one
ordered E/P/V flow on one IC placement; its Retry Attempts stay inside it and
never consume another Cycle. A definite PASS or definite FAIL settles exactly
one Cycle; ``BLOCKED`` (nothing submitted) and ``OUTCOME_UNKNOWN`` never do.
After a settled Cycle the Site lane pauses for the operator's Continue (the
existing Start action, which attests the IC was replaced) - except a PASS in
same-IC Debug mode (``replace_ic_before_next_cycle=false``), which proceeds
through the same admission gates by itself. Every Cycle is a fresh plan, run
and PPU Job on the same lane; there is no second scheduler. Settled Cycles are
appended to the Batch's cycle segment of this journal so a 10000-Cycle session
keeps its evidence while the main record holds only counters and the current
Cycle.

The coordinator only decides WHETHER ANOTHER ATTEMPT IS SUBMITTED. Every
attempt is an ordinary ``BundleProgrammingWorkflow`` plan + run: a new plan, a
new run and a new PPU Job (new Job ID; the Job Binding is re-derived and
re-verified by the PPU for that Job) with ``auto_retry = DISABLED``. There is
no second programming engine, no Gateway batch runtime and no Repeat
scheduler here. Bounded Site lanes advance independently through the same
workflow, with at most one in-flight run per Site and one active Cycle per Site.

Admission separates validity from readiness. A malformed request, or an
unknown or unauthorised Target, refuses the whole Batch and does not consume
the ``start_id``. A Target that is valid but not ready is admitted
``BLOCKED`` with its reason; the other Targets still run.

Per-Target isolation:

* One unready PPU never blocks another. ``OUTCOME_UNKNOWN`` latches its own
  PPU and skips that PPU's remaining Sites; other PPUs continue.
* Readiness read at admission does not authorise a mutation that happens
  later, so every PPU is re-checked immediately before it is operated.
* A ``BLOCKED`` Target spends no retry budget and, by default, does not count
  toward a ``failed_sites`` threshold.
* If the shared safety infrastructure fails - the journal cannot be
  committed, PPU state cannot be judged - the whole Batch fails closed.

Retry (never automatic for an unknown outcome):

* ``OUTCOME_UNKNOWN`` (lost submission, timeout, HTTP 5xx, disconnected,
  incomplete evidence, Manager restart) is never retried and stays latched in
  the workflow until an operator reconciles and acknowledges it.
* ``BLOCKED`` (nothing was submitted) ends the Batch for that Target; it is
  not a FAIL.
* Only a definite ``FAIL`` is eligible, and only when ALL of these hold:
  the run has a receipt of exactly one submitted Job in a terminal state with
  SAFE_OFF verified, and ``retry_block`` reads the PPU as released (Site idle,
  no Job, no held lease, no active or unknown run, no recovery required).
* The Stop Policy is evaluated before a retry is submitted.

Stop Policy (controls only attempts that are not submitted yet):

* ``{"kind": "never"}``;
* ``{"kind": "failed_sites", "threshold": N}``: once N Sites have a FAIL
  outcome, nothing further is submitted. ``N`` is 1 to the Batch's Site count.
* ``request_stop`` (the Console's stop button) is "stop queuing". It never
  cancels a submitted Job, releases a lease, resets a PPU or clears recovery
  state; a running attempt is observed to its end.

Execution status and outcome are separate fields. ``STOPPED`` is a status and
is never reported as an outcome; the outcome is derived from the Targets by
``OUTCOME_UNKNOWN > FAIL > PARTIAL > PASS``, and reads ``BLOCKED`` when no
Target executed at all.

State is journalled before every submission. After a Manager restart nothing
is resubmitted: an interrupted attempt that may have reached a PPU ends
``OUTCOME_UNKNOWN``; only an attempt provably never submitted ends
``BLOCKED``. A journal written by the previous schema is migrated on read,
never refused, and never rewritten in place.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Generator, Mapping

from .programming import (
    MAX_SITES_PER_BATCH, SHARED_CONTROL_FAILURE, TARGET_NOT_READY, TARGET_STATE_UNAVAILABLE,
    TARGET_TRANSACTION_UNKNOWN, BatchPreparation, BundleProgrammingWorkflow, JOB_TERMINAL,
    PROGRAMMING, SITE_DENIED_BEFORE_HARDWARE, ProgrammingError, _m0_timing,
)
from .bootstrap import (PPU_CLASS_MOCK, PPU_CLASS_PHYSICAL, PPU_CLASS_UNKNOWN,
                        BootstrapManagerError)
from . import production_log
from .client import PPUHTTPError

BATCH_SCHEMA = "plasma.manager.programming-batch.v2"
JOURNAL_SCHEMA = "plasma.manager.programming-batch-journal.v2"
LEGACY_BATCH_SCHEMA = "plasma.manager.programming-batch.v1"
LEGACY_JOURNAL_SCHEMA = "plasma.manager.programming-batch-journal.v1"
MAX_RETRY_LIMIT = 5
#: Manual Repeat: Cycles per selected Site in one Manual Session (WP-02).
MAX_REPEAT = 10000
#: After a settled Cycle the PPU may not show THIS Site released yet. The
#: next Cycle re-reads the same gates for at most this long before it pauses
#: for the operator. Only re-checks: no gate is skipped or relaxed meanwhile.
RELEASE_WAIT_S = 60.0
RELEASE_RECHECK_S = 0.5
#: The only verdict that is transient right after a terminal Job: this Site's
#: own release. A peer Site of the same Batch never blocks it (the Platform
#: gate no longer reads PPU-wide activity for programming), and PPU_BUSY now
#: means another Execution Owner, which is paused for, never waited out.
RELEASE_PENDING_REASONS = frozenset({"SITE_NOT_READY_OR_BUSY"})
MAX_TARGETS = 32
STOP_TOKEN = "STOP_QUEUING"
MAX_BATCHES_RETAINED = 32
BATCH_TERMINAL = frozenset({"PASS", "FAIL", "PARTIAL", "OUTCOME_UNKNOWN", "BLOCKED"})
# A Target counts as executed only when a Job was submitted for it.
EXECUTED_OUTCOMES = frozenset({"PASS", "FAIL", "OUTCOME_UNKNOWN"})
SETTLED_UNIT_OUTCOMES = EXECUTED_OUTCOMES | {"PARTIAL"}
PLAN_KEYS = frozenset({"icpn", "operations", "operation", "image_base64", "image_filename",
                       "bundle_base64", "address", "length",
                       # Programming Profile v2: the explicit Completion Policy
                       # of every Job, and the user Profile revision (frozen
                       # once at Batch start; absent: the built-in Profile).
                       "target_finalization", "profile"})
TARGET_KEY = "targets"
POLICY_KEYS = frozenset({"retry_limit", "stop_policy", "repeat", "replace_ic_before_next_cycle"})
START_KEYS = frozenset({"start_id"})
CONTINUE_KEYS = frozenset({"ppu_alias", "site_id", "continue_seq"})
#: Set by the authenticating front (the Control Station BFF), never by a browser.
ACTOR_KEY = "actor"
#: A Site lane waiting for the operator's Continue (replace IC / review FAIL).
AWAITING_CONTINUE = "AWAITING_CONTINUE"


class _SharedControlFailure(RuntimeError):
    """A classified global failure, retaining its actionable reason."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_targets(body: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    """Validated Target Set: ordered, one entry per PPU, no repeated Site.

    Validity is decided before any readiness is read, because an invalid
    Target Set refuses the whole Batch while an unready PPU does not.
    """
    targets = body.get(TARGET_KEY)
    if not isinstance(targets, list) or not 0 < len(targets) <= MAX_TARGETS:
        raise ProgrammingError(
            400, "invalid_request",
            f"targets must be a list of 1 to {MAX_TARGETS} {{ppu_alias, site_ids}} entries")
    seen: set[str] = set()
    parsed: list[dict[str, Any]] = []
    total = 0
    for entry in targets:
        if not isinstance(entry, Mapping) or set(entry) != {"ppu_alias", "site_ids"}:
            raise ProgrammingError(400, "invalid_request",
                                   "each target requires exactly ppu_alias and site_ids")
        alias = entry["ppu_alias"]
        if type(alias) is not str or not alias.strip() or len(alias) > 96:
            raise ProgrammingError(400, "invalid_request", "target ppu_alias is invalid")
        if alias in seen:
            # One entry per PPU keeps the latch, the lease and the once-per-PPU
            # Bundle reuse unambiguous.
            raise ProgrammingError(400, "invalid_request",
                                   f"ppu_alias {alias} appears in more than one target")
        seen.add(alias)
        sites = entry["site_ids"]
        if not isinstance(sites, list) or not sites:
            raise ProgrammingError(400, "invalid_request",
                                   "site_ids must be a non-empty list of Site numbers")
        for site in sites:
            if type(site) is not int or isinstance(site, bool) or not 1 <= site <= 64:
                raise ProgrammingError(400, "invalid_request", "site_id is invalid")
        if len(set(sites)) != len(sites):
            raise ProgrammingError(400, "invalid_request",
                                   f"ppu_alias {alias} repeats a Site")
        total += len(sites)
        parsed.append({"ppu_alias": alias, "site_ids": list(sites)})
    if total > MAX_SITES_PER_BATCH:
        raise ProgrammingError(400, "invalid_request",
                               f"a Batch covers at most {MAX_SITES_PER_BATCH} Sites")
    return tuple(parsed)


def batch_ppu_class(classes: Mapping[str, str]) -> str:
    """The one class of a Batch's PPUs; a Mock/non-Mock mixture is refused.

    ``unknown`` (unproven, e.g. an older Bootstrap) is never Mock, so it may
    not join a Mock PPU in one Batch either.
    """
    values = set(classes.values())
    if PPU_CLASS_MOCK in values and len(values) > 1:
        mock = sorted(alias for alias, value in classes.items() if value == PPU_CLASS_MOCK)
        other = sorted(alias for alias, value in classes.items() if value != PPU_CLASS_MOCK)
        raise ProgrammingError(
            409, "mixed_mock_physical_batch",
            f"a Batch cannot mix Mock PPUs ({', '.join(mock)}) with non-Mock PPUs "
            f"({', '.join(other)})")
    if len(values) == 1:
        return values.pop()
    return PPU_CLASS_PHYSICAL if values == {PPU_CLASS_PHYSICAL} else PPU_CLASS_UNKNOWN


def site_count(targets) -> int:
    return sum(len(target["site_ids"]) for target in targets)


def parse_policy(body: Mapping[str, Any], sites: int = 1) -> dict[str, Any]:
    """Validated ``{repeat, replace_ic_before_next_cycle, retry_limit, stop_policy}``.

    ``repeat`` is the Cycle count of EACH selected Site (1..10000), not a PASS
    quota and not a Batch total. ``sites`` is the Batch's Site count, which
    bounds a ``failed_sites`` threshold at 1..N: a threshold no Batch could
    ever reach would be a policy that silently means "never".
    """
    repeat = body.get("repeat", 1)
    if type(repeat) is not int or not 1 <= repeat <= MAX_REPEAT:
        raise ProgrammingError(400, "invalid_request",
                               f"repeat must be an integer from 1 to {MAX_REPEAT} "
                               "(Cycles per selected Site)")
    replace = body.get("replace_ic_before_next_cycle", True)
    if type(replace) is not bool:
        raise ProgrammingError(400, "invalid_request",
                               "replace_ic_before_next_cycle must be true or false")
    retry = body.get("retry_limit", 0)
    if type(retry) is not int or not 0 <= retry <= MAX_RETRY_LIMIT:
        raise ProgrammingError(400, "invalid_request",
                               f"retry_limit must be an integer from 0 to {MAX_RETRY_LIMIT}")
    stop = body.get("stop_policy", {"kind": "never"})
    if stop == {"kind": "never"}:
        pass
    elif (isinstance(stop, dict) and set(stop) == {"kind", "threshold"}
          and stop["kind"] == "failed_sites"
          and type(stop["threshold"]) is int
          and 1 <= stop["threshold"] <= sites):
        pass
    else:
        raise ProgrammingError(
            400, "invalid_request",
            'stop_policy must be {"kind": "never"} or {"kind": "failed_sites", '
            f'"threshold": 1..{sites}}}')
    return {"repeat": repeat, "replace_ic_before_next_cycle": replace,
            "retry_limit": retry, "stop_policy": dict(stop)}


def aggregate_outcome(units) -> str:
    """The Batch outcome derived from its Targets.

    ``OUTCOME_UNKNOWN > FAIL > PARTIAL > PASS``. Safety outranks everything
    below it, so no number of passing Targets dilutes one unknown. ``PASS``
    requires every scheduled unit to have executed and passed; a Batch that
    did not finish its Target Set reads ``PARTIAL``, and one where nothing
    executed at all reads ``BLOCKED``.
    """
    outcomes = [unit.get("outcome") for unit in units]
    if "OUTCOME_UNKNOWN" in outcomes:
        return "OUTCOME_UNKNOWN"
    if "FAIL" in outcomes:
        return "FAIL"
    # A Site that settled some, not all, of its Repeat Cycles is PARTIAL.
    executed = [outcome for outcome in outcomes if outcome in SETTLED_UNIT_OUTCOMES]
    if not executed:
        return "BLOCKED"
    if len(executed) != len(outcomes) or "PARTIAL" in outcomes:
        return "PARTIAL"
    return "PASS"


def retry_eligibility(run: Mapping[str, Any]) -> tuple[bool, str]:
    """Is this finished run a definite FAIL that a new attempt may follow?"""
    if run.get("outcome") != "FAIL":
        return False, f"OUTCOME_{run.get('outcome')}_IS_NOT_A_DEFINITE_FAIL"
    if run.get("reason") == "FINALIZATION_FAILED":
        # Every Flash step already ran; a new attempt would erase, program and
        # reset the target again. The operator decides, never the Batch.
        return False, "FINALIZATION_FAILED_NOT_RETRYABLE"
    trusted, why = terminal_evidence(run)
    return (True, "DEFINITE_FAIL_SAFE_OFF_VERIFIED") if trusted else (False, why)


def _denied_before_hardware(run: Mapping[str, Any]) -> bool:
    """The Manager's own trusted verdict that this Run's Job touched nothing
    (``programming._job_site_safety``): the Site is left as it was."""
    receipt = run.get("receipt") if isinstance(run.get("receipt"), dict) else {}
    return (run.get("outcome") == "BLOCKED" and run.get("reason") == SITE_DENIED_BEFORE_HARDWARE
            and receipt.get("safe_off_state") == "NOT_TOUCHED"
            and isinstance(receipt.get("site_safety"), dict)
            and receipt["site_safety"].get("class") == "PRE_HARDWARE_DENIED")


def terminal_evidence(run: Mapping[str, Any] | None) -> tuple[bool, str]:
    """Did this run end in a trusted terminal state with SAFE_OFF verified?

    The release condition every next submission on the Site needs, whether
    it is a Retry of the same Cycle or the next Repeat Cycle.
    """
    if not isinstance(run, Mapping):
        return False, "NO_TRUSTED_TERMINAL_JOB_STATE"
    receipt = run.get("receipt")
    if not isinstance(receipt, dict):
        return False, "NO_TRUSTED_TERMINAL_JOB_STATE"
    if run.get("job_submission_count") != 1 or run.get("auto_retry") != "DISABLED":
        return False, "JOB_SUBMISSION_NOT_EXACTLY_ONE"
    if type(receipt.get("job_id")) is not str or receipt.get("job_state") not in JOB_TERMINAL:
        return False, "NO_TRUSTED_TERMINAL_JOB_STATE"
    if receipt.get("safe_off") is not True and not _denied_before_hardware(run):
        return False, "SAFE_OFF_NOT_VERIFIED"
    if (receipt.get("observed_job_binding_sha256") != receipt.get("expected_job_binding_sha256")
            or receipt.get("observed_resource_set_sha256")
            != receipt.get("expected_resource_set_sha256")
            or receipt.get("observed_execution_plan_sha256")
            != receipt.get("expected_execution_plan_sha256")):
        # The PPU did not prove it ran the Job that was planned.
        return False, "JOB_IDENTITY_NOT_CONFIRMED"
    if receipt.get("safe_off") is not True:
        return True, "TERMINAL_HARDWARE_NOT_TOUCHED"
    return True, "TERMINAL_SAFE_OFF_VERIFIED"


def batch_reason(units, outcome: str, fallback: str | None = None) -> str | None:
    """The reason of the Target that decided the Batch outcome.

    A single-Target Batch therefore reports that Target's reason unchanged,
    and a mixed Batch reports the reason of the Target whose outcome won the
    priority rather than inventing a summary of its own.
    """
    for unit in units:
        if unit.get("outcome") == outcome and unit.get("reason"):
            return unit["reason"]
    for unit in units:
        if unit.get("reason"):
            return unit["reason"]
    return fallback


#: Refusals that describe the REQUEST, not a Target. No other PPU could
#: satisfy them, so they refuse the whole Batch (§5.3 validity).
REQUEST_INVALID_CODES = frozenset({
    "invalid_request", "operations_invalid", "image_too_large", "bundle_too_large",
})

def _source_of(body: Mapping[str, Any]) -> str:
    """The Programming Source a Batch carries, read from the request alone."""
    if "bundle_base64" in body:
        return "bundle"
    return "image" if "image_base64" in body else "range"


def _unit_status(outcome: str | None, *, stopped: bool = False) -> str:
    if outcome in SETTLED_UNIT_OUTCOMES:
        return "FINISHED"
    if outcome == "BLOCKED":
        return "BLOCKED"
    return "SKIPPED" if stopped else "NOT_RUN"


def new_cycle(planned: int) -> dict[str, Any]:
    """Per-Site Repeat accounting: counters plus the one current Cycle.

    ``attempts_archived`` counts the attempt records already moved out of
    ``unit["attempts"]`` into this Batch's cycle segment. Every attempt record
    is therefore counted in exactly one place - the archive counter or the
    current list - so the Site's cumulative attempts are their sum, read
    without the segment (Batch Statistics v1).
    """
    return {"planned": planned, "index": 1, "cycle_id": secrets.token_hex(16),
            "state": "ACTIVE", "disposition": None,
            "settled": 0, "pass": 0, "fail": 0, "retry_attempts": 0,
            "attempts_archived": 0,
            "continue_seq": 0, "continued_seq": 0, "wait_reason": None,
            "last": None, "last_continue": None}


def _current_cycle_settled(cycle: Mapping[str, Any]) -> bool:
    """Whether the attempts still held for the current Cycle are already
    accounted in its settled counters (``retry_attempts``)."""
    if cycle.get("cycle_id") is None:
        # Journalled before Manual Repeat: settled as its one Cycle on load.
        return bool(cycle.get("settled"))
    last = cycle.get("last")
    return isinstance(last, Mapping) and last.get("cycle_id") == cycle["cycle_id"]


def unit_statistics(unit: Mapping[str, Any]) -> dict[str, int]:
    """Cumulative attempt counters of one Site, from O(1) journal state.

    ``attempts``: every attempt record of every Cycle of this Site (one
    Manager-planned Job attempt each, Retries included). ``retry_attempts``:
    those beyond the first attempt of their Cycle - the settled Cycles'
    counter plus the Retries of a Cycle that is still running or ended
    unsettled (``OUTCOME_UNKNOWN`` / ``BLOCKED`` / stopped).
    """
    cycle = unit["cycle"]
    current = unit.get("attempts") or []
    retries = cycle.get("retry_attempts", 0)
    if not _current_cycle_settled(cycle):
        retries += sum(1 for attempt in current if (attempt.get("attempt") or 1) > 1)
    return {"attempts": cycle.get("attempts_archived", 0) + len(current),
            "retry_attempts": retries}


def ensure_cycle(batch: dict[str, Any]) -> None:
    """A record journalled before Manual Repeat reads as a one-Cycle session."""
    policy = batch.get("policy")
    if isinstance(policy, dict):
        policy.setdefault("replace_ic_before_next_cycle", True)
    for unit in batch.get("units") or []:
        if isinstance(unit.get("cycle"), dict):
            continue
        cycle = new_cycle(1)
        outcome = unit.get("outcome")
        attempts = unit.get("attempts") or []
        cycle["cycle_id"] = None
        if outcome in ("PASS", "FAIL"):
            cycle.update(settled=1, state="ENDED", disposition="COMPLETED" if outcome == "PASS"
                         else "COMPLETED_WITH_FAILURES",
                         retry_attempts=max(0, len(attempts) - 1),
                         **{outcome.lower(): 1})
        elif outcome is not None:
            cycle.update(state="ENDED", disposition=outcome)
        unit["cycle"] = cycle


def _receipt_summary(run: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The PPU evidence an operator sees for a settled Cycle (no free text)."""
    if not isinstance(run, Mapping):
        return None
    receipt = run.get("receipt") if isinstance(run.get("receipt"), dict) else {}
    return {
        "run_id": run.get("run_id"), "outcome": run.get("outcome"), "reason": run.get("reason"),
        "job_id": receipt.get("job_id"), "job_state": receipt.get("job_state"),
        "flash_result": receipt.get("flash_result"), "safe_off": receipt.get("safe_off"),
        "safe_off_source": receipt.get("safe_off_source"),
        "safe_off_state": receipt.get("safe_off_state"),
        "site_safety": receipt.get("site_safety"),
        "job_binding_confirmed": (receipt.get("observed_job_binding_sha256") is not None
                                  and receipt.get("observed_job_binding_sha256")
                                  == receipt.get("expected_job_binding_sha256")),
        "job_binding_sha256": receipt.get("observed_job_binding_sha256"),
        "resource_set_sha256": receipt.get("observed_resource_set_sha256"),
        "profile_snapshot_sha256": receipt.get("observed_profile_snapshot_sha256"),
        "execution_plan_sha256": receipt.get("observed_execution_plan_sha256"),
        "readback_sha256": receipt.get("readback_sha256"),
        "bytes_verified": receipt.get("bytes_verified"),
        "elapsed_ms": receipt.get("elapsed_ms"),
    }


def _site_failed(unit: Mapping[str, Any]) -> bool:
    """A Site counts toward ``failed_sites`` once, by any failed Cycle."""
    cycle = unit.get("cycle") or {}
    return unit.get("outcome") == "FAIL" or cycle.get("fail", 0) > 0


def migrate_batch_record(batch: Mapping[str, Any]) -> dict[str, Any]:
    """A journalled Batch of the previous schema, read as a single-Target one.

    Read-only: the caller's record is not modified and the stored journal is
    never rewritten in place. The shape changes; nothing is reinterpreted. An
    interrupted attempt stays interrupted, for the restart rule to judge under
    exactly the rule it would have met before the upgrade.
    """
    alias, site = batch["ppu_alias"], batch["site_id"]
    attempts = [dict(attempt) for attempt in (batch.get("attempts") or [])]
    for attempt in attempts:
        attempt.setdefault("job_key", {"batch_id": batch["batch_id"], "ppu_alias": alias,
                                       "site_id": site, "attempt": attempt.get("attempt")})
    outcome = batch.get("outcome")
    # A v1 Batch reported STOPPED in the outcome field. Execution status and
    # outcome are separate now, so the stop moves to the status it always was.
    stopped = outcome == "STOPPED"
    unit_outcome = None if stopped else outcome
    unit = {
        "ppu_alias": alias, "site_id": site,
        "status": _unit_status(unit_outcome, stopped=stopped),
        "outcome": unit_outcome, "reason": batch.get("reason"),
        "attempts": attempts,
    }
    return {
        "schema": BATCH_SCHEMA, "batch_id": batch["batch_id"],
        "start_id": batch.get("start_id"),
        "targets": [{"ppu_alias": alias, "site_ids": [site]}],
        "operations": batch.get("operations"), "source": batch.get("source"),
        "icpn": batch.get("icpn"), "policy": batch.get("policy"),
        "state": batch.get("state"),
        "execution_status": ("STOPPED" if stopped or batch.get("stop_requested")
                             else "COMPLETED" if batch.get("state") == "finished"
                             else "RUNNING"),
        "outcome": aggregate_outcome([unit]) if outcome is not None else None,
        "reason": batch.get("reason"),
        "stop_requested": bool(batch.get("stop_requested")),
        "units": [unit],
        "created_at": batch.get("created_at"), "updated_at": batch.get("updated_at"),
        "started_at": batch.get("started_at"), "finished_at": batch.get("finished_at"),
        "migrated_from": LEGACY_BATCH_SCHEMA,
    }


class ProgrammingBatchCoordinator:
    def __init__(self, workflow: BundleProgrammingWorkflow, *,
                 journal_path: Path | None = None,
                 platform_gate: Callable[[str], tuple[str, str] | None] | None = None,
                 shared_control_gate: Callable[[], tuple[str, str] | None] | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 spawn: Callable[[Callable[[], None]], None] | None = None,
                 poll_interval_s: float = 0.1,
                 monotonic: Callable[[], float] = time.monotonic,
                 release_wait_s: float = RELEASE_WAIT_S,
                 invalidations=None) -> None:
        self.workflow = workflow
        self.invalidations = invalidations
        self.journal_path = journal_path
        # The Manager's Platform maintenance gate, evaluated per Target PPU at
        # admission and again immediately before each PPU is operated.
        self.platform_gate = platform_gate
        self.shared_control_gate = shared_control_gate or getattr(
            getattr(platform_gate, "__self__", None), "shared_control_gate", None)
        self.workflow.shared_control_gate = self.shared_control_gate
        self.sleep = sleep
        self.spawn = spawn or (lambda target: threading.Thread(
            target=target, name="plasma-programming-batch", daemon=True).start())
        self.poll_interval_s = poll_interval_s
        self.monotonic = monotonic
        self.release_wait_s = release_wait_s
        self._lock = threading.RLock()
        self._batches: dict[str, dict[str, Any]] = {}
        self._reservation_blocks: dict[str, dict[str, tuple[str, str]]] = {}
        self._control_failure: str | None = None
        #: Where a journal of the previous schema lives, if one does. It is
        #: opened, never written: not overwritten, truncated, deleted or
        #: renamed out of the way. The v2 writer keeps its own file.
        self._legacy_path: Path | None = None
        self._v2_path: Path | None = journal_path
        #: Batches that came from the legacy journal. They stay in memory and
        #: are never copied into the v2 file, so the v1 journal remains the
        #: one and only record of its own Batches.
        self._legacy_ids: set[str] = set()
        #: Cycle History when no journal file is configured (Host tests).
        self._memory_ledger: dict[str, list[dict[str, Any]]] = {}
        #: History records of a load or migration, committed together with
        #: the working set they explain (one atomic production-log commit).
        self._staged_ledger: list[tuple[str, dict[str, Any]]] | None = None
        #: The unified Controller production log (PERF-04-01), shared with
        #: the workflow: Batches, Cycle History and Production History.
        self.production_log: production_log.ProductionLog | None = None
        self._load_journal()

    # ------------------------------------------------------------------ journal
    def _read_journal(self, path: Path) -> tuple[str, list[Any]]:
        """One journal file, by schema. An unreadable journal fails closed."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("schema")
            schema = data.get("schema")
            if schema not in (JOURNAL_SCHEMA, LEGACY_JOURNAL_SCHEMA):
                raise ValueError("schema")
            batches = data["batches"]
            if not isinstance(batches, list):
                raise ValueError("batches")
            return schema, batches
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(
                "Programming batch journal is unreadable; refusing to start") from exc

    def _load_journal(self) -> None:
        """Load the working set from the production log (PERF-04-01).

        A Batch journal written before the production log existed is
        migrated once: the legacy (v1) and v2 journals are read as before -
        v1 for its history, v2 for everything since, both into the one
        canonical in-memory model, v2 winning where both name a Batch - and
        their Cycle segments are imported. The whole working set and history
        are then committed to the log atomically, and the old files are kept
        byte-for-byte beside markers that make an older Manager refuse them.
        """
        if self.journal_path is None:
            return
        directory = self.journal_path.parent / production_log.DIRECTORY_NAME
        log = self.workflow.production_log
        if log is None or log.directory != directory or log.superseded:
            try:
                log = production_log.ProductionLog(directory)
            except production_log.ProductionLogError as exc:
                raise RuntimeError(
                    f"Production log is unrecoverable; refusing to start: {exc}") from exc
        self.production_log = log
        path = self.journal_path
        marker = production_log.is_retired_marker(path)
        if marker and not log.has_migration(path.name):
            raise RuntimeError("Production log is missing after migration; refusing to start "
                               "(restore it, or reconcile the retired journal)")
        try:
            migrate = log.check_legacy(path)
        except production_log.ProductionLogError as exc:
            raise RuntimeError(f"Refusing to start: {exc}") from exc
        legacy_records: list[Any] = []
        v2_records: list[Any] = []
        if migrate:
            schema, records = self._read_journal(path)
            if schema == LEGACY_JOURNAL_SCHEMA:
                self._legacy_path = path
                self._v2_path = path.with_name(path.name + ".v2")
                legacy_records = records
                if self._v2_path.exists():
                    _schema, v2_records = self._read_journal(self._v2_path)
            else:
                v2_records = records
        else:
            try:
                v2_records = production_log.assemble_batches({
                    "batch": log.entities("batch"), "unit": log.entities("unit")})
            except production_log.ProductionLogError as exc:
                raise RuntimeError(
                    "Programming batch journal is unreadable; refusing to start") from exc
        # Migrated on read, never refused: an interrupted attempt in a legacy
        # record is exactly what the restart rule has to judge.
        legacy = {}
        for record in legacy_records:
            batch = migrate_batch_record(record)
            legacy[batch["batch_id"]] = batch
        current = {record["batch_id"]: record for record in v2_records}
        self._refuse_conflicting_identities(legacy, current)
        self._staged_ledger = []
        imported = 0
        if migrate:
            segments = self._v2_path.with_name(self._v2_path.name + ".cycles")
            for batch_id in list(legacy) + [b for b in current if b not in legacy]:
                for record in self._read_segment(segments / f"{batch_id}.jsonl"):
                    self._staged_ledger.append((batch_id, record, True))
                    imported += 1
        for batch_id, batch in legacy.items():
            if batch_id in current:
                # Both files tell the same story; v2 owns it from here, and
                # the legacy copy is not loaded twice.
                continue
            self._admit_loaded(batch)
        for record in v2_records:
            self._admit_loaded(record)
        migrations = None
        if migrate:
            migrations = {path.name: {
                "sha256": production_log.file_sha256(path), "kind": "batch",
                "records": len(legacy) + len(current), "cycle_records": imported,
                **({"v2_sha256": production_log.file_sha256(self._v2_path)}
                   if self._legacy_path is not None and self._v2_path.exists() else {})}}
        with self._lock:
            try:
                self._persist_locked(migrations=migrations)
            finally:
                self._staged_ledger = None
            # Interrupted Batches were just closed from their held Runs and
            # journalled; a Run whose Batch is no longer active is consumed.
            self.workflow.release_lane_runs(active_owners={
                b["batch_id"] for b in self._batches.values() if b.get("state") != "finished"})
        if not marker:
            v2_path = self._v2_path or path
            for retired in (path, path.with_name(path.name + ".v2"),
                            v2_path.with_name(v2_path.name + ".cycles"),
                            path.with_name(path.name + ".cycles")):
                production_log.retire_legacy(retired)
        self._v2_path = path

    @staticmethod
    def _read_segment(path: Path) -> list[dict[str, Any]]:
        """Complete records of a pre-PERF-04-01 Cycle segment (migration)."""
        if not path.exists():
            return []
        records = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue  # a torn line from a crash mid-append is not a record
            if isinstance(record, dict):
                records.append(record)
        return records

    @staticmethod
    def _transaction_identity(batch: Mapping[str, Any]) -> dict[str, Any]:
        """What two records of one Batch must agree on to be the same Batch.

        Timestamps and bookkeeping are left out; what is compared is the
        transaction: which start admitted it, what it was aimed at, what it
        concluded, and every Job identity and SAFE_OFF result underneath.
        """
        return {
            "start_id": batch.get("start_id"),
            "targets": batch.get("targets"),
            "outcome": batch.get("outcome"),
            "units": [{
                "ppu_alias": unit.get("ppu_alias"), "site_id": unit.get("site_id"),
                "outcome": unit.get("outcome"),
                "attempts": [{key: attempt.get(key) for key in
                              ("attempt", "plan_id", "run_id", "job_id",
                               "job_binding_sha256", "outcome", "safe_off")}
                             for attempt in unit.get("attempts") or []],
            } for unit in batch.get("units") or []],
        }

    def _refuse_conflicting_identities(self, legacy: Mapping[str, Any],
                                       current: Mapping[str, Any]) -> None:
        """Fail closed on a transaction identity that cannot be proven.

        Two journals may hold the same Batch - that is normal, and harmless
        while they say the same thing. When they do not, there is no safe way
        to pick a winner: preferring the later writer can bury an
        ``OUTCOME_UNKNOWN`` that an operator still has to reconcile, and
        preferring the older one can lose a Job that really ran. The same is
        true of a start ID that two different Batches claim, since one start
        admits at most one Batch. Either way the Manager refuses to start and
        says exactly which identity it could not prove; an operator reconciles
        it. Deleting the v2 journal is NOT the remedy - it holds real
        transactions.
        """
        conflicts = []
        for batch_id, record in current.items():
            older = legacy.get(batch_id)
            if older is not None and (self._transaction_identity(older)
                                      != self._transaction_identity(record)):
                conflicts.append(f"batch_id {batch_id} differs between the journals")
        claimed: dict[str, str] = {}
        for batch_id, record in list(legacy.items()) + list(current.items()):
            start_id = record.get("start_id")
            if start_id is None:
                continue
            if claimed.setdefault(start_id, batch_id) != batch_id:
                conflicts.append(
                    f"start_id {start_id} is claimed by {claimed[start_id]} and {batch_id}")
        if conflicts:
            raise RuntimeError(
                "Programming batch journals disagree about a transaction identity; "
                "refusing to start without reconciliation: " + "; ".join(sorted(conflicts)))

    def _admit_loaded(self, batch: dict[str, Any]) -> None:
        # Old journals have no authoritative timing; never infer it from updates.
        batch.setdefault("started_at", None)
        batch.setdefault("finished_at", None)
        ensure_cycle(batch)
        self._restore_attempt_counters(batch)
        if batch.get("outcome") is None:
            self._close_interrupted(batch)
        self._batches[batch["batch_id"]] = batch

    def _restore_attempt_counters(self, batch: dict[str, Any]) -> None:
        """A record journalled before Batch Statistics v1 has no
        ``attempts_archived``: count it once, at load, from its own cycle
        segment. Archived attempts are those of every ``blocked_dispatch``
        record and of every settled Cycle other than the current one (whose
        attempts are still held in the unit). Never repeated per read."""
        units = [unit for unit in batch.get("units") or []
                 if "attempts_archived" not in unit["cycle"]]
        if not units:
            return
        records = self._ledger_records(batch["batch_id"])
        for unit in units:
            cycle = unit["cycle"]
            # A crash after a segment append and before the main write leaves
            # those attempts in the unit too: they are not archived yet.
            held = {attempt.get("plan_id") for attempt in unit.get("attempts") or []}

            def archived(record: Mapping[str, Any]) -> bool:
                if (record.get("ppu_alias") != unit["ppu_alias"]
                        or record.get("site_id") != unit["site_id"]):
                    return False
                if any(a.get("plan_id") in held for a in record.get("attempts") or []):
                    return False
                return (record.get("type") == "blocked_dispatch"
                        or (record.get("type") == "cycle"
                            and record.get("cycle_id") != cycle.get("cycle_id")))
            cycle["attempts_archived"] = sum(
                len(record.get("attempts") or []) for record in records if archived(record))

    def _close_interrupted(self, batch: dict[str, Any]) -> None:
        """A Batch the Manager was stopped in: decide from the run journal,
        never by submitting anything again. The judgement is per Site."""
        for unit in batch["units"]:
            if unit.get("outcome") is not None:
                continue
            cycle = unit["cycle"]
            attempts = unit.get("attempts") or []
            settled_now = (cycle["last"] is not None
                           and cycle["last"].get("cycle_id") == cycle["cycle_id"])
            if (cycle["state"] == AWAITING_CONTINUE or (cycle["settled"] and not attempts)
                    or (settled_now and cycle["disposition"] != "OUTCOME_UNKNOWN")):
                # Paused between Cycles, or the next Cycle never got an
                # attempt: nothing is in flight. The session ends here; the
                # plan bytes are not journalled, so it is never resumed.
                outcome, reason = self._conclude(unit, None, "MANAGER_RESTARTED_SESSION_ENDED")
                unit.update(status=_unit_status(outcome, stopped=True), outcome=outcome,
                            reason=reason)
                cycle["state"] = "ENDED"
                continue
            last = attempts[-1] if attempts else None
            run = self._run_of(unit["ppu_alias"], last) if last else None
            if last is None or (last.get("run_id") is None and run is None
                                and last.get("state") == "planned"):
                # Provably never submitted - no attempt was journalled, or one
                # was journalled and never started. That proof is the only
                # BLOCKED a restart may conclude.
                outcome, reason = "BLOCKED", "MANAGER_RESTARTED_BEFORE_SUBMISSION"
            elif run is not None and run.get("outcome") in ("PASS", "FAIL", "BLOCKED"):
                # The attempt itself finished; only the bookkeeping was cut.
                self._record_attempt(last, run)
                outcome = run["outcome"]
                reason = ("MANAGER_RESTARTED_NO_FURTHER_ATTEMPT" if outcome == "FAIL"
                          else run.get("reason"))
            else:
                # Not provably unsent, so never BLOCKED.
                if run is not None:
                    self._record_attempt(last, run)
                outcome, reason = "OUTCOME_UNKNOWN", "MANAGER_RESTARTED_DURING_ATTEMPT"
            if outcome in ("PASS", "FAIL"):
                # The interrupted Cycle did settle: account it exactly once.
                self._settle_cycle(batch, unit, outcome, reason, run, persist=False)
                outcome = None if cycle["settled"] < cycle["planned"] else outcome
                if outcome is None:
                    reason = "MANAGER_RESTARTED_SESSION_ENDED"
            elif outcome == "BLOCKED" and cycle["settled"]:
                outcome, reason = None, "MANAGER_RESTARTED_SESSION_ENDED"
            outcome, reason = self._conclude(unit, outcome, reason)
            unit.update(status=_unit_status(outcome, stopped=outcome is None),
                        outcome=outcome, reason=reason)
            cycle["state"] = "ENDED"
        outcome = aggregate_outcome(batch["units"])
        batch.update(state="finished", outcome=outcome,
                     execution_status="STOPPED" if batch.get("stop_requested") else "COMPLETED",
                     reason=batch_reason(batch["units"], outcome,
                                         batch.get("reason") or "MANAGER_RESTARTED"),
                     finished_at=self._terminal_time(batch), updated_at=_now())

    def _persist_locked(self, *, migrations: Mapping[str, Any] | None = None) -> None:
        try:
            if migrations:
                self._write_journal_locked(migrations=migrations)
            else:
                self._write_journal_locked()
            if self.invalidations is not None:
                self.invalidations.publish("batch")
        except Exception as exc:
            self._control_failure = f"BATCH_JOURNAL_{type(exc).__name__}"
            with self.workflow._lock:
                self.workflow._control_failure = self._control_failure
            raise

    def _write_journal_locked(self, *, migrations: Mapping[str, Any] | None = None) -> None:
        """Append what changed in the retained Batches to the production log.

        Each Batch is stored as its head and one record per Site unit, and
        only changed fields are written (PERF-04-01); the retention rule is
        unchanged. A pruned Batch leaves the working set, never the history.
        """
        owned = [batch for batch in self._batches.values()
                 if batch["batch_id"] not in self._legacy_ids]
        kept = sorted((b for b in owned if b["outcome"] not in (None, "OUTCOME_UNKNOWN")),
                      key=lambda b: b["created_at"])[-MAX_BATCHES_RETAINED:]
        kept += [b for b in owned if b["outcome"] in (None, "OUTCOME_UNKNOWN")]
        kept_ids = {b["batch_id"] for b in kept}
        pruned = {b["batch_id"] for b in owned if b["batch_id"] not in kept_ids}
        if pruned - self.workflow.pruned_batch_ids:
            # Drop the admitting starts FIRST: a crash between the two writes
            # leaves a Batch without its start (harmless), never a CONSUMED
            # start without its Batch.
            with self.workflow._lock:
                self.workflow.pruned_batch_ids |= pruned
                self.workflow._persist_locked()
        for batch_id in pruned:
            # Volatile Cycle History shares its Batch's retention.
            self._memory_ledger.pop(batch_id, None)
        if self.production_log is None:
            return
        heads: dict[str, Any] = {}
        units: dict[str, Any] = {}
        for batch in kept:
            head, parts = production_log.split_batch(batch)
            heads[batch["batch_id"]] = head
            units.update(parts)
        self.production_log.sync({"batch": heads, "unit": units},
                                 ledger=self._staged_ledger or (), migrations=migrations)
        if self._staged_ledger is not None:
            self._staged_ledger = []

    def _update(self, batch: dict[str, Any], **changes: Any) -> None:
        with self._lock:
            batch.update(changes)
            batch["updated_at"] = _now()
            self._persist_locked()

    # ------------------------------------------------------------ cycle history
    def _history_record(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """A Batch history record as Production History keeps it: with the
        transaction receipts of its attempts and the planned Cycle count."""
        batch = self._batches.get(str(record.get("batch_id")), {})
        with self.workflow._lock:
            receipts = [dict(run.receipt) for attempt in record.get("attempts", [])
                        if (run := self.workflow._runs.get(attempt.get("run_id"))) is not None
                        and isinstance(run.receipt, dict)]
        return {**record, "transaction_receipts": receipts,
                "planned_cycles": (batch.get("policy") or {}).get("repeat", 1)}

    #: Production History fields that a Cycle History page never carried.
    _HISTORY_ONLY = ("transaction_receipts", "planned_cycles", "record_id")

    def _archive_controller_record(self, record: Mapping[str, Any]) -> None:
        """A history-only record (not part of the Batch's Cycle History)."""
        if self.production_log is None:
            return
        self.production_log.history_record(self._history_record(record))

    def _read_history(self, predicate: Callable[[Mapping[str, Any], str | None], bool], *,
                      day: str | None = None) -> list[dict[str, Any]]:
        """Production History records, oldest first: records archived before
        the production log existed (read-only), then the log's."""
        if self.journal_path is None:
            return []
        records = []
        legacy = self.journal_path.parent / "programming-history" / "records"
        for archive in ([legacy / f"{day}.jsonl"] if day is not None
                        else sorted(legacy.glob("????-??-??.jsonl")) if legacy.is_dir() else []):
            if not archive.exists():
                continue
            with archive.open() as stream:
                for line in stream:
                    if not line.endswith("\n"):
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(record, dict) and predicate(record, None):
                        records.append(record)
        if self.production_log is not None:
            days = production_log.day_files(day) if day is not None else None
            records.extend(entry["data"] for entry in self.production_log.history(
                lambda entry: predicate(entry["data"], entry.get("at")), days=days))
        return records

    def controller_history(self, day: str, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        try:
            if datetime.strptime(day, "%Y-%m-%d").strftime("%Y-%m-%d") != day:
                raise ValueError("date")
            if offset < 0 or not 1 <= limit <= 1000:
                raise ValueError("page")
        except (ValueError, TypeError):
            raise ProgrammingError(400, "invalid_request", "date YYYY-MM-DD and valid page required")
        records = self._read_history(
            lambda r, at: production_log.history_day(r, at) == day, day=day)
        page = [{**record, "seq": seq}
                for seq, record in enumerate(records) if offset <= seq < offset + limit]
        return {"ok": True, "date": day, "offset": offset, "total": len(records),
                "next_offset": offset + len(page), "records": page}

    def _ledger_append_locked(self, batch_id: str, record: Mapping[str, Any]) -> None:
        """Durably append one Cycle History record BEFORE the working set
        reflects it. It is the Production History record too (one copy)."""
        try:
            if self.production_log is None:
                self._memory_ledger.setdefault(batch_id, []).append(dict(record))
            elif self._staged_ledger is not None:
                self._staged_ledger.append((batch_id, self._history_record(record)))
            else:
                self.production_log.ledger(batch_id, self._history_record(record))
            if self.invalidations is not None:
                self.invalidations.publish("cycle")
        except Exception as exc:
            self._control_failure = f"BATCH_CYCLE_JOURNAL_{type(exc).__name__}"
            with self.workflow._lock:
                self.workflow._control_failure = self._control_failure
            raise

    def _ledger_page(self, batch_id: str, offset: int,
                     limit: int) -> tuple[int, list[tuple[int, dict[str, Any] | None]]]:
        """``(total, [(seq, record), ...])`` for ``seq`` in ``offset..+limit``.

        ``seq`` is the record's position in the Batch's append-only Cycle
        History: stable, gap-free and never reused while the Batch is
        retained. A page is an indexed seek + read, never a history rescan.
        """
        if self.production_log is None:
            records = self._memory_ledger.get(batch_id, [])
            return len(records), [(seq, dict(records[seq]))
                                  for seq in range(offset, min(len(records), offset + limit))]
        total, page = self.production_log.ledger_page(batch_id, offset, limit)
        return total, [(seq, None if record is None else {
            key: value for key, value in record.items() if key not in self._HISTORY_ONLY})
            for seq, record in page]

    def _ledger_records(self, batch_id: str) -> list[dict[str, Any]]:
        if self.production_log is None:
            return [dict(r) for r in self._memory_ledger.get(batch_id, [])]
        records = self.production_log.ledger_records(batch_id)
        records += [dict(entry[1]) for entry in self._staged_ledger or () if entry[0] == batch_id]
        return records

    def _settle_cycle(self, batch: dict[str, Any], unit: dict[str, Any], outcome: str,
                      reason: str | None, run: Mapping[str, Any] | None, *,
                      persist: bool = True) -> None:
        """One definite PASS or FAIL settles exactly one Cycle, once.

        Retry Attempts inside it are counted separately and never consume
        another Cycle. The segment record is written first; a crash between
        the two writes is recognised on restart by the Cycle ID and never
        counted twice.
        """
        with self._lock:
            cycle = unit["cycle"]
            if (cycle["cycle_id"] is not None and cycle["last"] is not None
                    and cycle["last"].get("cycle_id") == cycle["cycle_id"]):
                return  # this Cycle is already accounted
            attempts = [dict(a) for a in unit.get("attempts") or []]
            summary = _receipt_summary(run)
            record = {"type": "cycle", "batch_id": batch["batch_id"],
                      "ppu_alias": unit["ppu_alias"], "site_id": unit["site_id"],
                      "cycle_index": cycle["index"], "cycle_id": cycle["cycle_id"],
                      "outcome": outcome, "reason": reason, "attempts": attempts,
                      "receipt": summary,
                      "replace_ic_before_next_cycle":
                          batch["policy"].get("replace_ic_before_next_cycle", True),
                      "settled_at": _now()}
            already = (not persist and cycle["cycle_id"] is not None and any(
                r.get("type") == "cycle" and r.get("cycle_id") == cycle["cycle_id"]
                and r.get("site_id") == unit["site_id"]
                and r.get("ppu_alias") == unit["ppu_alias"]
                for r in self._ledger_records(batch["batch_id"])))
            if not already:
                # One durable production-log record is both this Batch's
                # Cycle History and the Controller Production History.
                self._ledger_append_locked(batch["batch_id"], record)
            cycle["settled"] += 1
            cycle["pass" if outcome == "PASS" else "fail"] += 1
            cycle["retry_attempts"] += max(0, len(attempts) - 1)
            cycle["last"] = {"cycle_index": cycle["index"], "cycle_id": cycle["cycle_id"],
                             "outcome": outcome, "reason": reason,
                             "attempts": len(attempts), "receipt": summary,
                             "settled_at": record["settled_at"]}
            batch["updated_at"] = _now()
            if persist:
                self._persist_locked()

    @staticmethod
    def _conclude(unit: dict[str, Any], outcome: str | None,
                  reason: str | None) -> tuple[str | None, str | None]:
        """The Site's final outcome from its settled Cycles.

        A one-Cycle Site reports exactly its Cycle, as before Repeat existed.
        A Site that settled at least one Cycle is FAIL when any Cycle failed,
        PARTIAL when Cycles remain, else PASS; an unknown always wins.
        """
        cycle = unit["cycle"]
        settled, planned = cycle["settled"], cycle["planned"]
        if outcome == "OUTCOME_UNKNOWN":
            disposition = "OUTCOME_UNKNOWN"
        elif not settled:
            disposition = "BLOCKED" if outcome == "BLOCKED" else "STOPPED"
        else:
            outcome = ("FAIL" if cycle["fail"] else "PARTIAL" if settled < planned else "PASS")
            if settled >= planned:
                disposition = "COMPLETED_WITH_FAILURES" if cycle["fail"] else "COMPLETED"
                if planned > 1:
                    reason = disposition
            elif reason is not None and reason.startswith("CYCLE_NOT_RELEASED_"):
                disposition = "SAFETY_BLOCKED"
            else:
                disposition = "STOPPED"
        # The state turns ENDED only where the Site outcome is recorded.
        cycle.update(disposition=disposition, wait_reason=None)
        return outcome, reason

    # ------------------------------------------------------------------ helpers
    def _run_of(self, alias: str, attempt: Mapping[str, Any] | None) -> dict[str, Any] | None:
        """The workflow run of an attempt, by run ID or by its consumed plan."""
        if attempt is None:
            return None
        with self.workflow._lock:
            if attempt.get("run_id") is not None:
                # Direct lookup: a Batch status read must not copy every Run.
                run = self.workflow._runs.get(attempt["run_id"])
                return run.as_dict() if run is not None and run.alias == alias else None
            runs = [run.as_dict() for run in self.workflow._runs.values() if run.alias == alias]
        for run in runs:
            if (attempt.get("run_id") is None
                    and (run.get("plan") or {}).get("plan_id") == attempt.get("plan_id")):
                return run
        return None

    @staticmethod
    def _record_attempt(attempt: dict[str, Any], run: Mapping[str, Any]) -> None:
        receipt = run.get("receipt") if isinstance(run.get("receipt"), dict) else {}
        job = run.get("job") if isinstance(run.get("job"), dict) else {}
        attempt.update(
            run_id=run.get("run_id"), state="finished" if run.get("outcome") else "running",
            outcome=run.get("outcome"), reason=run.get("reason"),
            job_id=receipt.get("job_id") or job.get("job_id"),
            safe_off=receipt.get("safe_off"), safe_off_state=receipt.get("safe_off_state"),
            finished_at=run.get("updated_at"))

    def _unit_progress(self, unit: Mapping[str, Any]) -> dict[str, Any] | None:
        """Read-only PPU progress of this Site's latest attempt.

        Lanes run concurrently while a Batch carries one ``current_run``, so a
        reader needs each Site's own progress. It is a projection of that
        Site's run record for display only; it never judges an outcome.
        """
        attempts = unit.get("attempts") or []
        if not attempts:
            return None
        attempt = attempts[-1]
        run = self._run_of(unit["ppu_alias"], attempt)
        if run is None or run.get("site_id") != unit["site_id"]:
            return None
        job = run.get("job") if isinstance(run.get("job"), dict) else {}
        percent = job.get("progress_percent")
        return {
            "attempt": attempt.get("attempt"), "run_id": run.get("run_id"),
            "job_id": job.get("job_id"), "job_state": job.get("state"), "stage": job.get("stage"),
            "job_attempt": job.get("attempt") if type(job.get("attempt")) is int else None,
            "stage_states": job.get("stage_states") if isinstance(job.get("stage_states"), dict) else {},
            "stage_events": job.get("stage_events") if isinstance(job.get("stage_events"), list) else [],
            "progress_percent": percent if type(percent) in (int, float) else None,
        }

    def _current_run(self, batch: Mapping[str, Any]) -> dict[str, Any] | None:
        for unit in reversed(batch["units"]):
            attempts = unit.get("attempts") or []
            if attempts:
                return self._run_of(unit["ppu_alias"], attempts[-1])
        return None

    def _view(self, batch: Mapping[str, Any]) -> dict[str, Any]:
        """The Batch as a reader sees it.

        A single-Site Batch also carries the fields the alias-scoped entry has
        always returned (``ppu_alias``, ``site_id``, a flat ``attempts``).
        Those are a projection of the same record, not a second shape of the
        truth: they are derived here and never stored or judged separately.
        """
        units = [{**unit, "attempts": [dict(a) for a in unit.get("attempts") or []],
                  "cycle": {**unit["cycle"], "remaining":
                            unit["cycle"]["planned"] - unit["cycle"]["settled"],
                            # Cumulative over every Cycle of this Site, not
                            # the current Cycle's list (Batch Statistics v1).
                            **unit_statistics(unit)},
                  "progress": self._unit_progress(unit)}
                 for unit in batch["units"]]
        cycles = {key: sum(unit["cycle"][key] for unit in units)
                  for key in ("planned", "settled", "pass", "fail", "retry_attempts",
                              "remaining", "attempts")}
        cycles["awaiting_continue"] = sum(
            unit["cycle"]["state"] == AWAITING_CONTINUE for unit in units)
        # A Site is fully completed when every planned Cycle settled.
        cycles["sites_completed"] = sum(
            unit["cycle"]["settled"] >= unit["cycle"]["planned"] for unit in units)
        attempts = [attempt for unit in units for attempt in unit["attempts"]]
        outcomes = [unit.get("outcome") for unit in units]
        view = {**batch, "units": units,
                # Historical records (before M2) carry no class: unknown.
                "ppu_class": batch.get("ppu_class") or PPU_CLASS_UNKNOWN,
                # The CURRENT Cycle's attempts of every Site (live detail);
                # settled Cycles are in the Cycle History (``/cycles``).
                "attempts": attempts,
                "current_run": self._current_run(batch),
                # Site final outcomes: one per Site, never a Cycle count.
                "counts": {"pass": outcomes.count("PASS"), "fail": outcomes.count("FAIL"),
                           "partial": outcomes.count("PARTIAL"),
                           "blocked": outcomes.count("BLOCKED"),
                           "unknown": outcomes.count("OUTCOME_UNKNOWN"),
                           "sites": len(units),
                           # Cumulative Job attempts of the whole Batch.
                           "attempts": cycles["attempts"]},
                # Cycle accounting (Manual Repeat). Same-IC Debug PASS Cycles
                # are Cycles, never distinct physical good units.
                "cycles": cycles,
                "auto_retry": "DISABLED"}
        if len(units) == 1:
            view["ppu_alias"] = units[0]["ppu_alias"]
            view["site_id"] = units[0]["site_id"]
        return view

    def _get(self, batch_id: str) -> dict[str, Any]:
        """A Batch is read by its own ID. It is owned by the Manager, not by
        a PPU, so there is no PPU to read it through (ADR 5.8)."""
        batch = self._batches.get(batch_id)
        if batch is None:
            raise ProgrammingError(404, "programming_batch_not_found",
                                   "programming batch was not found")
        return batch

    # --------------------------------------------------------------------- API
    def start_batch(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """The canonical Manager-owned entry: a Batch over a Target Set.

        A Batch carries a Manager-issued ``start_id`` (§5.1, §5.3). It is the
        sole idempotency token, and a Batch without one cannot be reconciled
        after a lost answer, so it is required.

        The alias-scoped compatibility entry retired in PR-C (§5.8): every
        consumer was migrated to this resource first, and the Manager keeps
        exactly one door into the engine rather than two sets of semantics.
        """
        from .shared_control import SharedControlError
        try:
            return self._start(body)
        except SharedControlError as exc:
            raise ProgrammingError(503, "manager_shared_control_failure", str(exc)) from exc

    def _start(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if (not isinstance(body, Mapping)
                or set(body) - PLAN_KEYS - {TARGET_KEY} - POLICY_KEYS - START_KEYS
                or len({"operations", "operation"} & set(body)) != 1
                or TARGET_KEY not in body):
            raise ProgrammingError(
                400, "invalid_request",
                "a batch requires icpn, targets, an operations list with its Programming "
                "Image, Bundle or erase range (or operation \"read\" with its range), and "
                "optional retry_limit / stop_policy")
        if "start_id" not in body:
            raise ProgrammingError(
                400, "invalid_request",
                "a Batch requires a Manager-issued start_id; obtain one first")
        targets = parse_targets(body)
        policy = parse_policy(body, site_count(targets))
        plan_body = {key: body[key] for key in body if key in PLAN_KEYS}
        start_id = body["start_id"]
        if "profile" in plan_body:
            # Resolve the selected revision ONCE: every Site, Cycle, Repeat and
            # Retry of this Batch runs this snapshot, whatever is saved later.
            plan_body["profile"] = self.workflow.profiles.freeze(
                plan_body["profile"], icpn=plan_body.get("icpn"),
                target_finalization=plan_body.get(
                    "target_finalization", "NO_RESET"))
        aliases = [target["ppu_alias"] for target in targets]
        # Validity first (§5.3), and all of it before any PPU is read. A Batch
        # whose specification is illegal is refused even when every PPU in it
        # happens to be unready, so an unusable Image can never be mistaken
        # for a legitimately BLOCKED Batch.
        self.workflow.validate_specification(plan_body)
        with self._lock:
            shared = self._shared_block()
            if shared is not None:
                raise ProgrammingError(503, "manager_shared_control_failure", shared)
            if (self._control_failure is not None or self.workflow._control_failure is not None
                    or self.workflow._journal_failure is not None):
                raise ProgrammingError(503, "manager_shared_control_failure",
                                       self._control_failure or self.workflow._control_failure
                                       or self.workflow._journal_failure)
            refusal = self.workflow.storage_refusal()
            if refusal is not None:
                raise ProgrammingError(507, "production_log_storage_unavailable", refusal)
            # An unknown or unauthorised Target refuses the WHOLE Batch and
            # leaves the start_id unconsumed, so the operator may correct the
            # request and resend the same token.
            for alias in aliases:
                self.workflow._require_commissioned(alias)
            # Built-in Mock PPU isolation (D3): a Batch is wholly Mock or wholly
            # not, by each PPU's enrollment-proven class. Refused before the
            # start is consumed and before any PPU is read or reserved.
            classes = {alias: self.workflow.ppu_class(alias) for alias in aliases}
            ppu_class = batch_ppu_class(classes)
            batch_id = secrets.token_hex(16)
            mock_settings_path = os.environ.get("PLASMA_MOCK_RUNTIME_PROFILE_PATH")
            mock_runtime = None
            if ppu_class == PPU_CLASS_MOCK and mock_settings_path:
                from plasma_web.mock_runtime_settings import MockRuntimeSettingsController
                try:
                    mock_runtime = MockRuntimeSettingsController(
                        mock_settings_path).execution_snapshot(batch_id)
                except Exception as exc:
                    raise ProgrammingError(503, "mock_runtime_settings_unavailable",
                                           "Mock runtime settings could not be read") from exc
            # The token is an idempotency guard, never an authority, and it is
            # not issued under a PPU: every Target's own authority was checked
            # on its own just above (§5.3, §5.8). No Target Set ordering can
            # therefore make a legal start illegal.
            self.workflow.require_batch_start(start_id)
            if any(batch["outcome"] is None
                   and {t["ppu_alias"] for t in batch["targets"]} & set(aliases)
                   for batch in self._batches.values()):
                raise ProgrammingError(409, "programming_batch_in_progress",
                                       "another programming batch is in progress on this PPU")
            # Accept and journal validity before any remote readiness I/O.
            # Bounded lanes independently resolve readiness into BLOCKED or
            # proceed through the same canonical plan/Start/Run lifecycle.
            units = [{"ppu_alias": target["ppu_alias"], "site_id": site,
                      "status": "NOT_RUN", "outcome": None, "reason": None,
                      "failure_domain": None, "attempts": [],
                      "cycle": new_cycle(policy["repeat"])}
                     for target in targets for site in target["site_ids"]]
            accepted_at = _now()
            batch = {
                "schema": BATCH_SCHEMA, "batch_id": batch_id,
                "start_id": start_id,
                "targets": [dict(target, site_ids=list(target["site_ids"]))
                            for target in targets],
                # The ordered E/P/V list, or None for the independent read Job.
                "operations": plan_body.get("operations"),
                "operation": plan_body.get("operation"),
                "source": _source_of(plan_body), "icpn": plan_body.get("icpn"),
                "target_finalization": plan_body.get("target_finalization", "NO_RESET"),
                # The frozen Profile revision and its snapshot, kept with the
                # Batch so History and Recovery never depend on the Store.
                "profile": plan_body.get("profile"),
                # mock | physical | unknown. A MOCK Batch's counts are never
                # production quantities (D4); a record without it predates M2.
                "ppu_class": ppu_class,
                "mock_runtime": mock_runtime,
                "policy": policy, "state": "running",
                "execution_status": "RUNNING", "outcome": None, "reason": None,
                "stop_requested": False, "failure_domain": None, "units": units,
                "time_sync": {},
                "journal_persisted": True,
                "created_at": accepted_at, "updated_at": accepted_at,
                "started_at": accepted_at, "finished_at": None,
            }
            # Admission is journalled first: from here on the start can
            # never reconcile as "not accepted". Partial admission has still
            # consumed it, so a BLOCKED Target needs a NEW start.
            self.workflow.consume_batch_start(
                start_id, batch["batch_id"], batch["targets"],
                batch["operation"] or PROGRAMMING)
            self._batches[batch["batch_id"]] = batch
            try:
                self._persist_locked()
            except BaseException:
                del self._batches[batch["batch_id"]]
                raise
        self.spawn(lambda: self._execute(batch, plan_body))
        return self.status_batch(batch["batch_id"])

    def _shared_block(self):
        from .shared_control import shared_control_reason
        return shared_control_reason(self.shared_control_gate)

    def _platform_block(self, alias: str) -> tuple[str, str] | None:
        """Whether this PPU may be mutated at all. PPU-scoped: one verdict
        covers every Site of that PPU, and asking it once per PPU is also
        what keeps a Batch from reading the same Platform state N times."""
        failure = next((blocks[alias] for blocks in self._reservation_blocks.values()
                        if alias in blocks), None)
        if failure is not None:
            return failure
        if self.platform_gate is None:
            return None
        try:
            return self.platform_gate(alias)
        except ProgrammingError as exc:
            return (SHARED_CONTROL_FAILURE if exc.code == "manager_shared_control_failure"
                    else TARGET_NOT_READY), exc.code.upper()
        except Exception as exc:  # noqa: BLE001 - an unjudgeable failure is shared
            return SHARED_CONTROL_FAILURE, f"GATE_NOT_EXECUTABLE_{type(exc).__name__}"

    def _site_block(self, alias: str, site: int, *,
                    evidence: dict[str, Any] | None = None) -> tuple[str, str] | None:
        """Whether THIS Site is released. Site-scoped: a verdict about one
        Site is never read as a verdict about another Site of the same PPU.
        ``evidence`` receives what a passing verdict was read from."""
        if evidence is not None:
            evidence.clear()
        with self._lock:
            for batch in self._batches.values():
                for unit in batch["units"]:
                    if unit["ppu_alias"] != alias or unit.get("outcome") != "OUTCOME_UNKNOWN":
                        continue
                    attempts = unit.get("attempts") or []
                    run = self._run_of(alias, attempts[-1] if attempts else None)
                    # An absent Run answer cannot clear a durable Batch unknown.
                    if run is None or not run.get("acknowledged"):
                        return TARGET_NOT_READY, "OUTCOME_UNKNOWN_UNRESOLVED"
            # This coordinator admits at most one active Batch per PPU.
            # Carry its exact owner across readiness I/O: a healthy peer may
            # acquire the lease while this Site's HTTP response is delayed.
            owner = next((batch["batch_id"] for batch in self._batches.values()
                          if batch["outcome"] is None and any(
                              t["ppu_alias"] == alias for t in batch["targets"])), None)
        try:
            return self.workflow.target_block(alias, site, execution_owner_id=owner,
                                              evidence=evidence)
        except ProgrammingError as exc:
            return (SHARED_CONTROL_FAILURE if exc.code == "manager_shared_control_failure"
                    else TARGET_NOT_READY), exc.code.upper()
        except Exception as exc:  # noqa: BLE001 - an unjudgeable failure is shared
            return SHARED_CONTROL_FAILURE, f"GATE_NOT_EXECUTABLE_{type(exc).__name__}"

    def _admission_block(self, alias: str, site: int, *,
                         evidence: dict[str, Any] | None = None) -> tuple[str, str] | None:
        """Both gates for ONE Site, as the executor asks them immediately
        before operating that Site.

        The Platform gate proves the PPU is safe to mutate at all; the Target
        gate proves this Site is released. Either one blocks this Target alone
        - unless what failed is the Manager's own shared control, which stops
        the Batch instead.

        An exception escaping either gate is NOT assumed to be local. Both
        classify every PPU-scoped failure themselves, so anything left is a
        failure of the machinery that was meant to judge, and the only safe
        reading of "I could not tell" is to stop submitting.
        """
        started = (self.monotonic()
                   if os.environ.get("PLASMA_M0_TIMING") == "1" else None)
        if evidence is not None:
            evidence.clear()
        try:
            platform = self._platform_block(alias)
            return platform if platform is not None else self._site_block(
                alias, site, evidence=evidence)
        finally:
            if started is not None:
                _m0_timing("manager_admission", ppu_alias=alias, site_id=site,
                           duration_ms=round((self.monotonic() - started) * 1000, 3))

    def reconcile_start(self, start_id: str) -> dict[str, Any]:
        """Read-only: what became of the Start that carried ``start_id``."""
        def find_batch(wanted: str) -> dict[str, Any] | None:
            with self._lock:
                for batch in self._batches.values():
                    if batch.get("start_id") == wanted:
                        return self._view(batch)
            return None
        return self.workflow.reconcile_start(start_id, find_batch)

    def status_batch(self, batch_id: str) -> dict[str, Any]:
        # One workflow-lock acquisition for every Site's progress, in the
        # established coordinator -> workflow order (not one wait per Site).
        with self._lock, self.workflow._lock:
            return {"ok": True, "batch": self._view(self._get(batch_id))}

    def request_stop_batch(self, batch_id: str,
                           body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Stop queuing. Never cancels, resets or releases anything on the PPU."""
        if body is not None and dict(body) != {"stop": STOP_TOKEN}:
            raise ProgrammingError(400, "invalid_request",
                                   f"stop requires stop={STOP_TOKEN}")
        with self._lock:
            batch = self._get(batch_id)
            if batch["outcome"] is None and not batch["stop_requested"]:
                batch["stop_requested"] = True
                batch["updated_at"] = _now()
                self._persist_locked()
            return {"ok": True, "batch": self._view(batch)}

    def continue_site(self, batch_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        """The operator's Continue for ONE paused Site lane (Manual Repeat).

        It is the existing Start action: it attests the IC was replaced (or a
        FAIL reviewed) and nothing else. It never rewrites a FAIL, UNKNOWN or
        SAFE_OFF result and never submits a Job itself - the lane does, after
        the same dispatch and admission gates as every other attempt.

        ``continue_seq`` is the pause the operator saw. Repeating an accepted
        one is answered idempotently and changes nothing; any other value is
        stale and refused, so a double click, a reloaded tab or an old tab can
        never dispatch a second Cycle.
        """
        if (not isinstance(body, Mapping) or not CONTINUE_KEYS <= set(body)
                or set(body) - CONTINUE_KEYS - {ACTOR_KEY}):
            raise ProgrammingError(400, "invalid_request",
                                   "continue requires ppu_alias, site_id and continue_seq")
        alias, site, seq = body["ppu_alias"], body["site_id"], body["continue_seq"]
        actor = body.get(ACTOR_KEY, "manager-api")
        if (type(alias) is not str or type(site) is not int or isinstance(site, bool)
                or type(seq) is not int or isinstance(seq, bool) or seq < 1
                or type(actor) is not str or not 0 < len(actor) <= 128
                or not actor.isprintable()):
            raise ProgrammingError(400, "invalid_request",
                                   "continue fields are invalid")
        with self._lock:
            batch = self._get(batch_id)
            unit = next((u for u in batch["units"]
                         if u["ppu_alias"] == alias and u["site_id"] == site), None)
            if unit is None:
                raise ProgrammingError(404, "programming_batch_site_not_found",
                                       "this Batch does not cover that PPU Site")
            cycle = unit["cycle"]
            if seq == cycle["continued_seq"]:
                # Already accepted: the same action, answered again.
                return {"ok": True, "duplicate": True, "batch": self._view(batch)}
            if (batch["outcome"] is not None or cycle["state"] != AWAITING_CONTINUE
                    or seq != cycle["continue_seq"]):
                raise ProgrammingError(409, "programming_continue_stale",
                                       "this Site is not waiting for that Continue; reload "
                                       "the Batch - nothing was started")
            if batch["stop_requested"]:
                raise ProgrammingError(409, "programming_batch_stopping",
                                       "Stop Queuing was requested; nothing was started")
            failure = (self._shared_block() or self._control_failure
                       or self.workflow._control_failure or self.workflow._journal_failure)
            if failure is not None:
                raise ProgrammingError(503, "manager_shared_control_failure", failure)
            refusal = self.workflow.storage_refusal()
            if refusal is not None:
                raise ProgrammingError(507, "production_log_storage_unavailable", refusal)
            last = cycle["last"] or {}
            event = {"type": "continue", "batch_id": batch_id, "ppu_alias": alias,
                     "site_id": site, "continue_seq": seq, "actor": actor, "at": _now(),
                     "wait_reason": cycle["wait_reason"],
                     "after_cycle_index": last.get("cycle_index"),
                     "after_cycle_id": last.get("cycle_id"),
                     "after_outcome": last.get("outcome")}
            # Intent is durable before the lane may act on it. A journal that
            # cannot take it refuses the Continue; nothing is started.
            previous = (cycle["continued_seq"], cycle["last_continue"])
            try:
                self._ledger_append_locked(batch_id, event)
                cycle.update(continued_seq=seq, last_continue=event)
                batch["updated_at"] = _now()
                self._persist_locked()
            except Exception as exc:  # noqa: BLE001 - reported as a refusal
                cycle["continued_seq"], cycle["last_continue"] = previous
                raise ProgrammingError(503, "manager_shared_control_failure",
                                       self._control_failure
                                       or f"BATCH_JOURNAL_{type(exc).__name__}") from exc
            return {"ok": True, "duplicate": False, "batch": self._view(batch)}

    def cycle_records(self, batch_id: str, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """Read-only Cycle History page: settled Cycles, blocked dispatches
        and Continue events of one Batch, in append order.

        ``offset`` is a cursor over the append-only segment: every record
        carries its ``seq`` and the answer ``next_offset``, so a reader that
        missed polls, reconnected or reloaded resumes at its cursor with no
        gap and no duplicate. A page is bounded (``limit`` <= 1000) and read
        by seek, never by re-reading the whole history. Records live exactly
        as long as their Batch (same retention), and survive a restart.
        """
        if not 0 <= offset or not 1 <= limit <= 1000:
            raise ProgrammingError(400, "invalid_request",
                                   "offset must be >= 0 and limit 1..1000")
        with self._lock:
            batch = self._batches.get(batch_id)
            retained = batch is not None and (self.production_log is None
                                              or self.production_log.has_ledger(batch_id))
        if not retained:
            # A pruned Batch (or one with no Cycle History yet) is read from
            # Production History - the same records, never a second copy.
            history = self._read_history(lambda r, _at: r.get("batch_id") == batch_id)
            if batch is None and not history:
                self._get(batch_id)  # preserve the existing missing-Batch error
            total = len(history)
            page = [(seq, record) for seq, record in enumerate(history)
                    if offset <= seq < offset + limit]
            batch = batch or {}
        else:
            total, page = self._ledger_page(batch_id, offset, limit)
        records = [{**record, "seq": seq} for seq, record in page if record is not None]
        return {"ok": True, "batch_id": batch_id,
                "ppu_class": batch.get("ppu_class") or PPU_CLASS_UNKNOWN,
                "total": total, "offset": offset,
                "next_offset": offset + len(page), "records": records}

    # ---------------------------------------------------------------- execution
    def _execute(self, batch: dict[str, Any], plan_body: Mapping[str, Any]) -> None:
        try:
            self._run_units(batch, plan_body)
        except _SharedControlFailure as exc:
            self._shared_failure(batch, str(exc))
        except Exception as exc:  # noqa: BLE001 - never retried, never a guessed result
            # The machinery that judges Targets failed, not a Target. One PPU
            # being unready is isolated; being unable to tell is not (§5.7).
            self._shared_failure(batch, f"BATCH_UNEXPECTED_{type(exc).__name__}")

    def _shared_failure(self, batch: dict[str, Any], reason: str) -> None:
        """The Manager's shared safety control failed, not a Target.

        Nothing further is submitted for ANY PPU and no retry is started.
        Evidence already earned is kept as it stands: a Site whose Job may
        have reached a PPU keeps ``OUTCOME_UNKNOWN`` and is never resent, and
        a Site that was provably never submitted is left unexecuted rather
        than guessed into a failure it did not have.
        """
        with self._lock:
            self._control_failure = reason
            with self.workflow._lock:
                self.workflow._control_failure = reason
            batch["failure_domain"] = SHARED_CONTROL_FAILURE
        for unit in batch["units"]:
            if unit["outcome"] is not None:
                continue
            attempts = unit.get("attempts") or []
            last = attempts[-1] if attempts else None
            run = self._run_of(unit["ppu_alias"], last)
            if run is not None:
                try:
                    while run.get("outcome") is None:
                        self.sleep(self.poll_interval_s)
                        run = self.workflow.run_status(unit["ppu_alias"], run["run_id"])["run"]
                except Exception:
                    run = None
            with self._lock:
                cycle = unit["cycle"]
                if cycle["state"] == AWAITING_CONTINUE:
                    outcome = None  # paused between Cycles: nothing in flight
                elif run is not None:
                    self._record_attempt(last, run)
                    outcome = run["outcome"]
                    if (run.get("reason") == "manager_shared_control_failure"
                            and not run.get("job_submission_count")):
                        outcome = None
                else:
                    possible = last is not None and last.get("state") not in ("planned", "finished")
                    outcome = "OUTCOME_UNKNOWN" if possible else None
                if outcome in ("PASS", "FAIL"):
                    try:
                        self._settle_cycle(batch, unit, outcome, run.get("reason"), run,
                                           persist=False)
                    except Exception:  # noqa: BLE001 - the final write reports it
                        cycle["ledger_incomplete"] = True
                    if cycle["settled"] < cycle["planned"]:
                        outcome = None
                elif outcome == "BLOCKED" and cycle["settled"]:
                    outcome = None
                outcome, _why = self._conclude(unit, outcome, None)
                cycle["state"] = "ENDED"
                unit.update(status=_unit_status(outcome, stopped=outcome is None),
                            outcome=outcome, reason=f"SHARED_CONTROL_FAILURE_{reason}",
                            failure_domain=SHARED_CONTROL_FAILURE)
        self._finish(batch, f"SHARED_CONTROL_FAILURE_{reason}")

    @staticmethod
    def _terminal_time(batch: Mapping[str, Any]) -> str | None:
        # Recovery terminalizes NOW, not at an imagined last Job completion.
        # A wall-clock correction must never produce a negative duration.
        if batch.get("finished_at") is not None:
            return batch["finished_at"]
        try:
            start = datetime.fromisoformat(batch["started_at"])
            if start.utcoffset() is None:
                return None
        except (KeyError, TypeError, ValueError):
            return None
        return max(datetime.now(timezone.utc), start).astimezone(timezone.utc).isoformat()

    def _finish(self, batch: dict[str, Any], reason: str | None) -> None:
        outcome = aggregate_outcome(batch["units"])
        changes = {
            "state": "finished", "outcome": outcome,
            "finished_at": self._terminal_time(batch),
            "execution_status": "STOPPED" if batch["stop_requested"] else "COMPLETED",
            "reason": batch_reason(batch["units"], outcome, reason),
        }
        try:
            self._update(batch, **changes)
            with self._lock:
                for unit in batch["units"]:
                    if unit.get("outcome") in {"OUTCOME_UNKNOWN", "BLOCKED"}:
                        self._archive_controller_record({
                            "type": "run_terminal", "batch_id": batch["batch_id"],
                            "ppu_alias": unit["ppu_alias"], "site_id": unit["site_id"],
                            "outcome": unit["outcome"], "reason": unit.get("reason"),
                            "attempts": unit.get("attempts", []),
                            "finished_at": changes["finished_at"]})
        except Exception:  # noqa: BLE001 - a failed journal is reported, not hidden
            self._control_failure = "BATCH_FINAL_JOURNAL_UNAVAILABLE"
            # The end of this Batch could not be recorded. Nothing further is
            # submitted either way, and the Batch says plainly that its final
            # state is not durable rather than implying it was stored. Its
            # Runs stay held: a restart closes the Batch from them.
            with self._lock:
                batch.update(changes, journal_persisted=False, updated_at=_now())
        else:
            self._release_attempt_runs(batch, None)

    def _release_attempt_runs(self, batch: Mapping[str, Any],
                              attempts: list[Mapping[str, Any]] | None) -> None:
        """Release lane-held Runs (all of this Batch when attempts is None).

        A failed run journal write is latched by the workflow itself and
        stops further dispatch; the Runs simply stay held.
        """
        run_ids = None if attempts is None else {
            a["run_id"] for a in attempts if a.get("run_id")}
        if run_ids is not None and not run_ids:
            return
        try:
            self.workflow.release_lane_runs(batch["batch_id"], run_ids=run_ids)
        except Exception:  # noqa: BLE001 - latched as RUN_JOURNAL_* by the workflow
            pass

    def _skip(self, batch: dict[str, Any], unit: dict[str, Any], status: str,
              reason: str, outcome: str | None = None, domain: str | None = None) -> None:
        with self._lock:
            unit.update(status=status, outcome=outcome, reason=reason,
                        failure_domain=domain)
            batch["updated_at"] = _now()
            self._persist_locked()

    def _dispatch_block(self, batch: Mapping[str, Any], alias: str) -> str | None:
        """Called with the journal lock at every new attempt boundary."""
        shared = self._shared_block()
        if shared is not None:
            self._control_failure = shared
        if self.workflow._control_failure is not None:
            self._control_failure = self.workflow._control_failure
        if self.workflow._journal_failure is not None:
            self._control_failure = self.workflow._journal_failure
        if self._control_failure is not None:
            with self.workflow._lock:
                self.workflow._control_failure = self._control_failure
            raise _SharedControlFailure(self._control_failure)
        if batch["stop_requested"]:
            return "STOP_REQUESTED_NOTHING_SUBMITTED"
        if self.workflow.storage_refusal() is not None:
            # Capacity protection: no new attempt starts on a log that may
            # not hold its evidence. Nothing was submitted.
            return "PRODUCTION_LOG_STORAGE_LOW_NOTHING_SUBMITTED"
        reservation_failure = self._reservation_blocks.get(batch["batch_id"], {}).get(alias)
        if reservation_failure is not None:
            return reservation_failure[1]
        for unit in batch["units"]:
            if unit["ppu_alias"] == alias and unit.get("outcome") == "OUTCOME_UNKNOWN":
                return f"PPU_LATCHED_{unit.get('reason') or 'OUTCOME_UNKNOWN'}"
        stop = batch["policy"]["stop_policy"]
        if (stop["kind"] == "failed_sites" and
                sum(map(_site_failed, batch["units"])) >= stop["threshold"]):
            return "STOP_POLICY_FAILED_SITES_THRESHOLD_REACHED"
        return None

    def _run_units(self, batch: dict[str, Any], plan_body: Mapping[str, Any]) -> None:
        """One bounded host worker per admitted lane, using the canonical workflow.

        Target Set limits bound host scheduling, not qualified hardware capacity.
        No remote readiness/Plan/Start call holds another lane's worker.
        """
        def step(unit, lane):
            try:
                next(lane)
                return False
            except StopIteration as done:
                outcome, reason = done.value
                with self._lock:
                    if self._control_failure is not None or self.workflow._control_failure is not None:
                        raise _SharedControlFailure(self._control_failure or self.workflow._control_failure)
                    unit.update(status=_unit_status(outcome, stopped=outcome is None),
                                outcome=outcome, reason=reason)
                    unit["cycle"]["state"] = "ENDED"
                    if outcome == "BLOCKED" and unit["failure_domain"] is None:
                        unit["failure_domain"] = TARGET_NOT_READY
                    elif outcome == "OUTCOME_UNKNOWN":
                        unit["failure_domain"] = TARGET_TRANSACTION_UNKNOWN
                    batch["updated_at"] = _now()
                    self._persist_locked()
                return True

        def latch(exc):
            reason = (str(exc) if isinstance(exc, _SharedControlFailure)
                      else f"BATCH_UNEXPECTED_{type(exc).__name__}")
            with self._lock:
                self._control_failure = self._control_failure or reason
                with self.workflow._lock:
                    self.workflow._control_failure = self._control_failure
                return self._control_failure

        def advance(unit, lane):
            try:
                return step(unit, lane)
            except Exception as exc:
                # Includes terminal journal failures, not just generator errors.
                raise _SharedControlFailure(latch(exc)) from exc

        _m0_timing("manager_batch_execution", batch_id=batch["batch_id"],
                   repeat=batch["policy"]["repeat"], site_count=len(batch["units"]))
        # Share only the initial PPU-wide Platform verdict. Site readiness
        # remains independent; no remote call runs under the Journal lock.
        platforms = {}
        time_syncs: dict[str, Future] = {}
        lanes = []
        # Batch-once immutable preparation (WO-2 F2 M2), shared by every lane
        # of this Batch run and by none other. It carries no PPU state.
        preparation = BatchPreparation(mock=batch.get("ppu_class") == PPU_CLASS_MOCK)
        owner_id = batch["batch_id"]
        blocks: dict[str, tuple[str, str]] = {}
        self._reservation_blocks[owner_id] = blocks
        prepared = self.workflow._prepared_for(preparation, {**plan_body, "site_id": 1})
        resource_sha = prepared.resources[1]
        reserved: list[str] = []

        def refuse(alias: str, exc: Exception) -> None:
            """A PPU-local refusal blocks that PPU; anything else is shared."""
            if hasattr(exc, "failure_domain") and hasattr(exc, "reason"):
                blocks[alias] = (exc.failure_domain, exc.reason)
            elif isinstance(exc, ProgrammingError):
                blocks[alias] = (TARGET_NOT_READY, exc.code.upper())
            elif isinstance(exc, (BootstrapManagerError, PPUHTTPError,
                                  TimeoutError, ConnectionError)):
                blocks[alias] = (TARGET_STATE_UNAVAILABLE,
                                 f"PPU_STATE_UNREADABLE_{type(exc).__name__}")
            else:
                for held_alias in reserved:
                    try:
                        self.workflow.end_batch_resource(held_alias, owner_id)
                    except Exception:
                        pass
                self._reservation_blocks.pop(owner_id, None)
                raise _SharedControlFailure(
                    f"SITE_AUTHORITY_UNJUDGEABLE_{type(exc).__name__}") from exc

        observed: dict[str, tuple | None] = {}
        # U1: every PPU's Resources are made Active (or found Active) BEFORE
        # any Reservation, so no Reservation waits on another PPU's B3.
        for target in batch["targets"]:
            alias = target["ppu_alias"]
            if self.workflow._unknown_latched(alias) is not None:
                blocks[alias] = (TARGET_NOT_READY, "OUTCOME_UNKNOWN_UNRESOLVED")
                continue
            if batch["stop_requested"]:
                # Stop queuing: start no Platform mutation. The lanes report
                # the stop exactly as they always have.
                continue
            steps: list[dict[str, Any]] = []

            def record_step(name: str, result: str, _steps=steps, **detail: Any) -> None:
                _steps.append({"step": name, "result": result, "at": _now(), **detail})

            try:
                observed[alias] = self.workflow.activate_batch_resource(
                    alias, prepared, target["site_ids"][0], step=record_step,
                    platform_block=lambda alias=alias: self._platform_block(alias))
            except Exception as exc:
                refuse(alias, exc)
            finally:
                if steps:   # B1 was reached: keep its evidence whatever followed
                    done = alias in observed
                    with self._lock:
                        batch.setdefault("resource_activation", {})[alias] = {
                            "steps": steps, "fpga_load": False,
                            "result": "PASS" if done else "BLOCKED",
                            "reason": None if done else blocks.get(
                                alias, (None, "SHARED_CONTROL_FAILURE"))[1]}
                        batch["updated_at"] = _now()
                        self._persist_locked()
        for target in batch["targets"]:
            alias = target["ppu_alias"]
            if alias in blocks:
                continue
            try:
                self.workflow.begin_batch_resource(alias, owner_id, resource_sha,
                                                   target["site_ids"][0],
                                                   observed=observed.get(alias),
                                                   dispatch_sites=len(target["site_ids"]))
                reserved.append(alias)
            except Exception as exc:
                refuse(alias, exc)
        for unit in batch["units"]:
            if unit["outcome"] is not None:
                continue
            alias = unit["ppu_alias"]
            leader = alias not in platforms
            future = platforms.setdefault(alias, Future())
            sync_future = time_syncs.setdefault(alias, Future())
            lanes.append((unit, self._run_lane(
                batch, unit, plan_body, future, leader, preparation, sync_future)))
        failure = None
        if lanes:
            with ThreadPoolExecutor(max_workers=len(lanes),
                                    thread_name_prefix="plasma-batch-lane") as pool:
                try:
                    pending = {pool.submit(advance, *lane): lane for lane in lanes}
                    next_renew = time.monotonic() + 30
                    while pending:
                        ready, _ = wait(pending, timeout=max(0, next_renew - time.monotonic()),
                                        return_when=FIRST_COMPLETED)
                        if time.monotonic() >= next_renew:
                            for alias in reserved:
                                if alias not in blocks:
                                    try:
                                        self.workflow.renew_batch_resource(alias, owner_id)
                                    except Exception:
                                        blocks[alias] = (TARGET_NOT_READY, "RESOURCE_RESERVATION_LOST")
                            next_renew = time.monotonic() + 30
                        for future in ready:
                            lane = pending.pop(future)
                            try:
                                finished = future.result()
                            except _SharedControlFailure as exc:
                                failure = str(exc)
                                continue
                            if not finished and failure is None:
                                pending[pool.submit(advance, *lane)] = lane
                        if pending:
                            self.sleep(self.poll_interval_s)
                except Exception as exc:
                    # Publish scheduler failures before pool shutdown waits on
                    # slow remote calls; they cannot admit further dispatches.
                    raise _SharedControlFailure(latch(exc)) from exc
        for alias in reserved:
            # The PPU decides: it releases only with its own SAFE_OFF proof
            # for every reserved Job and otherwise isolates the PPU as
            # RECOVERY_REQUIRED (also when this request is lost and the TTL
            # ends). The Manager never claims a release it did not receive.
            try:
                self.workflow.end_batch_resource(alias, owner_id)
            except Exception:
                pass
        self._reservation_blocks.pop(owner_id, None)
        if failure is not None:
            raise _SharedControlFailure(failure)
        self._finish(batch, None)

    def _run_lane(self, batch: dict[str, Any], unit: dict[str, Any],
                  plan_body: Mapping[str, Any], platform: Future,
                  platform_leader: bool,
                  preparation: BatchPreparation | None = None,
                  time_sync: Future | None = None) -> Generator[
                      None, None, tuple[str | None, str | None]]:
        """Every Cycle of ONE Site lane. Returns that Site's outcome and reason.

        Each Cycle runs the existing attempt loop (fresh plan, run and Job
        per attempt). Between Cycles the lane either waits for the operator's
        Continue or, for a same-IC Debug PASS, proceeds by itself - always
        through the same dispatch and admission gates, never around them.
        """
        alias, cycle, policy = unit["ppu_alias"], unit["cycle"], batch["policy"]
        if time_sync is not None:
            if platform_leader:
                try:
                    session = self.workflow._batch_session(alias, batch["batch_id"])
                    if session is None:
                        observation = {"ppu_id": None, "status": "SKIPPED_BUSY",
                                       "source": None, "service": None,
                                       "before_offset_ms": None, "after_offset_ms": None,
                                       "uncertainty_ms": None, "elapsed_ms": 0.0,
                                       "adjustment_performed": False,
                                       "warning_code": "NO_BATCH_RESERVATION",
                                       "observed_at_utc": _now()}
                    else:
                        observation = self.workflow.pre_start_time_sync(
                            alias, batch["batch_id"], session["reservation"]["ppu_id"])
                    with self._lock:
                        batch.setdefault("time_sync", {})[alias] = observation
                        batch["updated_at"] = _now()
                        self._persist_locked()
                except BaseException as exc:
                    time_sync.set_exception(exc)
                    raise
                else:
                    time_sync.set_result(observation)
            else:
                # The PPU-wide observation precedes every first Job. A warning
                # never changes a Site's Programming Admission or outcome.
                time_sync.result()
        first = True
        while True:
            outcome, reason = yield from self._run_cycle(
                batch, unit, plan_body, platform, platform_leader, first, preparation)
            first = False
            if outcome in ("PASS", "FAIL"):
                attempts = unit.get("attempts") or []
                run = self._run_of(alias, attempts[-1]) if attempts else None
                self._settle_cycle(batch, unit, outcome, reason, run)
                # Cycle ledger + Controller archive are durable: the lane has
                # consumed these Runs, so ordinary retention may prune them.
                self._release_attempt_runs(batch, unit.get("attempts") or [])
                if cycle["settled"] >= cycle["planned"]:
                    return self._conclude(unit, None, reason)
                released, why = terminal_evidence(run)
                if not released:
                    # Counted, but the Site is never released without a
                    # trusted terminal state and verified SAFE_OFF.
                    return self._conclude(unit, None, f"CYCLE_NOT_RELEASED_{why}")
                if outcome == "PASS" and not policy["replace_ic_before_next_cycle"]:
                    stopped = None   # same-IC Debug: the next Cycle needs no operator
                else:
                    stopped = yield from self._await_continue(
                        batch, unit, "REPLACE_IC" if outcome == "PASS" else "FAIL_REVIEW")
                if stopped is not None:
                    return self._conclude(unit, None, stopped)
                self._begin_next_cycle(batch, unit)
                continue
            denied = outcome == "BLOCKED" and reason == SITE_DENIED_BEFORE_HARDWARE
            if outcome == "BLOCKED" and (cycle["settled"] or denied):
                # The next Cycle was not submitted, or its Job was refused
                # before any hardware access. It is neither failed nor
                # settled: it waits, with its reason, for the operator. Continue
                # runs this Cycle again through every admission gate with a
                # new plan, Run and Job (never a resend), this Site only.
                attempts = unit.get("attempts") or []
                last = self._run_of(alias, attempts[-1]) if denied and attempts else None
                self._record_blocked_dispatch(batch, unit, reason, last)
                stopped = yield from self._await_continue(
                    batch, unit, reason if denied else f"NEXT_CYCLE_{reason}")
                if stopped is not None:
                    return self._conclude(unit, None, stopped)
                continue
            return self._conclude(unit, outcome, reason)

    def _await_continue(self, batch: dict[str, Any], unit: dict[str, Any],
                        why: str) -> Generator[None, None, str | None]:
        """Pause this lane only. None: continued; else why the session ended."""
        alias, cycle = unit["ppu_alias"], unit["cycle"]
        with self._lock:
            cycle.update(state=AWAITING_CONTINUE, wait_reason=why,
                         continue_seq=cycle["continue_seq"] + 1)
            unit["status"] = AWAITING_CONTINUE
            batch["updated_at"] = _now()
            self._persist_locked()
        while True:
            with self._lock:
                block = self._dispatch_block(batch, alias)
                if block is None and cycle["continued_seq"] == cycle["continue_seq"]:
                    cycle.update(state="ACTIVE", wait_reason=None)
                    unit["status"] = "RUNNING"
                    batch["updated_at"] = _now()
                    self._persist_locked()
                    return None
            if block is not None:
                return block
            yield

    def _begin_next_cycle(self, batch: dict[str, Any], unit: dict[str, Any]) -> None:
        with self._lock:
            cycle = unit["cycle"]
            cycle.update(index=cycle["index"] + 1, cycle_id=secrets.token_hex(16))
            # The previous Cycle's attempts live in its segment record; the
            # counter moves with them in the same journal write.
            cycle["attempts_archived"] = (cycle.get("attempts_archived", 0)
                                          + len(unit.get("attempts") or []))
            unit["attempts"] = []
            batch["updated_at"] = _now()
            self._persist_locked()

    def _record_blocked_dispatch(self, batch: dict[str, Any], unit: dict[str, Any],
                                 reason: str | None,
                                 run: Mapping[str, Any] | None = None) -> None:
        with self._lock:
            attempts = unit.get("attempts") or []
            consumed = list(attempts)
            if attempts:
                self._ledger_append_locked(batch["batch_id"], {
                    "type": "blocked_dispatch", "batch_id": batch["batch_id"],
                    "ppu_alias": unit["ppu_alias"], "site_id": unit["site_id"],
                    "cycle_index": unit["cycle"]["index"], "cycle_id": unit["cycle"]["cycle_id"],
                    "reason": reason, "attempts": [dict(a) for a in attempts],
                    # The refused Job's evidence (SITE_DENIED_BEFORE_HARDWARE).
                    **({"receipt": _receipt_summary(run)} if run is not None else {}),
                    "at": _now()})
            unit["cycle"]["attempts_archived"] = (
                unit["cycle"].get("attempts_archived", 0) + len(attempts))
            unit["attempts"] = []
            batch["updated_at"] = _now()
            self._persist_locked()
        self._release_attempt_runs(batch, consumed)

    def _run_cycle(self, batch: dict[str, Any], unit: dict[str, Any],
                   plan_body: Mapping[str, Any], platform: Future,
                   platform_leader: bool, first: bool,
                   preparation: BatchPreparation | None = None) -> Generator[
                       None, None, tuple[str | None, str | None]]:
        """Every attempt of ONE Cycle of one Site. Returns its outcome and reason."""
        alias, site, policy = unit["ppu_alias"], unit["site_id"], batch["policy"]
        site_body = {**plan_body, "site_id": site}
        plan: Mapping[str, Any] | None = None
        # The Site verdict below was read by this lane with no yield since.
        # Re-reading it immediately would ask the PPU the same question twice
        # (Asset Set + Site readiness); the Platform gate is still re-read, and
        # every later pass (after any yield, retry or planning gap) re-reads both.
        site_verdict_fresh = first
        release_deadline: float | None = None
        # What this lane's last passing Site verdict was read from. Handed
        # once to the plan made right after it, never to a later one.
        evidence: dict[str, Any] = {}
        if first:
            initial_started = (self.monotonic()
                               if os.environ.get("PLASMA_M0_TIMING") == "1" else None)
            try:
                if platform_leader:
                    platform.set_result(self._platform_block(alias))
                verdict = platform.result()
                with self._lock:
                    self._dispatch_block(batch, alias)
                if verdict is None:
                    verdict = self._site_block(alias, site, evidence=evidence)
                if verdict is not None:
                    domain, reason = verdict
                    if domain == SHARED_CONTROL_FAILURE:
                        raise _SharedControlFailure(reason)
                    with self._lock:
                        unit["failure_domain"] = domain
                    return "BLOCKED", f"ADMISSION_{reason}"
            finally:
                if initial_started is not None:
                    _m0_timing("manager_initial_admission",
                               batch_id=batch["batch_id"], cycle_id=unit["cycle"]["cycle_id"],
                               ppu_alias=alias, site_id=site, attempt=1,
                               platform_leader=platform_leader,
                               duration_ms=round((self.monotonic() - initial_started) * 1000, 3))
        for number in range(1, policy["retry_limit"] + 2):
            # Recheck after every yield, including the planning/Start gap.
            while True:
                with self._lock:
                    block = self._dispatch_block(batch, alias)
                if block is not None:
                    return ("FAIL" if number > 1 else None), block
                admission_started = (self.monotonic()
                                     if os.environ.get("PLASMA_M0_TIMING") == "1" else None)
                try:
                    if site_verdict_fresh:
                        site_verdict_fresh = False
                        verdict = self._platform_block(alias)
                    else:
                        verdict = self._admission_block(alias, site, evidence=evidence)
                finally:
                    if admission_started is not None:
                        _m0_timing("manager_cycle_admission",
                                   batch_id=batch["batch_id"], cycle_id=unit["cycle"]["cycle_id"],
                                   ppu_alias=alias, site_id=site, attempt=number,
                                   duration_ms=round((self.monotonic() - admission_started) * 1000, 3))
                if verdict is None:
                    break
                domain, reason = verdict
                if domain == SHARED_CONTROL_FAILURE:
                    raise _SharedControlFailure(reason)
                # A later Cycle may find the PPU still releasing the Site it
                # just finished. Bounded re-check of the same gates, then the
                # normal BLOCKED pause: never a submission without release.
                if not first and number == 1 and reason in RELEASE_PENDING_REASONS:
                    now = self.monotonic()
                    if release_deadline is None:
                        release_deadline = now + self.release_wait_s
                    if now < release_deadline:
                        recheck = min(release_deadline, now + RELEASE_RECHECK_S)
                        while self.monotonic() < recheck:
                            yield
                        continue
                # An exclusive activation must finish before peer planning.
                # It is a wait, never a fabricated blocked Site or a reload.
                if reason == "RUN_IN_PROGRESS" and any(
                        u is not unit and u["ppu_alias"] == alias
                        and u["status"] == "RUNNING" and u["outcome"] is None
                        for u in batch["units"]):
                    yield
                    continue
                with self._lock:
                    unit["failure_domain"] = domain
                return ("FAIL" if number > 1 else "BLOCKED"), f"EXECUTION_{reason}"
            if plan is None:
                plan_started = (self.monotonic()
                                if os.environ.get("PLASMA_M0_TIMING") == "1" else None)
                try:
                    plan = self.workflow.plan(alias, site_body, preparation=preparation,
                                              evidence=evidence or None)["plan"]
                except ProgrammingError as exc:
                    if number == 1:
                        # Nothing was submitted for this Site: provably BLOCKED.
                        return "BLOCKED", exc.code
                    # The earlier FAIL stands; the retry could not be planned.
                    return "FAIL", f"RETRY_PLAN_REFUSED_{exc.code}"
                finally:
                    evidence.clear()
                    if plan_started is not None:
                        _m0_timing("manager_plan", batch_id=batch["batch_id"],
                                   cycle_id=unit["cycle"]["cycle_id"],
                                   ppu_alias=alias, site_id=site, attempt=number,
                                   duration_ms=round((self.monotonic() - plan_started) * 1000, 3))
            cycle = unit["cycle"]
            attempt = {"attempt": number, "cycle_index": cycle["index"],
                       "cycle_id": cycle["cycle_id"],
                       "job_key": {"batch_id": batch["batch_id"], "ppu_alias": alias,
                                   "site_id": site, "cycle": cycle["index"],
                                   "attempt": number},
                       "plan_id": plan["plan_id"], "run_id": None,
                       "job_binding_sha256": plan["job_binding_sha256"], "job_id": None,
                       "state": "planned", "outcome": None, "reason": None,
                       "safe_off": None, "retry": None,
                       "started_at": _now(), "finished_at": None}
            with self._lock:
                block = self._dispatch_block(batch, alias)
                if block is not None:
                    return ("FAIL" if number > 1 else None), block
                # Once this durable boundary is crossed, a crash must never
                # treat a missing Run answer as proof that Start was unsent.
                attempt["state"] = "starting"
                unit["attempts"].append(attempt)
                unit["status"] = "RUNNING"
                batch["updated_at"] = _now()
                # Journalled BEFORE the single start of this attempt.
                self._persist_locked()
            try:
                with self._lock:
                    block = self._dispatch_block(batch, alias)
                    if block is not None:
                        attempt.update(state="finished", outcome="BLOCKED", reason=block)
                        self._persist_locked()
                        return ("FAIL" if number > 1 else None), block
                # starting is a durable dispatch reservation. StopQueuing
                # forbids subsequent reservations, never cancels committed work.
                # Release the Journal lock before Start/spawn/remote I/O.
                mock_kwargs = {}
                if batch.get("mock_runtime"):
                    mock_kwargs["mock_runtime"] = {
                        **batch["mock_runtime"], "facility_id": "standalone-mock",
                        "ppu_id": plan["job_binding"]["ppu_id"], "site_id": site,
                        "round_index": cycle["index"] * 1000 + number,
                    }
                started = self.workflow.start(
                    alias, {"plan_id": plan["plan_id"], "confirm": "PROGRAM"},
                    execution_owner_id=batch["batch_id"], **mock_kwargs)["run"]
            except ProgrammingError as exc:
                if exc.code == "manager_shared_control_failure":
                    with self._lock:
                        attempt.update(state="finished", reason=exc.code, finished_at=_now())
                    raise _SharedControlFailure(exc.code) from exc
                with self._lock:
                    attempt.update(state="finished", outcome="BLOCKED", reason=exc.code,
                                   finished_at=_now())
                if number == 1:
                    return "BLOCKED", exc.code
                return "FAIL", f"RETRY_START_REFUSED_{exc.code}"
            with self._lock:
                attempt.update(run_id=started["run_id"], state="running")
                batch["updated_at"] = _now()
                self._persist_locked()
            run = started
            while run.get("outcome") is None:
                yield
                run = self.workflow.run_status(alias, started["run_id"])["run"]
            with self._lock:
                self._record_attempt(attempt, run)
                self._persist_locked()
            outcome = run["outcome"]
            if outcome == "BLOCKED" and number > 1:
                # A Retry the Site Worker refused before any hardware access:
                # the earlier definite FAIL of this Cycle stands (never erased
                # by a pause); the refused Retry touched nothing.
                return "FAIL", f"RETRY_{run.get('reason')}"
            if outcome != "FAIL":
                # PASS ends this Site; OUTCOME_UNKNOWN and BLOCKED are never retried.
                return outcome, run.get("reason")
            eligible, why = retry_eligibility(run)
            decision = {"eligible": eligible, "reason": why, "decision": "NO_RETRY"}
            final_reason = run.get("reason")
            if number > policy["retry_limit"]:
                # No attempt is left: the FAIL stands with its own reason.
                final = "RETRY_LIMIT_EXHAUSTED" if policy["retry_limit"] else None
            elif not eligible:
                final = f"RETRY_NOT_ELIGIBLE_{why}"
            elif self._stop_policy_reached(batch, unit):
                final = "STOP_POLICY_FAILED_SITES_THRESHOLD_REACHED"
            elif batch["stop_requested"]:
                final = "STOP_REQUESTED_NO_FURTHER_ATTEMPT"
            else:
                blocked = self.workflow.retry_block(alias, site)
                if blocked is not None:
                    decision.update(eligible=False, reason=f"PPU_NOT_RELEASED_{blocked}")
                    final = f"RETRY_NOT_ELIGIBLE_PPU_NOT_RELEASED_{blocked}"
                else:
                    decision["decision"] = "RETRY"
                    final = None
            with self._lock:
                attempt["retry"] = decision
                self._persist_locked()
            if decision["decision"] != "RETRY":
                return "FAIL", final or final_reason
            plan = None  # a retry always gets a new plan, run and Job
        return "FAIL", final_reason

    def _stop_policy_reached(self, batch: Mapping[str, Any], unit: Mapping[str, Any]) -> bool:
        stop = batch["policy"]["stop_policy"]
        if stop["kind"] != "failed_sites":
            return False
        failed = sum(1 for other in batch["units"] if other is not unit and _site_failed(other))
        # The Site being judged has not been recorded yet; it is the one that
        # just failed, so it counts here (once, however many Cycles failed).
        return failed + 1 >= stop["threshold"]
