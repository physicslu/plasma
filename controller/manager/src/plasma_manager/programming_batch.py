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
  the workflow until an operator reconciles and acknowledges it. The
  acknowledgement is recorded on the Batch, which closes once every unknown
  Site has one; its outcome stays ``OUTCOME_UNKNOWN``.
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

import hashlib
import os
import re
import secrets
import threading
import time
from collections import deque
from contextlib import contextmanager
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Generator, Mapping

from .programming import (
    MAX_SITES_PER_BATCH, SHARED_CONTROL_FAILURE,
    TARGET_NOT_READY, TARGET_STATE_UNAVAILABLE,
    TARGET_TRANSACTION_UNKNOWN, BatchPreparation, BundleProgrammingWorkflow, JOB_TERMINAL,
    IMAGE_REFUSALS, PROGRAMMING, SITE_DENIED_BEFORE_HARDWARE, ProgrammingError, _Run, _m0_timing, unknown_blocks,
)
from .bootstrap import (PPU_CLASS_MOCK, PPU_CLASS_PHYSICAL, PPU_CLASS_UNKNOWN,
                        BootstrapManagerError)
from . import production_log, work_orders
from .client import PPUHTTPError, PPUTransportError
from .customer_routes import QUALIFICATION, CustomerRouteError, is_customer, parse_frozen
from .programming_projects import MAX_RETRY_LIMIT, SELECT_KEYS
from .machine_auth import ACTOR_PREFIX, Machine, owned

BATCH_SCHEMA = "plasma.manager.programming-batch.v2"
#: Manual Repeat: Cycles per selected Site in one Manual Session (WP-02).
MAX_REPEAT = 10000
#: Seconds between renewals of a held Reservation, and after a lost answer.
RENEW_EVERY_S, RENEW_AGAIN_S = 30, 5
#: PPUs of one Batch that make their Resources Active at the same time.
MAX_PREPARING_PPUS = 8
RELEASE_NOT_CONFIRMED = "RESOURCE_RELEASE_NOT_CONFIRMED"
#: After a settled Cycle the PPU may not show THIS Site released yet. The
#: next Cycle re-reads the same gates for at most this long before it pauses
#: for the operator. Only re-checks: no gate is skipped or relaxed meanwhile.
RELEASE_WAIT_S = 60.0
RELEASE_RECHECK_S = 0.5
# A lane that only waits for its operator looks at the log storage this often.
WAIT_STORAGE_CHECK_S = 1.0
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
                       "target_finalization", "profile",
                       # Which Route programs the IC; absent: the official one.
                       "route_id",
                       # The one plan of dropped HEX bytes the operator accepted.
                       "truncation_approval",
                       # The time of every Job of this Batch; absent: the default.
                       "job_timeout_s"})
#: Optional: the content of the customer Route the operator confirmed.
ROUTE_SHA_KEY = "route_sha256"
TARGET_KEY = "targets"
POLICY_KEYS = frozenset({"retry_limit", "stop_policy", "repeat", "replace_ic_before_next_cycle"})
START_KEYS = frozenset({"start_id"})
#: Optional: the Work Order this Batch works for (AF-02).
ORDER_KEY = "work_order"
ORDER_KEYS = {"work_order_id", "revision", "load_seq"}
MAX_ENDED_ORDERS_RETAINED = 256
#: A Site lane of a Handler session between two Cycles.
AWAITING_HANDLER = "AWAITING_HANDLER"
NO_ELECTRICAL_PROOF = ("PLASMA has no evidence that a socket is without power (AF-06); "
                       "Handler orders run on Mock PPUs only")
#: The permission to unload rests on a PPU read that is never older than this;
#: it is read again this often. Its age only ever ends the permission.
RELEASE_FRESH_S = 3.0
RELEASE_READ_S = 1.0
CONTINUE_KEYS = frozenset({"ppu_alias", "site_id", "continue_seq"})
#: Set by the authenticating front (the Control Station BFF), never by a browser.
ACTOR_KEY = "actor"
#: A Site lane waiting for the operator's Continue (replace IC / review FAIL).
AWAITING_CONTINUE = "AWAITING_CONTINUE"


#: A Site unit's state fields, logged with every unit event.
UNIT_STATE = ("status", "outcome", "reason", "failure_domain")
#: Batch head fields fixed at admission: logged once, in BATCH.ACCEPTED.
BATCH_FIXED = frozenset({"schema", "batch_id", "start_id", "targets", "operations",
                         "operation", "source", "icpn", "target_finalization", "profile",
                         "ppu_class", "mock_runtime", "policy", "created_at", "started_at",
                         "units", "submitted_by", "work_order", "customer_route",
                         "project", "quick_programming", "job_timeout_s",
                         "truncation_approval"})
#: Events that carry a Batch's Cycle History record.
CYCLE_EVENTS = ("CYCLE.SETTLED", "BATCH.CONTINUE", "BATCH.BLOCKED_DISPATCH")
#: Events that carry a Production History record.
HISTORY_EVENTS = CYCLE_EVENTS + ("SITE.TERMINAL",)


def _severity(outcome: Any) -> str:
    if outcome == "OUTCOME_UNKNOWN":
        return "ERROR"
    if outcome in ("FAIL", "BLOCKED", "PARTIAL"):
        return "WARN"
    return "INFO"


def _words(*parts: Any) -> str:
    """A summary from its present parts (no "None" in a Console line)."""
    return " ".join(str(part) for part in parts
                    if part is not None and part is not False and part != "")


def _policy_detail(batch: Mapping[str, Any]) -> str:
    policy = batch.get("policy") or {}
    stop = policy.get("stop_policy") or {}
    return _words(batch.get("operation"), batch.get("icpn") and f"ICPN {batch['icpn']}",
                  f"REPEAT {policy.get('repeat', 1)}", f"RETRY {policy.get('retry_limit', 0)}",
                  "STOP never" if stop.get("kind", "never") == "never"
                  else f"STOP after {stop.get('threshold')} failed Sites")


def _site_detail(unit: Mapping[str, Any]) -> str:
    """SITE.ENDED summary: the Site's final result and its Cycle totals."""
    cycle = unit.get("cycle") or {}
    # Also the attempts a refused or earlier Cycle moved to the history (#2030).
    attempts = cycle.get("attempts_archived", 0) + len(unit.get("attempts") or [])
    return _words(unit.get("outcome"), unit.get("reason"), unit.get("failure_domain"),
                  (cycle.get("planned") or 1) > 1 and
                  f"CYCLES PASS {cycle.get('pass', 0)} FAIL {cycle.get('fail', 0)} "
                  f"SETTLED {cycle.get('settled', 0)}/{cycle.get('planned')}",
                  f"ATTEMPTS {attempts}")


def _stop_reason(reason: str | None, refused: str | None) -> str | None:
    """A Site whose last Job was sent and ``refused`` with that reason, so that
    its IC was not touched, never ends with "nothing submitted" (#2030, #1918)."""
    if refused is not None and reason is not None:
        return reason.replace("NOTHING_SUBMITTED", f"AFTER_{refused}")
    return reason


def unreleased_ppus(batch: Mapping[str, Any]) -> list[str]:
    """PPUs whose Batch Resource Reservation release was not confirmed.

    Never part of the outcome: Jobs keep the result their Receipts prove, and
    the Batch says separately that its transaction did not close.
    """
    return [alias for alias, entry in (batch.get("resource_release") or {}).items()
            if entry["result"] != "RELEASED"]


def _batch_detail(batch: Mapping[str, Any]) -> str:
    """BATCH.FINISHED summary: the Batch result and its Site totals."""
    outcomes = [unit.get("outcome") for unit in batch.get("units") or []]
    return _words(batch.get("outcome"),
                  batch.get("outcome") == "PASS" and (note := _batch_image(batch).get("result_note"))
                  and f"— {note}",
                  batch.get("reason"), f"SITES {len(outcomes)}",
                  *(f"{name} {outcomes.count(name)}" for name in
                    ("PASS", "FAIL", "PARTIAL", "BLOCKED", "OUTCOME_UNKNOWN")
                    if outcomes.count(name)),
                  *(f"PPU {alias} NOT RELEASED" for alias in unreleased_ppus(batch)))


def _history_detail(record: Mapping[str, Any], where: str = "") -> str:
    """A history record's summary; ``where`` is empty when the line already
    names its PPU and Site."""
    kind = str(record.get("type"))
    if kind == "cycle":
        retries = record.get("retry_attempts", max(0, len(record.get("attempts") or []) - 1))
        return (f"{where}CYCLE {record.get('cycle_index')} {record.get('outcome')}"
                + (f" {retries} retry" if retries else "")
                + (f" {record['reason']}" if record.get("reason") else ""))
    if kind == "continue":
        return f"{where}CONTINUE {record.get('continue_seq')} by {record.get('actor')}"
    return (f"{where}{kind.upper()}" + (f" {record['outcome']}" if record.get("outcome") else "")
            + (f" {record['reason']}" if record.get("reason") else ""))


def _unit_logged(unit: Mapping[str, Any], fields: Iterable[str]) -> dict[str, Any]:
    """A Site unit's fields as the log holds them: the last settled Cycle is
    its own field (``cycle_last``), so a Cycle counter change does not
    repeat it."""
    logged = {}
    for name in fields:
        if name == "cycle" and isinstance(unit.get("cycle"), Mapping):
            logged["cycle"] = {k: v for k, v in unit["cycle"].items() if k != "last"}
            logged["cycle_last"] = unit["cycle"].get("last")
        else:
            logged[name] = unit.get(name)
    return logged


def _unit_loaded(unit: Mapping[str, Any]) -> dict[str, Any]:
    """A Site unit from its logged fields (``_unit_logged``)."""
    loaded = dict(unit)
    if "cycle_last" in loaded:
        loaded["cycle"] = {**loaded["cycle"], "last": loaded.pop("cycle_last")}
    return loaded


def _assemble_batches(heads: Mapping[str, Any], units: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Open Batches with their Site units, as the event log folded them."""
    batches = []
    for batch_id, head in heads.items():
        record = {key: value for key, value in head.items() if key != "unit_count"}
        record["units"] = [_unit_loaded(units[f"{batch_id}#{index}"])
                           for index in range(int(head["unit_count"]))]
        batches.append(record)
    return batches


def _unknown_unacknowledged(unit: Mapping[str, Any]) -> bool:
    """Whether the Site ended OUTCOME_UNKNOWN and nobody acknowledged it."""
    attempts = unit.get("attempts") or [{}]
    return (unit.get("outcome") == "OUTCOME_UNKNOWN"
            and attempts[-1].get("acknowledged") is not True)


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
    if _ended_early(run):
        return False, f"JOB_{run['receipt']['job_state'].upper()}_NOT_RETRYABLE"
    trusted, why = terminal_evidence(run)
    return (True, "DEFINITE_FAIL_SAFE_OFF_VERIFIED") if trusted else (False, why)


def _hardware_untouched(run: Mapping[str, Any]) -> bool:
    receipt = run.get("receipt") if isinstance(run.get("receipt"), dict) else {}
    return (receipt.get("safe_off_state") == "NOT_TOUCHED"
            and isinstance(receipt.get("site_safety"), dict)
            and receipt["site_safety"].get("class") == "PRE_HARDWARE_DENIED")


def _denied_before_hardware(run: Mapping[str, Any]) -> bool:
    """The Manager's own trusted verdict that this Run's Job touched nothing
    (``programming._job_site_safety``): the Site is left as it was."""
    return (run.get("outcome") == "BLOCKED"
            and run.get("reason") in {SITE_DENIED_BEFORE_HARDWARE, *IMAGE_REFUSALS}
            and _hardware_untouched(run))


def _ended_early(run: Mapping[str, Any]) -> bool:
    """A cancelled or timed-out Job: a proven SAFE_OFF makes its Site safe,
    never the Job repeatable."""
    receipt = run.get("receipt") if isinstance(run.get("receipt"), dict) else {}
    return run.get("outcome") == "FAIL" and receipt.get("job_state") in ("cancelled", "timeout")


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
    if (receipt.get("safe_off") is not True and not _denied_before_hardware(run)
            and not (_ended_early(run) and _hardware_untouched(run))):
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


def _customer_provenance(frozen: Mapping[str, Any], resources: tuple) -> dict[str, Any]:
    """What a Batch with a customer Route ran, kept after the Route is removed."""
    resource, resource_sha, built = resources[:3]
    return {**frozen, "qualification": QUALIFICATION, "resource_set_sha256": resource_sha,
            "bundle_sha256": None if built is None else built.archive_sha256,
            "fpga_package": next((package for package in resource["packages"]
                                  if package["kind"] == "fpga-image"), None)}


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


def _order_site(unit: Mapping[str, Any]) -> str:
    return work_orders.site_key(unit["ppu_alias"], unit["site_id"])


def _uncounted(cycle: Mapping[str, Any]) -> bool:
    """Whether the last settled Cycle is not in its Work Order yet. ``counted``
    changes in the same line as ``settled``, so it is one behind at most."""
    return cycle["settled"] > cycle.get("counted", 0)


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


def _image_result(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """What an operator must see of a Job: the bytes of a HEX file outside the
    Flash window and what a PASS does not prove."""
    noted = {"result_note": receipt["result_note"]} if receipt.get("result_note") else {}
    dropped = (receipt.get("image_plan") or {}).get("dropped")
    if not dropped:
        return noted
    return {**noted, "truncation": {
        "plan_sha256": receipt["image_plan_sha256"], "dropped": dropped,
        "dropped_bytes": sum(item["length"] for item in dropped),
        "accepted": receipt["truncation_approval"] == receipt["image_plan_sha256"]}}


def _batch_image(batch: Mapping[str, Any]) -> dict[str, Any]:
    """Every Site runs the one file of the Batch: one statement for all."""
    records = [record for unit in batch.get("units") or [] for record in (
        *(unit.get("attempts") or []),
        ((unit.get("cycle") or {}).get("last") or {}).get("receipt") or {})]
    return {key: found for key in ("truncation", "result_note")
            if (found := next((r[key] for r in records if r.get(key)), None))}


def _verified_sections(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """The ranges a HEX Job read back, each with its SHA256: one hash of the
    whole file does not exist, its decoded bytes are not contiguous."""
    step = (receipt.get("observed_steps") or {}).get("verify") or {}
    if receipt.get("image_plan") is None or receipt.get("flash_steps_verified") is not True \
            or not step:
        return {}
    return {"verified_sections": [
        {"address": address, "length": length, "sha256": digest}
        for (address, length), digest in zip(step["verify_ranges"], step["readback_sha256s"])]}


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
        "image_sha256": receipt.get("observed_image_sha256"),
        "readback_sha256": receipt.get("readback_sha256"),
        "bytes_verified": receipt.get("bytes_verified"),
        "elapsed_ms": receipt.get("elapsed_ms"),
        **_image_result(receipt), **_verified_sections(receipt),
    }


def _attempt_of_run(run: Mapping[str, Any]) -> dict[str, Any]:
    """The attempt record of a Run whose attempt event was not logged."""
    plan = run.get("plan") or {}
    key = plan.get("job_key") or {}
    return {"attempt": key.get("attempt"), "cycle_index": key.get("cycle"),
            "cycle_id": key.get("cycle_id"),
            "job_key": {name: key.get(name) for name in (
                "batch_id", "ppu_alias", "site_id", "cycle", "attempt")},
            "plan_id": plan.get("plan_id"), "run_id": run.get("run_id"),
            "job_binding_sha256": plan.get("job_binding_sha256"), "job_id": None,
            "state": "running", "outcome": None, "reason": None, "safe_off": None,
            "retry": None, "started_at": run.get("created_at"), "finished_at": None}


def _site_failed(unit: Mapping[str, Any]) -> bool:
    """A Site counts toward ``failed_sites`` once, by any failed Cycle."""
    cycle = unit.get("cycle") or {}
    return unit.get("outcome") == "FAIL" or cycle.get("fail", 0) > 0


class _BatchLock:
    """Reentrant handoff alternating queued observations and transaction writers."""

    def __init__(self):
        self._mutex = threading.Lock()
        self._waiters = deque()
        self._owner = None
        self._depth = 0
        self._observer = False

    def _handoff(self):
        if self._waiters:
            waiter = next((w for w in self._waiters if w[0] != self._observer), self._waiters[0])
            waiter[1].set()

    def _acquire(self, observer):
        owner = threading.get_ident()
        with self._mutex:
            if self._owner == owner:
                self._depth += 1
                return self
            if self._owner is None and not self._waiters:
                self._owner, self._depth, self._observer = owner, 1, observer
                return self
            waiter = (observer, threading.Event())
            self._waiters.append(waiter)
        try:
            waiter[1].wait()
        except BaseException:
            with self._mutex:
                granted = waiter[1].is_set()
                self._waiters.remove(waiter)
                if granted and self._owner is None:
                    self._handoff()
            raise
        with self._mutex:
            self._waiters.remove(waiter)
            self._owner, self._depth, self._observer = owner, 1, observer
        return self

    def __enter__(self):
        return self._acquire(False)

    @contextmanager
    def observe(self):
        self._acquire(True)
        try:
            yield self
        finally:
            self.__exit__()

    def __exit__(self, *exc):
        with self._mutex:
            if self._owner != threading.get_ident():
                raise RuntimeError("Batch lock released by another thread")
            self._depth -= 1
            if not self._depth:
                self._owner = None
                self._handoff()


class ProgrammingBatchCoordinator:
    def __init__(self, workflow: BundleProgrammingWorkflow, *,
                 journal_path: Path | None = None,
                 platform_gate: Callable[[str], tuple[str, str] | None] | None = None,
                 platform_gate_evidence: Callable[..., tuple[str, str] | None] | None = None,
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
        self.platform_gate_evidence = platform_gate_evidence
        self.shared_control_gate = shared_control_gate or getattr(
            getattr(platform_gate, "__self__", None), "shared_control_gate", None)
        self.workflow.shared_control_gate = self.shared_control_gate
        self.sleep = sleep
        self.spawn = spawn or (lambda target: threading.Thread(
            target=target, name="plasma-programming-batch", daemon=True).start())
        self.poll_interval_s = poll_interval_s
        # (Work Order, PPU) -> (Runtime epoch, its good time sync). Memory only.
        self._order_syncs: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
        self.monotonic = monotonic
        self.release_wait_s = release_wait_s
        self._lock = _BatchLock()
        self._batches: dict[str, dict[str, Any]] = {}
        self._reservation_blocks: dict[str, dict[str, tuple[str, str]]] = {}
        self._control_failure: str | None = None
        #: Handler loads that were shown as released, by ``cycle_id``: when the
        #: PPU last confirmed it. Memory only: a restart permits nothing.
        self._released: dict[str, float] = {}
        #: Where each in-memory Batch's history lines are: ``(file, offset,
        #: length)`` in append order. A page is a seek + read of those lines,
        #: never a rescan; a Batch loaded at start-up is located once, lazily.
        self._history_lines: dict[str, list[tuple[str, int, int]]] = {}
        #: History events of a recovery decision, appended with its group.
        self._staged: list[dict[str, Any]] = []
        #: Open Work Orders and the latest ended ones, by ID.
        self._orders: dict[str, dict[str, Any]] = {}
        #: Batches the event log closed (memory only).
        self._closed: set[str] = set()
        #: The unified Controller event log (UEL-01), shared with the workflow.
        self.production_log: production_log.ProductionLog | None = None
        self._load_journal()

    # ------------------------------------------------------------ event log
    def _load_journal(self) -> None:
        """Load the open Batches from the event log, the only Controller
        persistence. Legacy journals are never read."""
        if self.journal_path is None:
            return
        state_dir = self.journal_path.parent
        try:
            production_log.refuse_legacy_state(state_dir, self.journal_path)
        except production_log.ProductionLogError as exc:
            raise RuntimeError(f"Refusing to start: {exc}") from exc
        directory = state_dir / production_log.DIRECTORY_NAME
        log = self.workflow.production_log
        if log is None or log.directory != directory or log.superseded:
            try:
                log = production_log.ProductionLog(
                    directory, established=self.workflow.established)
            except production_log.ProductionLogError as exc:
                raise RuntimeError(
                    f"Production log is unrecoverable; refusing to start: {exc}") from exc
        self.production_log = log
        try:
            records = _assemble_batches(log.entities("batch"), log.entities("unit"))
            self._orders = log.entities("work_order")
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(
                "Programming batch journal is unreadable; refusing to start") from exc
        # Batches interrupted by a restart are closed now, from the Runs the
        # log holds; their settled Cycles go out in the same durable group.
        events: list[dict[str, Any]] = []
        with self._lock:
            self._batches.update({record["batch_id"]: record for record in records})
            for record in records:
                if record.get("outcome") is None:
                    self._staged = []
                    self._close_interrupted(record, tail_uncertain=log.tail_uncertain)
                    events += self._staged + [
                        self._unit_event(record, unit, "SITE.ENDED",
                                         _site_detail(unit) + " restart",
                                         fields=("cycle", "attempts"))
                        for unit in record["units"]]
                    events += self._count_order(record)
                    start = self.workflow.settle_start(
                        record.get("start_id"), record["outcome"], record["reason"])
                    events += [start] if start else []
                    events.append(self._batch_event(record, "BATCH.FINISHED",
                                                    _batch_detail(record)))
            self._staged = []
            self._emit_locked(events, barrier=True)
            # An acknowledgement whose Batch was not closed with it: a crash
            # in between, or a log from before Batches recorded it.
            events = []
            for record in production_log.acknowledged_unknown_batches(
                    directory, self._batches.values()):
                events += self._acknowledge_units(record, filter(
                    _unknown_unacknowledged, record["units"]), "restart")
            self._emit_locked(events, barrier=True)
            # A Start an older Manager left without the outcome of its Batch.
            ended = production_log.ended_starts(directory, log.entities("start").values())
            self._emit_locked([start for key, end in ended.items()
                               if (start := self.workflow.settle_start(key, *end))], barrier=True)
            # Interrupted Batches were just closed from their held Runs and
            # logged; a Run whose Batch is no longer active is consumed.
            self.workflow.release_lane_runs(active_owners={
                b["batch_id"] for b in self._batches.values() if b.get("state") != "finished"})

    def _emit_locked(self, events: list[dict[str, Any]], *,
                     barrier: bool = False) -> list[dict[str, Any]]:
        """Append events (Batch lock held). A failure latches the shared
        control: nothing further is dispatched."""
        if not events:
            return []
        try:
            written = ([] if self.production_log is None
                       else self.production_log.append(events, barrier=barrier))
        except Exception as exc:
            self._control_failure = f"BATCH_JOURNAL_{type(exc).__name__}"
            with self.workflow._lock:
                self.workflow._control_failure = self._control_failure
            raise
        history = False
        for item in written or events:
            record = item["data"].get("record") if isinstance(item.get("data"), dict) else None
            if record is None:
                continue
            history = True
            batch_id = str(record.get("batch_id"))
            if batch_id in self._history_lines:
                self._history_lines[batch_id].append(item["kept"])
        self._retain_locked()
        if self.invalidations is not None:
            self.invalidations.publish("batch")
            if history:
                self.invalidations.publish("cycle")
        return written

    def _retain_locked(self) -> None:
        """Bounded memory: open Batches plus the latest finished ones."""
        owned = list(self._batches.values())
        kept = sorted((b for b in owned if b["batch_id"] in self._closed),
                      key=lambda b: b["created_at"])[-MAX_BATCHES_RETAINED:]
        kept_ids = {b["batch_id"] for b in kept} | {
            b["batch_id"] for b in owned if b["batch_id"] not in self._closed}
        for batch_id in [b for b in self._batches if b not in kept_ids]:
            del self._batches[batch_id]
            self._history_lines.pop(batch_id, None)

    def _unit_event(self, batch: Mapping[str, Any], unit: Mapping[str, Any], name: str,
                    detail: str, *, fields: Iterable[str] = (), severity: str | None = None,
                    **extra: Any) -> dict[str, Any]:
        """One Site-unit event: its state fields plus the named ones."""
        data: dict[str, Any] = dict(extra)
        if batch["batch_id"] not in self._closed:
            index = next(i for i, u in enumerate(batch["units"]) if u is unit)
            key = f"{batch['batch_id']}#{index}"
            log = self.production_log
            # A named field the log already holds unchanged is not repeated
            # (SITE.ENDED after CYCLE.SETTLED); the Site state always is.
            data.update(entity="unit", key=key, set={
                field: value for field, value in _unit_logged(
                    unit, UNIT_STATE + tuple(fields)).items()
                if field in UNIT_STATE or log is None
                or not log.unchanged("unit", key, field, value)})
        return production_log.event(
            name, f"BATCH {batch['batch_id']} PPU {unit['ppu_alias']} SITE {unit['site_id']} "
            f"{detail}", category="PPU",
            severity=severity or _severity(unit.get("outcome")), **data)

    def _batch_event(self, batch: dict[str, Any], name: str, detail: str, *,
                     new: bool = False, severity: str | None = None,
                     category: str = "USR", **extra: Any) -> dict[str, Any]:
        """One Batch head event. A finished Batch closes with it, and with it
        its Site units - an OUTCOME_UNKNOWN one only once acknowledged."""
        data: dict[str, Any] = dict(extra)
        if batch["batch_id"] not in self._closed:
            data.update(entity="batch", key=batch["batch_id"])
            if new:
                data["new"] = {**{k: v for k, v in batch.items() if k != "units"},
                               "unit_count": len(batch["units"])}
            else:
                # A field the log already holds unchanged is not repeated.
                log, key = self.production_log, batch["batch_id"]
                data["set"] = {k: v for k, v in batch.items() if k not in BATCH_FIXED
                               and (log is None or not log.unchanged("batch", key, k, v))}
                if (batch.get("state") == "finished" and batch.get("outcome") is not None
                        and not any(map(_unknown_unacknowledged, batch["units"]))):
                    data["close"] = True
                    self._closed.add(batch["batch_id"])
        return production_log.event(
            name, f"BATCH {batch['batch_id']} {detail}", category=category,
            severity=severity or _severity(batch.get("outcome")), **data)

    def _history_event(self, batch: Mapping[str, Any], unit: Mapping[str, Any] | None,
                       name: str, record: Mapping[str, Any], *,
                       fields: Iterable[str] = ()) -> dict[str, Any]:
        """A history record (Cycle History / Production History) with the
        Site change it explains, in one line."""
        record = {**record, "planned_cycles": (batch.get("policy") or {}).get("repeat", 1),
                  **{key: batch[key] for key in ("submitted_by", "work_order") if batch.get(key)}}
        if batch.get("customer_route"):
            record["customer_route"] = {key: batch["customer_route"][key] for key in (
                "route_id", "route_sha256", "qualification")}
        if batch.get("project"):
            record["project"] = {key: batch["project"][key] for key in (
                "project_id", "filename", "qualification")}
        if batch.get("quick_programming"):
            record["quick_programming"] = {
                "qualification": batch["quick_programming"]["qualification"]}
        if unit is None:
            return production_log.event(
                name, f"BATCH {batch['batch_id']} " + _history_detail(
                    record, f"PPU {record.get('ppu_alias')} SITE {record.get('site_id')} "),
                category="DAT", severity=_severity(record.get("outcome")), record=record)
        return self._unit_event(batch, unit, name, _history_detail(record), fields=fields,
                                severity=_severity(record.get("outcome")), record=record)

    # ------------------------------------------------------------ cycle history
    def _archive_controller_record(self, record: Mapping[str, Any]) -> None:
        """A history-only record (not part of the Batch's Cycle History)."""
        batch = self._batches.get(str(record.get("batch_id")), {})
        self._emit_locked([self._history_event(batch or {"batch_id": record.get("batch_id")},
                                               None, "SITE.TERMINAL", record)])

    def _read_history(self, predicate: Callable[[Mapping[str, Any], str | None], bool], *,
                      day: str | None = None) -> list[dict[str, Any]]:
        """Production History records, oldest first, read on demand."""
        if self.production_log is None:
            return []  # no state directory: nothing is recorded (D6)
        days = production_log.day_files(day) if day is not None else None
        result = []
        for line in self.production_log.scan(events=HISTORY_EVENTS, days=days):
            record = production_log.history_record(line["data"])
            if isinstance(record, dict) and predicate(record, line["at"]):
                result.append(record)
        return result

    def controller_history(self, day: str, offset: int = 0, limit: int = 100,
                           caller: Machine | None = None) -> dict[str, Any]:
        try:
            if datetime.strptime(day, "%Y-%m-%d").strftime("%Y-%m-%d") != day:
                raise ValueError("date")
            if offset < 0 or not 1 <= limit <= 1000:
                raise ValueError("page")
        except (ValueError, TypeError):
            raise ProgrammingError(400, "invalid_request", "date YYYY-MM-DD and valid page required")
        records = self._read_history(
            lambda r, at: production_log.history_day(r, at) == day and owned(r, caller), day=day)
        page = [{**record, "seq": seq}
                for seq, record in enumerate(records) if offset <= seq < offset + limit]
        return {"ok": True, "date": day, "offset": offset, "total": len(records),
                "next_offset": offset + len(page), "records": page,
                "missing_files": self._missing_files(None)}

    def _missing_files(self, start_file: str | None) -> list[str]:
        if self.production_log is None:
            return []
        return self.production_log.missing_files(start_file)

    def _history_index(self, batch_id: str) -> list[tuple[str, int, int]]:
        """The history lines of an in-memory Batch (lock held)."""
        index = self._history_lines.get(batch_id)
        if index is None:
            # Located once (a Batch loaded at start-up or read back closed);
            # pending lines are made durable first so the scan sees them.
            self.production_log.flush_pending()
            first = self.production_log.first_file("batch", batch_id)
            index = [(line["file"], line["offset"], line["length"])
                     for line in self.production_log.scan(events=CYCLE_EVENTS, start_file=first)
                     if (line["data"].get("record") or {}).get("batch_id") == batch_id]
            self._history_lines[batch_id] = index
        return index

    def _ledger_page(self, batch_id: str, offset: int,
                     limit: int) -> tuple[int, list[tuple[int, dict[str, Any] | None]]]:
        """``(total, [(seq, record), ...])`` for ``seq`` in ``offset..+limit``.

        ``seq`` is the record's position in the Batch's append-only Cycle
        History: stable and gap-free while the Batch is in memory. A page is
        a seek + read of the indexed lines, never a history rescan.
        """
        if self.production_log is None:
            return 0, []  # no state directory: nothing is recorded (D6)
        with self._lock:
            index = list(self._history_index(batch_id))
            # The permanent record holds durable lines only.
            self.production_log.flush_pending()
        wanted = list(range(offset, min(len(index), offset + limit)))
        lines: dict[int, dict[str, Any] | None] = {}
        for name in dict.fromkeys(index[seq][0] for seq in wanted):
            seqs = [seq for seq in wanted if index[seq][0] == name]
            for seq, line in zip(seqs, self.production_log.read_records(
                    name, [(index[seq][1], index[seq][2]) for seq in seqs])):
                lines[seq] = line
        page = []
        for seq in wanted:
            record = production_log.history_record((lines.get(seq) or {}).get("data") or {})
            # None: the user removed that file (reported, never invented).
            page.append((seq, record if isinstance(record, dict) else None))
        return len(index), page

    def _close_interrupted(self, batch: dict[str, Any], *, tail_uncertain: bool = False) -> None:
        """A Batch the Manager was stopped in: decide from the Runs the log
        holds, never by submitting anything again. The judgement is per Site.

        R-CY4: only a Cycle without CYCLE.SETTLED is settled here, from its
        last attempt that has a Run: PASS/FAIL as the Run ended; a later
        attempt refused before hardware (or never started) after a FAIL is
        that FAIL; a Run whose RUN.INTENT may have reached the PPU is
        OUTCOME_UNKNOWN. R3 (no Run, or a Run without RUN.INTENT, was never
        sent) holds only for a cleanly ended log (the workflow already turned
        such a Run UNKNOWN when the tail was not, T3)."""
        del tail_uncertain  # applied to the Runs themselves at load
        for unit in batch["units"]:
            if unit.get("outcome") is not None:
                continue
            cycle = unit["cycle"]
            orphan = self._orphan_run(batch, unit)
            if orphan is not None:
                # The Run of an attempt that was not logged yet (CR07 identity).
                unit.setdefault("attempts", []).append(_attempt_of_run(orphan))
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
            for earlier in attempts[:-1]:
                # An earlier attempt's result lives in its Run (RUN.RESULT is
                # a barrier); the unit's attempt list may predate it.
                earlier_run = (self._run_of(unit["ppu_alias"], earlier)
                               if earlier.get("outcome") is None else None)
                if earlier_run is not None:
                    self._record_attempt(earlier, earlier_run)
            last = attempts[-1] if attempts else None
            run = self._run_of(unit["ppu_alias"], last) if last else None
            prior_fail = any(a.get("outcome") == "FAIL" for a in attempts[:-1])
            if last is None or (last.get("run_id") is None and run is None):
                # Provably never submitted: no Run was created for it (R3).
                outcome, reason = "BLOCKED", "MANAGER_RESTARTED_BEFORE_SUBMISSION"
                if prior_fail:
                    # The Cycle's earlier definite FAIL stands (as live).
                    outcome, reason = "FAIL", "MANAGER_RESTARTED_NO_FURTHER_ATTEMPT"
            elif run is not None and run.get("outcome") == "BLOCKED" and prior_fail:
                # A retry refused before any hardware access: the earlier
                # FAIL stands, exactly as the live attempt loop decides.
                self._record_attempt(last, run)
                outcome, reason = "FAIL", "MANAGER_RESTARTED_NO_FURTHER_ATTEMPT"
                run = self._run_of(unit["ppu_alias"], attempts[-2]) or run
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
        for target in batch["targets"]:
            # The token died with the old process: the PPU settles it by TTL.
            batch.setdefault("resource_release", {}).setdefault(target["ppu_alias"], {
                "result": "NOT_CONFIRMED", "reason": "MANAGER_RESTARTED", "detail": None})
        batch.update(state="finished", outcome=outcome,
                     execution_status="STOPPED" if batch.get("stop_requested") else "COMPLETED",
                     reason=batch_reason(batch["units"], outcome,
                                         batch.get("reason") or "MANAGER_RESTARTED"),
                     finished_at=self._terminal_time(batch), updated_at=_now())

    def _settle_cycle(self, batch: dict[str, Any], unit: dict[str, Any], outcome: str,
                      reason: str | None, run: Mapping[str, Any] | None, *,
                      persist: bool = True) -> None:
        """One definite PASS or FAIL settles exactly one Cycle, once (R-CY1).

        Retry Attempts inside it are counted separately and never consume
        another Cycle. The history record and the Site's Cycle counters are
        one line (CYCLE.SETTLED); recovery uses the Cycle ID so a settled
        Cycle is never counted twice (R-CY3). ``persist=False`` stages the
        line for the caller's group (recovery, shared failure)."""
        with self._lock:
            cycle = unit["cycle"]
            if (cycle["cycle_id"] is not None and cycle["last"] is not None
                    and cycle["last"].get("cycle_id") == cycle["cycle_id"]):
                return  # this Cycle is already accounted
            attempts = [dict(a) for a in unit.get("attempts") or []]
            summary = _receipt_summary(run)
            # The record's attempts and receipt summary are the line's own
            # ``set.attempts`` and ``set.cycle.last.receipt`` (one copy).
            record = {"type": "cycle", "batch_id": batch["batch_id"],
                      "ppu_alias": unit["ppu_alias"], "site_id": unit["site_id"],
                      "ppu_id": (summary or {}).get("ppu_id"),
                      "cycle_index": cycle["index"], "cycle_id": cycle["cycle_id"],
                      "outcome": outcome, "reason": reason,
                      "retry_attempts": max(0, len(attempts) - 1),
                      "replace_ic_before_next_cycle":
                          batch["policy"].get("replace_ic_before_next_cycle", True),
                      "settled_at": _now()}
            cycle["settled"] += 1
            cycle["pass" if outcome == "PASS" else "fail"] += 1
            cycle["retry_attempts"] += max(0, len(attempts) - 1)
            cycle["last"] = {"cycle_index": cycle["index"], "cycle_id": cycle["cycle_id"],
                             "outcome": outcome, "reason": reason,
                             "attempts": len(attempts), "receipt": summary,
                             "settled_at": record["settled_at"]}
            batch["updated_at"] = _now()
            # A staged Cycle is counted by ``_count_order`` when its group is
            # written: the order's counts could change before that.
            if persist and batch.get(ORDER_KEY):
                cycle["counted"] = cycle["settled"]
            event = self._history_event(batch, unit, "CYCLE.SETTLED", record,
                                        fields=("cycle", "attempts"))
            if persist:
                self._emit_locked([event] + self._count_cycle(batch, unit))
            else:
                self._staged.append(event)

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
    def _orphan_run(self, batch: Mapping[str, Any], unit: Mapping[str, Any]) -> dict[str, Any] | None:
        """A Run of this Site's current Cycle that no logged attempt names."""
        named = {a.get("run_id") for a in unit.get("attempts") or []}
        cycle_id = unit["cycle"].get("cycle_id")
        with self.workflow._lock:
            found = [run for run in self.workflow._runs.values()
                     if (run.plan.get("job_key") or {}).get("batch_id") == batch["batch_id"]
                     and run.alias == unit["ppu_alias"] and run.site == unit["site_id"]
                     and run.plan["job_key"].get("cycle_id") == cycle_id
                     and run.run_id not in named]
            found.sort(key=lambda run: run.plan["job_key"].get("attempt") or 0)
            return found[-1].as_dict() if found else None

    def _run_of(self, alias: str, attempt: Mapping[str, Any] | None) -> dict[str, Any] | None:
        """The workflow run of an attempt, by run ID or by its consumed plan."""
        with self.workflow._lock:
            run = self._run_record(alias, attempt)
            return run.as_dict() if run is not None else None

    def _run_record(self, alias: str, attempt: Mapping[str, Any] | None) -> _Run | None:
        """Select under the caller's workflow lock before projecting any data."""
        if attempt is None:
            return None
        if attempt.get("run_id") is not None:
            run = self.workflow._runs.get(attempt["run_id"])
            return run if run is not None and run.alias == alias else None
        return next((run for run in self.workflow._runs.values()
                     if run.alias == alias
                     and run.plan.get("plan_id") == attempt.get("plan_id")), None)

    @staticmethod
    def _record_attempt(attempt: dict[str, Any], run: Mapping[str, Any]) -> None:
        receipt = run.get("receipt") if isinstance(run.get("receipt"), dict) else {}
        job = run.get("job") if isinstance(run.get("job"), dict) else {}
        attempt.update(
            run_id=run.get("run_id"), state="finished" if run.get("outcome") else "running",
            outcome=run.get("outcome"), reason=run.get("reason"),
            job_id=receipt.get("job_id") or job.get("job_id"),
            safe_off=receipt.get("safe_off"), safe_off_state=receipt.get("safe_off_state"),
            finished_at=run.get("updated_at"), **_image_result(receipt))
        if run.get("acknowledged"):
            attempt["acknowledged"] = True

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
        with self.workflow._lock:
            run = self._run_record(unit["ppu_alias"], attempt)
            if run is None or run.site != unit["site_id"]:
                return None
            job = run.job if isinstance(run.job, dict) else {}
            percent = job.get("progress_percent")
            return {
                "attempt": attempt.get("attempt"), "run_id": run.run_id,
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

    def _view(self, batch: Mapping[str, Any], *, observation: bool = False) -> dict[str, Any]:
        """The Batch as a reader sees it.

        A single-Site Batch also carries the fields the alias-scoped entry has
        always returned (``ppu_alias``, ``site_id``, a flat ``attempts``).
        Those are a projection of the same record, not a second shape of the
        truth: they are derived here and never stored or judged separately.
        """
        units = [{**unit, "attempts": [] if observation else [dict(a) for a in unit.get("attempts") or []],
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
        attempts = [] if observation else [attempt for unit in units for attempt in unit["attempts"]]
        outcomes = [unit.get("outcome") for unit in units]
        view = {**batch, "units": units, **_batch_image(batch),
                # Historical records (before M2) carry no class: unknown.
                "ppu_class": batch.get("ppu_class") or PPU_CLASS_UNKNOWN,
                # The CURRENT Cycle's attempts of every Site (live detail);
                # settled Cycles are in the Cycle History (``/cycles``).
                "attempts": attempts,
                "current_run": None if observation else self._current_run(batch),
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
        if observation:
            # CLI progress needs current identities/stages and cumulative
            # counters. Receipts, history and full Runs stay on detail reads.
            view = {key: view[key] for key in (
                "batch_id", "start_id", "state", "execution_status", "outcome",
                "stop_requested", "journal_persisted", "counts", "cycles", "policy", "units")
                if key in view}
            for index, unit in enumerate(units):
                unit["cycle"] = {key: unit["cycle"][key] for key in (
                    "planned", "index", "state", "settled", "pass", "fail",
                    "retry_attempts", "remaining", "attempts", "wait_reason")
                    if unit["cycle"][key] is not None}
                if unit["progress"] is not None:
                    unit["progress"] = {key: value for key, value in unit["progress"].items()
                                        if key != "stage_events" and value is not None}
                units[index] = {key: unit[key] for key in (
                    "ppu_alias", "site_id", "status", "outcome", "cycle", "progress")
                    if unit[key] is not None}
            view["view"] = "observation"
        return view

    def _get(self, batch_id: str, caller: Machine | None = None) -> dict[str, Any]:
        """A Batch is read by its own ID. It is owned by the Manager, not by
        a PPU, so there is no PPU to read it through (ADR 5.8)."""
        batch = self._batches.get(batch_id)
        if batch is None:
            batch = self._read_closed(batch_id)
        if batch is None or not owned(batch, caller):
            raise ProgrammingError(404, "programming_batch_not_found",
                                   "programming batch was not found")
        return batch

    def _read_closed(self, batch_id: str) -> dict[str, Any] | None:
        """A closed Batch, read from the log on demand (D3: closed history
        is not loaded at start-up) and kept with the retained finished ones."""
        if (self.production_log is None or not isinstance(batch_id, str)
                or not re.fullmatch(r"[0-9a-f]{32}", batch_id)):
            return None
        state: dict[str, dict[str, Any]] = {}
        try:
            for line in self.production_log.scan(events=None, contains=batch_id, full=True):
                data = line["data"]
                kind, key = data.get("entity"), str(data.get("key"))
                if kind in ("batch", "unit") and (key == batch_id
                                                  or key.startswith(f"{batch_id}#")):
                    production_log.apply(state, {**line, "data": {
                        k: v for k, v in data.items() if k != "close"}})
        except production_log.ProductionLogError as exc:
            if exc.code != "PRODUCTION_LOG_DETAIL_UNAVAILABLE":
                raise
            raise ProgrammingError(
                404, "programming_batch_detail_unavailable",
                "the detail of this finished Batch is no longer kept; its Cycle History "
                "and results are still available") from exc
        if batch_id not in state.get("batch", {}):
            return None
        try:
            batch = _assemble_batches({batch_id: state["batch"][batch_id]},
                                      state.get("unit", {}))[0]
        except (KeyError, TypeError, ValueError):
            return None
        with self._lock:
            batch = self._batches.setdefault(batch_id, batch)
            self._closed.add(batch_id)
            self._retain_locked()
        return batch

    # --------------------------------------------------------------------- API
    def start_batch(self, body: Mapping[str, Any],
                    caller: Machine | None = None) -> dict[str, Any]:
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
            return self._start(body, caller)
        except SharedControlError as exc:
            raise ProgrammingError(503, "manager_shared_control_failure", str(exc)) from exc

    def _start(self, body: Mapping[str, Any], caller: Machine | None = None) -> dict[str, Any]:
        selected: dict[str, Any] = {}
        record: dict[str, Any] = {}
        if isinstance(body, Mapping) and SELECT_KEYS & set(body):
            # A Project or Quick Programming stands for one exact request, read
            # ONCE and proven here; everything below is the same for all Batches.
            body, selected, record = self.workflow.projects.select(body, lambda: batch_ppu_class({
                target["ppu_alias"]: self.workflow.ppu_class(target["ppu_alias"])
                for target in parse_targets(body)}) == PPU_CLASS_MOCK)
            body = {**body, **{key: selected.pop(key) for key in list(selected)
                               if key in PLAN_KEYS - {"profile"} | POLICY_KEYS}}
        if (not isinstance(body, Mapping)
                or set(body) - PLAN_KEYS - {TARGET_KEY, ORDER_KEY, ROUTE_SHA_KEY} - POLICY_KEYS - START_KEYS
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
        if caller is not None and not caller.may_program(
                targets, body.get("operations", [body.get("operation")])):
            raise ProgrammingError(403, "machine_scope_denied",
                                   "a PPU, Site or operation is outside the scope of this "
                                   "credential; nothing was started")
        policy = parse_policy(body, site_count(targets))
        plan_body = {key: body[key] for key in body if key in PLAN_KEYS}
        start_id = body["start_id"]
        plan_body.update(selected)  # frozen when the Project was saved, or just now
        if "profile" in plan_body and not selected:
            # Resolve the selected revision ONCE: every Site, Cycle, Repeat and
            # Retry of this Batch runs this snapshot, whatever is saved later.
            plan_body["profile"] = self.workflow.profiles.freeze(
                plan_body["profile"], icpn=plan_body.get("icpn"),
                target_finalization=plan_body.get(
                    "target_finalization", "NO_RESET"))
        if is_customer(plan_body.get("route_id")):
            # Read ONCE, like a Profile: a file changed or removed later
            # changes nothing for this Batch.
            frozen = self._freeze_route(plan_body.pop("route_id"))
            if body.get(ROUTE_SHA_KEY, frozen["route_sha256"]) != frozen["route_sha256"]:
                raise ProgrammingError(409, "customer_route_changed",
                                       "the customer Programming Route is not the one that was "
                                       "confirmed; reload the Routes and confirm again; nothing was started")
            plan_body["customer_route"] = frozen
        elif ROUTE_SHA_KEY in body:
            raise ProgrammingError(400, "invalid_request",
                                   "route_sha256 belongs to a customer route_id")
        aliases = [target["ppu_alias"] for target in targets]
        # Validity first (§5.3), and all of it before any PPU is read. A Batch
        # whose specification is illegal is refused even when every PPU in it
        # happens to be unready, so an unusable Image can never be mistaken
        # for a legitimately BLOCKED Batch.
        parsed = self.workflow.validate_specification(plan_body)
        # An unknown or unauthorised Target refuses the WHOLE Batch and
        # leaves the start_id unconsumed, so the operator may correct the
        # request and resend the same token.
        for alias in aliases:
            self.workflow._require_commissioned(alias)
        # Built-in Mock PPU isolation (D3): a Batch is wholly Mock or wholly
        # not, by each PPU's enrollment-proven class. Refused before the
        # start is consumed and before any PPU is read or reserved.
        ppu_class = batch_ppu_class({alias: self.workflow.ppu_class(alias) for alias in aliases})
        for alias in aliases:
            self.workflow.refuse_customer_route(parsed["customer_route"], alias)
        # The IC, Route, Profile and Bundle or Image are part of validity too
        # (#2009). The run uses this very preparation; it is made outside the
        # lock, so a wrong or large request delays no running Batch.
        preparation = BatchPreparation(mock=ppu_class == PPU_CLASS_MOCK)
        self.workflow._prepared_for(preparation, {**plan_body, "site_id": 1}, parsed)
        with self._lock:
            self._require_control()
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
            self.workflow.require_batch_start(start_id, caller)
            if any(batch["outcome"] is None
                   and {t["ppu_alias"] for t in batch["targets"]} & set(aliases)
                   for batch in self._batches.values()):
                raise ProgrammingError(409, "programming_batch_in_progress",
                                       "another programming batch is in progress on this PPU")
            order = self._order_of_batch(body, targets, plan_body, parsed, caller)
            handler = order is not None and order.get("handler")
            if handler:
                if ppu_class != PPU_CLASS_MOCK:
                    raise work_orders.refused("handler_requires_mock", NO_ELECTRICAL_PROOF)
                policy["repeat"] = MAX_REPEAT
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
                "policy": policy, "job_timeout_s": parsed["job_timeout_s"], "state": "running",
                "execution_status": "RUNNING", "outcome": None, "reason": None,
                "stop_requested": False, "failure_domain": None, "units": units,
                "time_sync": {},
                "journal_persisted": True,
                "created_at": accepted_at, "updated_at": accepted_at,
                "started_at": accepted_at, "finished_at": None,
                # A verified machine only; local trust is not an identity.
                **({"submitted_by": caller.actor} if caller else {}),
                **({"truncation_approval": plan_body["truncation_approval"]}
                   if "truncation_approval" in plan_body else {}),
                **({"customer_route": _customer_provenance(
                    plan_body["customer_route"], preparation.prepared.resources)}
                   if "customer_route" in plan_body else {}),
                **record,
                **({ORDER_KEY: {**body[ORDER_KEY], "lot": order["lot"]}} if order else {}),
            }
            # Admission is journalled first: from here on the start can
            # never reconcile as "not accepted". Partial admission has still
            # consumed it, so a BLOCKED Target needs a NEW start.
            self.workflow.consume_batch_start(
                start_id, batch["batch_id"], batch["targets"],
                batch["operation"] or PROGRAMMING)
            if order and not handler:
                order["load_seq"] = {**order["load_seq"], **dict.fromkeys(
                    aliases, body[ORDER_KEY]["load_seq"])}
            loads = ["load_seq"] if order and not handler else []
            for unit in units if handler else ():
                key = _order_site(unit)
                if order[key]["state"] == "EMPTY":
                    # Its first load is this unit's first Cycle, with a new number:
                    # a message from before this session can start no Job in it.
                    order[key] = {**order[key], "cycle_id": unit["cycle"]["cycle_id"]}
                    loads.append(key)
            self._batches[batch["batch_id"]] = batch
            self._history_lines[batch["batch_id"]] = []      # indexed as it is written
            try:
                # B0: the Batch and its Sites are durable before any lane runs.
                self._emit_locked([self._batch_event(
                    batch, "BATCH.ACCEPTED", f"ACCEPTED {len(units)} Sites {_policy_detail(batch)}",
                    new=True)] + [
                    production_log.event(
                        "SITE.ACCEPTED", f"BATCH {batch_id} PPU {unit['ppu_alias']} "
                        f"SITE {unit['site_id']}", category="PPU",
                        entity="unit", key=f"{batch_id}#{index}",
                        new=_unit_logged(unit, unit))
                    for index, unit in enumerate(units)]
                    + ([self._order_event(order, "WORK_ORDER.LOAD", *loads)] if loads else []),
                    barrier=True)
            except BaseException:
                del self._batches[batch["batch_id"]]
                self._history_lines.pop(batch["batch_id"], None)
                raise
        self.spawn(lambda: self._execute(batch, plan_body, preparation))
        return self.status_batch(batch["batch_id"])

    def _require_control(self) -> None:
        """Refuse new work while the Manager cannot control or record it."""
        failure = (self._shared_block() or self._control_failure
                   or self.workflow._control_failure or self.workflow._journal_failure)
        if failure is not None:
            raise ProgrammingError(503, "manager_shared_control_failure", failure)
        refusal = self.workflow.storage_refusal()
        if refusal is not None:
            raise ProgrammingError(507, "production_log_storage_unavailable", refusal)

    # -------------------------------------------------------------- Work Orders
    def _order_event(self, order: Mapping[str, Any], name: str, *fields: str,
                     **extra: Any) -> dict[str, Any]:
        counts = " ".join(f"{key.upper()} {order['counts'][key]}" for key in work_orders.COUNTS)
        if fields:
            extra["set"] = {field: order[field] for field in fields}
        return production_log.event(
            name, f"WORK_ORDER {order['work_order_id']} REV {order['revision']} "
            f"TARGET {order['target_quantity']} {counts}", category="DAT",
            entity="work_order", key=order["work_order_id"], **extra)

    def _order_use(self, order_id: str) -> tuple[int, int, int]:
        """Running units, UNKNOWN units nobody acknowledged and unfinished
        Batches of one order (lock held). A unit runs from its reservation
        until the order counts it, unless its Job was refused before hardware."""
        running = unresolved = unfinished = 0
        for batch in self._batches.values():
            if (batch["batch_id"] in self._closed
                    or (batch.get(ORDER_KEY) or {}).get("work_order_id") != order_id):
                continue
            if batch["outcome"] is None:
                unfinished += 1
                running += sum(
                    _uncounted(unit["cycle"]) or not _current_cycle_settled(unit["cycle"])
                    and any(a.get("outcome") != "BLOCKED" for a in unit["attempts"])
                    for unit in batch["units"])
            else:
                unresolved += sum(map(_unknown_unacknowledged, batch["units"]))
        return running, unresolved, unfinished

    def _order_view(self, order: Mapping[str, Any]) -> dict[str, Any]:
        return {**work_orders.view(order, *self._order_use(order["work_order_id"])[:2]),
                **({"sites": [self._handler_view(order, t["ppu_alias"], site)
                              for t in order["targets"] for site in t["site_ids"]]}
                   if order.get("handler") and order["state"] == "OPEN" else {})}

    def _live_unit(self, alias: str, site: int) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """The unfinished Batch and lane on this Site (lock held). An open order
        owns its Sites from a moment without a Batch there, so it is its own."""
        return next(((batch, unit) for batch in self._batches.values() if batch["outcome"] is None
                     for unit in batch["units"] if unit["cycle"]["state"] != "ENDED"
                     and (unit["ppu_alias"], unit["site_id"]) == (alias, site)), None)

    def _handler_view(self, order: Mapping[str, Any], alias: str, number: int) -> dict[str, Any]:
        """What a Handler reads of one Site (lock held)."""
        site = order[work_orders.site_key(alias, number)]
        batch, unit = self._live_unit(alias, number) or (None, None)
        state, run = site["state"], None
        if state == "LOADED" and unit and unit["cycle"]["cycle_id"] == site["cycle_id"]:
            run = self._run_of(alias, (unit["attempts"] or [None])[-1])
            state = ("RUNNING" if (run or {}).get("job_submission_count")
                     else "GRANTED" if unit["attempts"] else state)
        released = (state == "TERMINAL" and batch is not None
                    and alias not in self._reservation_blocks.get(batch["batch_id"], {})
                    and self.monotonic() - self._released.get(site["cycle_id"], float("-inf"))
                    <= RELEASE_FRESH_S)
        return {"ppu_alias": alias, "site_id": number, **site,
                "state": "UNLOAD" if released else state,
                "job_id": ((run or {}).get("job") or {}).get("job_id"),
                "session": batch["batch_id"] if batch and not batch["stop_requested"] else None,
                "site_released": released,
                # Two statements (Owner, D4): nothing here proves the second one.
                "electrical_safe_to_unload": False,
                "electrical_reason": NO_ELECTRICAL_PROOF,
                "unload_permitted": released and order["ppu_class"] == PPU_CLASS_MOCK}

    def _find_order(self, order_id: str) -> dict[str, Any] | None:
        """An order by ID; one that ended long ago is read from the permanent
        record, so that its ID can never start a second production."""
        with self._lock:
            order = self._orders.get(order_id)
        if order is None and self.production_log is not None:
            for line in self.production_log.scan(
                    events=("WORK_ORDER.COMPLETED", "WORK_ORDER.CLOSED"),
                    contains=f'"work_order_id":"{order_id}"'):
                order = line["data"]["record"]
            if order is not None:
                with self._lock:
                    order = self._orders.setdefault(order_id, order)
                    self._retain_orders()
        return order

    def _retain_orders(self) -> None:
        ended = [key for key, order in self._orders.items() if order["state"] != "OPEN"]
        for key in ended[:-MAX_ENDED_ORDERS_RETAINED]:
            del self._orders[key]

    def _end_order(self, order: dict[str, Any], state: str) -> dict[str, Any]:
        order.update(state=state, ended_at=_now())
        # Last in the dictionary: the latest ended ones are kept.
        self._orders[order["work_order_id"]] = self._orders.pop(order["work_order_id"])
        self._retain_orders()
        return self._order_event(order, f"WORK_ORDER.{state}", "state", "counts", "ended_at",
                                 record=self._order_view(order), close=True)

    def _count_cycle(self, batch: Mapping[str, Any],
                     unit: Mapping[str, Any]) -> list[dict[str, Any]]:
        """The Cycle that has just settled, in its order (lock held): for the
        group of its CYCLE.SETTLED, so both are durable or neither is."""
        order = self._orders.get((batch.get(ORDER_KEY) or {}).get("work_order_id"))
        if order is None:
            return []
        last = unit["cycle"]["last"]
        work_orders.count(order, [last["outcome"].lower()], last["attempts"])
        return [self._order_event(order, "WORK_ORDER.COUNTED", "counts",
                                  *self._end_load(order, unit, last["outcome"], last["reason"]))]

    def _end_load(self, order: dict[str, Any], unit: Mapping[str, Any],
                  outcome: str | None, reason: str | None = None) -> list[str]:
        """Give the load in this socket its result (lock held); the changed
        field, if any. It goes on to unloading only with the evidence of its
        own Job, or when no Job of it was ever sent. Everything else is HELD."""
        key = _order_site(unit)
        site = order.get(key)
        if site is None or site["state"] != "LOADED":
            return []
        attempts = unit["attempts"] if unit["cycle"]["cycle_id"] == site["cycle_id"] else []
        run = self._run_of(unit["ppu_alias"], attempts[-1]) if attempts else None
        if outcome not in ("PASS", "FAIL", "OUTCOME_UNKNOWN") or not attempts:
            outcome = work_orders.NOT_PROCESSED
        proven, proof = terminal_evidence(run)
        if outcome == work_orders.NOT_PROCESSED and not (
                run["job_submission_count"] if run else attempts and attempts[-1].get("run_id")):
            proven, proof = True, "NO_JOB_WAS_SENT"
        order[key] = {**site, "result": outcome, "reason": reason or unit["reason"], "proof": proof,
                      "state": "TERMINAL" if proven and outcome != "OUTCOME_UNKNOWN" else "HELD",
                      "since": _now()}
        return [key]

    def _count_order(self, batch: Mapping[str, Any]) -> list[dict[str, Any]]:
        """What the order does not have yet of a Batch that ends, for the group
        that ends it: Sites without a settled Cycle, and a Cycle settled by a
        recovery. Every Cycle counted live is left out."""
        order = self._orders.get((batch.get(ORDER_KEY) or {}).get("work_order_id"))
        if order is None:
            return []
        results, attempts, changed = [], 0, []
        for unit in batch["units"]:
            cycle = unit["cycle"]
            failed = any(a.get("outcome") == "FAIL" for a in unit["attempts"])
            ended = self._end_load(
                order, unit, cycle["last"]["outcome"] if _current_cycle_settled(cycle)
                else "FAIL" if failed and unit["outcome"] != "OUTCOME_UNKNOWN" else unit["outcome"])
            changed += ended
            unused = (ended and order[ended[0]]["result"] == work_orders.NOT_PROCESSED
                      if order.get("handler") else not cycle["settled"])
            attempts += unit_statistics(unit)["attempts"] - (
                cycle["settled"] + cycle["retry_attempts"])
            if _uncounted(cycle):
                results.append(cycle["last"]["outcome"].lower())
                attempts += cycle["last"]["attempts"]
                cycle["counted"] = cycle["settled"]
            if _current_cycle_settled(cycle):
                results += ["blocked"] if ended and unused else []
                continue
            if unit["outcome"] == "OUTCOME_UNKNOWN":
                results.append("unknown")
            elif failed:
                results.append("fail")  # its Retry never started, but it used its IC
            elif unused:
                results.append("blocked")
        work_orders.count(order, results, attempts)
        counted = self._order_event(order, "WORK_ORDER.COUNTED", "counts", *changed)
        met = self._order_met(order)
        return ([counted] if changed or not met else []) + ([met] if met else [])

    def _order_met(self, order: dict[str, Any]) -> dict[str, Any] | None:
        if (order["counts"]["pass"] < order["target_quantity"]
                or self._order_use(order["work_order_id"])[2] or self._occupied(order)):
            return None
        return self._end_order(order, "COMPLETED")

    @staticmethod
    def _occupied(order: Mapping[str, Any]) -> bool:
        return any(order[key]["state"] != "EMPTY" for key in work_orders.site_keys(order))

    def _reserve(self, batch: Mapping[str, Any], plan: Mapping[str, Any]) -> str | None:
        """Why this Site may not start a unit for its order, or None (lock
        held). The caller records the attempt under the same lock, which is
        what holds the quota; RUN.INTENT makes it durable before the Job."""
        reference = batch.get(ORDER_KEY)
        if not reference:
            return None
        order = self._orders[reference["work_order_id"]]
        block = work_orders.quota_block(
            order, *self._order_use(reference["work_order_id"])[:2])
        if block is not None:
            return block
        assets = plan["resource"]["resource_set_sha256"]
        if order["resource_set_sha256"] is None:
            # The first unit fixes the assets; the line precedes its RUN.INTENT.
            order["resource_set_sha256"] = assets
            self._emit_locked([self._order_event(order, "WORK_ORDER.ASSETS",
                                                 "resource_set_sha256")])
        return None if order["resource_set_sha256"] == assets else "WORK_ORDER_ASSET_CHANGED"

    def _order_of_batch(self, body: Mapping[str, Any], targets: Iterable[Mapping[str, Any]],
                        plan_body: Mapping[str, Any], parsed: Mapping[str, Any],
                        caller: Machine | None) -> dict[str, Any] | None:
        """The order a Batch names, after every check; None for a Batch
        without one, which may not touch a Site of an open order."""
        wanted = {(t["ppu_alias"], site) for t in targets for site in t["site_ids"]}
        if ORDER_KEY not in body:
            self._require_free_sites(wanted)
            return None
        reference = body[ORDER_KEY]
        named = reference.get("work_order_id") if isinstance(reference, Mapping) else None
        order = self._orders.get(named) if type(named) is str else None
        # A Handler session loads its Sites one by one, each with its own event.
        handler = order is not None and order.get("handler")
        keys = ORDER_KEYS - {"load_seq"} if handler else ORDER_KEYS
        if (not isinstance(reference, Mapping) or set(reference) != keys
                or type(named) is not str
                or any(type(reference[key]) is not int or reference[key] < 1
                       for key in keys - {"work_order_id"})
                or {"repeat", "replace_ic_before_next_cycle"} & set(body)):
            raise ProgrammingError(400, "invalid_request",
                                   "work_order requires work_order_id, revision and, without a "
                                   "Handler, load_seq; such a Batch has no repeat")
        if order is None or not owned(order, caller):
            raise work_orders.refused("work_order_not_found", "no such open Work Order", 404)
        if order["state"] != "OPEN":
            raise work_orders.refused("work_order_ended", "this Work Order has ended")
        if reference["revision"] != order["revision"]:
            raise work_orders.refused("work_order_revision_stale",
                                      f"the Work Order is at revision {order['revision']}")
        source = parsed["image"] if parsed["image"] is not None else parsed["archive"]
        frozen = plan_body.get("customer_route") or {}
        if (parsed["icpn"] != order["icpn"] or parsed["operations"] != order["operations"]
                or parsed["target_finalization"] != order["target_finalization"]
                or (plan_body.get("profile") or {}).get("snapshot_sha256")
                != order["profile_snapshot_sha256"]
                or (plan_body.get("route_id") or frozen.get("route_id")) != order.get("route_id")
                or frozen.get("route_sha256") != order.get("route_sha256")
                or source is None or hashlib.sha256(source).hexdigest() != order["source_sha256"]):
            raise work_orders.refused("work_order_binding_mismatch",
                                      "ICPN, operations, Profile, Route or firmware differ from the "
                                      "Work Order")
        if not wanted <= {(t["ppu_alias"], site) for t in order["targets"]
                          for site in t["site_ids"]}:
            raise work_orders.refused("work_order_site_mismatch",
                                      "a Site does not belong to the Work Order")
        aliases = {alias for alias, _ in wanted}
        if handler and len(aliases) != 1:
            raise work_orders.refused("handler_session_one_ppu", "a Handler session is one PPU", 400)
        if not handler and any(reference["load_seq"] <= order["load_seq"].get(alias, 0)
                               for alias in aliases):
            raise work_orders.refused("work_order_load_repeated",
                                      "load_seq must rise for each PPU; this load was sent before")
        block = work_orders.quota_block(order, *self._order_use(order["work_order_id"])[:2])
        # A socket that still holds an IC needs a session to be unloaded.
        if block is not None and not any(
                order[work_orders.site_key(*site)]["state"] != "EMPTY"
                for site in (wanted if handler else ())):
            raise work_orders.refused("work_order_quota_unavailable", block)
        return order

    def _require_free_sites(self, wanted: set[tuple[str, int]]) -> None:
        for order in self._orders.values():
            if order["state"] == "OPEN" and any(
                    (t["ppu_alias"], site) in wanted
                    for t in order["targets"] for site in t["site_ids"]):
                raise work_orders.refused(
                    "work_order_owns_site", "a Site belongs to an open Work Order")

    def _freeze_route(self, route_id: str) -> dict[str, Any]:
        try:
            return self.workflow.customer_routes.freeze(route_id)
        except CustomerRouteError as exc:
            raise ProgrammingError(422, "customer_route_unavailable", str(exc)) from exc

    def submit_work_order(self, body: Any, caller: Machine | None = None) -> dict[str, Any]:
        """Create an order or give it a new revision; the same statement again
        is answered with the order as it is now, also after its end."""
        targets = [dict(t) for t in parse_targets(body if isinstance(body, Mapping) else {})]
        stated = work_orders.parse(body, targets)
        if caller is not None and not caller.may_program(targets, stated["operations"]):
            raise ProgrammingError(403, "machine_scope_denied",
                                   "a PPU, Site or operation is outside the scope of this "
                                   "credential; nothing was started")
        if self.production_log is None:
            raise work_orders.refused("work_order_not_durable",
                                      "this Manager has no state directory", 503)
        order = self._find_order(stated["work_order_id"])
        with self._lock:
            order = self._orders.get(stated["work_order_id"], order)
            if order is not None and owned(order, caller) and work_orders.same_revision(
                    order, stated):
                return {"ok": True, "duplicate": True, "work_order": self._order_view(order)}
            self._require_control()
            if order is not None:
                return self._revise_order(order, stated, caller)
            if stated["revision"] != 1:
                raise work_orders.refused("work_order_not_found",
                                          "a new Work Order starts at revision 1", 404)
            wanted = {(t["ppu_alias"], site) for t in targets for site in t["site_ids"]}
            for alias in {alias for alias, _ in wanted}:
                self.workflow._require_commissioned(alias)
            ppu_class = batch_ppu_class({alias: self.workflow.ppu_class(alias)
                                         for alias, _ in wanted})
            mock, frozen = ppu_class == PPU_CLASS_MOCK, None
            routes = [route for route in self.workflow.routes_for(mock=mock)
                      if stated["route_id"] in (None, route.route_id)]
            if is_customer(stated["route_id"]):
                frozen = self._freeze_route(stated["route_id"])
                routes = [parse_frozen(frozen)]
                for alias in {alias for alias, _ in wanted}:
                    self.workflow.refuse_customer_route(routes[0], alias)
            if not any(route.icpn == stated["icpn"] for route in routes):
                raise ProgrammingError(422, "programming_route_not_found",
                                       "no Programming Route declares this IC")
            if stated.get("handler") and ppu_class != PPU_CLASS_MOCK:
                raise work_orders.refused("handler_requires_mock", NO_ELECTRICAL_PROOF)
            profile = stated["profile"] and self.workflow.profiles.freeze(
                stated["profile"], icpn=stated["icpn"],
                target_finalization=stated["target_finalization"])
            self._require_free_sites(wanted)
            if any(batch["outcome"] is None and (unit["ppu_alias"], unit["site_id"]) in wanted
                   for batch in self._batches.values() for unit in batch["units"]):
                raise work_orders.refused("programming_batch_in_progress",
                                          "a Batch still runs on a Site of this Work Order")
            order = {**stated, "state": "OPEN", "ppu_class": ppu_class,
                     "profile_snapshot_sha256": profile and profile["snapshot_sha256"],
                     "route_sha256": frozen and frozen["route_sha256"],
                     "resource_set_sha256": None, "load_seq": {},
                     "counts": dict.fromkeys(work_orders.COUNTS, 0),
                     "created_at": _now(), "ended_at": None,
                     **({"submitted_by": caller.actor} if caller else {}),
                     **{key: work_orders.empty_site() for key in work_orders.site_keys(stated)}}
            record = work_orders.view(order, 0, 0)
            self._emit_locked([self._order_event(order, "WORK_ORDER.ACCEPTED", new=order,
                                                 record=record)], barrier=True)
            self._orders[order["work_order_id"]] = order
            # A file somebody removed could have named this ID before.
            return {"ok": True, "duplicate": False, "work_order": record,
                    "history_missing_files": self._missing_files(None)}

    def _revise_order(self, order: dict[str, Any], stated: Mapping[str, Any],
                      caller: Machine | None) -> dict[str, Any]:
        if not owned(order, caller) or not work_orders.same_binding(order, stated):
            raise work_orders.refused("work_order_conflict",
                                      "this ID is in use with another binding; use a new "
                                      "Work Order")
        if order["state"] != "OPEN":
            raise work_orders.refused("work_order_ended", "this Work Order has ended")
        if stated["revision"] != order["revision"] + 1:
            raise work_orders.refused("work_order_revision_stale",
                                      f"the Work Order is at revision {order['revision']}")
        running, unresolved, _ = self._order_use(order["work_order_id"])
        if stated["target_quantity"] < order["counts"]["pass"] + running + unresolved:
            raise work_orders.refused("work_order_target_too_low",
                                      "more units are already good, running or UNKNOWN")
        fields = ("revision",) + work_orders.QUANTITY
        order.update({name: stated[name] for name in fields})
        met = self._order_met(order)
        self._emit_locked([self._order_event(
            order, "WORK_ORDER.REVISED", *fields,
            record=work_orders.view(order, running, unresolved))]
            + ([met] if met else []), barrier=True)
        return {"ok": True, "duplicate": False, "work_order": self._order_view(order)}

    def work_orders(self, order_id: str | None = None,
                    caller: Machine | None = None) -> dict[str, Any]:
        if order_id is None:
            with self._lock:
                return {"ok": True, "work_orders": [
                    self._order_view(order) for order in self._orders.values()
                    if order["state"] == "OPEN" and work_orders.readable(order, caller)]}
        order = self._find_order(order_id)
        if order is None or not work_orders.readable(order, caller):
            raise ProgrammingError(404, "work_order_not_found", "no such Work Order")
        with self._lock:
            return {"ok": True, "work_order": self._order_view(order)}

    def handler_event(self, order_id: str, body: Any, caller: Machine | None) -> dict[str, Any]:
        """One message of the order's Handler, whatever carried it. It only
        changes the state of one socket; the lane of the Site starts the Job,
        through every gate. The same message again changes nothing."""
        name = body.get("event") if isinstance(body, Mapping) else None
        if type(name) is not str or name not in work_orders.EVENTS:
            raise ProgrammingError(400, "invalid_request", "event is "
                                   f"{work_orders.READY} or {work_orders.UNLOADED}")
        order = self._find_order(order_id)
        with self._lock:
            if order is None or not work_orders.readable(order, caller):
                raise ProgrammingError(404, "work_order_not_found", "no such Work Order")
            if caller is None or caller.credential_id != order.get("handler"):
                raise ProgrammingError(403, "handler_credential_required",
                                       "only the Handler this Work Order names may report its "
                                       "events; nothing was done")
            ready = name == work_orders.READY
            key, site = work_orders.parse_site_message(
                body, order, {"event": str, **({"load_seq": int} if ready else {})})
            alias, number = body["ppu_alias"], body["site_id"]
            if not caller.may_program([{"ppu_alias": alias, "site_ids": [number]}],
                                      order["operations"]):
                raise ProgrammingError(403, "machine_scope_denied", "this Site or an operation is "
                                       "outside the scope of this credential; nothing was done")
            current = body["cycle_id"] == site["cycle_id"]
            if (current and site["state"] != "EMPTY" and body["load_seq"] == site["load_seq"]
                    if ready else body["cycle_id"] == site["previous"]):
                return {"ok": True, "duplicate": True,
                        "site": self._handler_view(order, alias, number)}
            if not current or (ready and site["state"] != "EMPTY"):
                raise work_orders.stale(site)
            self._require_control()
            events = None
            if ready:
                if body["load_seq"] <= site["load_seq"]:
                    raise work_orders.refused("handler_load_seq_not_rising",
                                              f"the last load_seq was {site['load_seq']}")
                live = self._live_unit(alias, number)
                if live is None or live[0]["stop_requested"]:
                    raise work_orders.refused("handler_session_not_open",
                                              "no session of this Work Order takes this Site")
                order[key] = {**site, "state": "LOADED", "load_seq": body["load_seq"],
                              "since": work_orders._now()}
            elif site["state"] == "TERMINAL" and site["cycle_id"] in self._released:
                events = self._empty_site(order, key)
            else:
                if site["state"] != "EMPTY" and "alarm" not in site:
                    order[key] = {**site, "alarm": "UNLOAD_REPORTED_WITHOUT_RELEASE"}
                    self._emit_locked([self._order_event(order, "WORK_ORDER.HANDLER_ALARM", key,
                                                         severity="ERROR")], barrier=True)
                raise work_orders.refused("handler_unload_not_permitted",
                                          f"the Site is {site['state']} and was not released")
            events = events or [self._order_event(order, "WORK_ORDER.PRESENTATION_READY", key)]
            self._emit_locked(events, barrier=len(events) > 1)
            return {"ok": True, "duplicate": False,
                    "site": self._handler_view(order, alias, number)}

    def _empty_site(self, order: dict[str, Any], key: str, name: str = "UNLOAD_ACKNOWLEDGED",
                    **extra: Any) -> list[dict[str, Any]]:
        """The socket is empty and gets a new one-time number (lock held)."""
        self._released.pop(order[key]["cycle_id"], None)
        order[key] = work_orders.empty_site(order[key])
        event = self._order_event(order, f"WORK_ORDER.{name}", key, **extra)
        met = self._order_met(order)
        return [event] + ([met] if met else [])

    def clear_site(self, order_id: str, body: Any, caller: Machine | None = None) -> dict[str, Any]:
        """The Owner states that a person emptied the socket. It changes no
        result, count or UNKNOWN and proves nothing about the PPU: the next Job
        needs a session, whose Reservation the PPU grants on its own proof."""
        order = self._find_order(order_id)
        if caller is not None or order is None:
            raise ProgrammingError(404, "work_order_not_found", "no such Work Order")
        with self._lock:
            key, site = work_orders.parse_site_message(body, order, {"clear": str, "reason": str})
            alias, number = body["ppu_alias"], body["site_id"]
            if body["clear"] != "SITE_CLEARED" or not work_orders._text(body["reason"], 200):
                raise ProgrammingError(400, "invalid_request", "clear=SITE_CLEARED and a reason "
                                       "of 1 to 200 printable characters are required")
            if body["cycle_id"] == site["previous"]:
                return {"ok": True, "duplicate": True,
                        "site": self._handler_view(order, alias, number)}
            if body["cycle_id"] != site["cycle_id"] or site["state"] not in ("TERMINAL", "HELD"):
                raise work_orders.stale(site)
            if ((site["state"] == "HELD" and self._live_unit(alias, number))
                    or any(_unknown_unacknowledged(unit) for batch in self._batches.values()
                           for unit in batch["units"]
                           if (unit["ppu_alias"], unit["site_id"]) == (alias, number))):
                raise work_orders.refused("site_not_clearable", "a Job may still run or its "
                                          "OUTCOME_UNKNOWN is not acknowledged")
            self._require_control()
            self._emit_locked(self._empty_site(order, key, "SITE_CLEARED", severity="WARN", record={
                "type": "site_cleared", "work_order_id": order_id, "ppu_alias": alias,
                "site_id": number, **site, "clear_reason": body["reason"], "actor": "owner",
                "at": _now()}), barrier=True)
            return {"ok": True, "duplicate": False,
                    "site": self._handler_view(order, alias, number)}

    def close_work_order(self, order_id: str, body: Any,
                         caller: Machine | None = None) -> dict[str, Any]:
        """End an order before its target; its Sites are free again."""
        if body != {"close": "CLOSE_WORK_ORDER"}:
            raise ProgrammingError(400, "invalid_request", "close requires close=CLOSE_WORK_ORDER")
        order = self._find_order(order_id)
        if order is None or not owned(order, caller):
            raise ProgrammingError(404, "work_order_not_found", "no such Work Order")
        with self._lock:
            if order["state"] == "OPEN":
                _, unresolved, unfinished = self._order_use(order_id)
                if unresolved or unfinished or self._occupied(order):
                    raise work_orders.refused(
                        "work_order_in_use", "a Batch still runs, an UNKNOWN unit is not "
                        "acknowledged or a socket is not empty")
                self._require_control()
                self._emit_locked([self._end_order(order, "CLOSED")], barrier=True)
            return {"ok": True, "work_order": self._order_view(order)}

    def _acknowledge_units(self, batch: dict[str, Any], units: Iterable[dict[str, Any]],
                           detail: str) -> list[dict[str, Any]]:
        """Mark these Sites' last attempts acknowledged; the last one closes a
        finished Batch (the caller appends the events, lock held)."""
        events = []
        for unit in units:
            if unit["attempts"][-1].get("acknowledged") is not True:
                unit["attempts"][-1]["acknowledged"] = True
                events.append(self._unit_event(batch, unit, "SITE.UNKNOWN_ACKNOWLEDGED", detail,
                                               fields=("attempts",)))
        if batch.get("state") == "finished" and not any(
                map(_unknown_unacknowledged, batch["units"])):
            events.append(self._batch_event(batch, "BATCH.UNKNOWN_ACKNOWLEDGED",
                                            _batch_detail(batch)))
        return events

    def acknowledge(self, alias: str, run_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        """The operator's acknowledgement of an OUTCOME_UNKNOWN Run, kept on
        its Batch too: the Run may leave bounded memory at any time after."""
        with self._lock:
            answer = self.workflow.acknowledge(alias, run_id, body)
            events = []
            for batch in self._batches.values():
                owned = [unit for unit in batch["units"] if unit["ppu_alias"] == alias
                         and (unit.get("attempts") or [{}])[-1].get("run_id") == run_id]
                if owned and batch["batch_id"] not in self._closed:
                    events += self._acknowledge_units(batch, owned, f"RUN {run_id}")
            self._emit_locked(events, barrier=True)
            return answer

    def _shared_block(self):
        from .shared_control import shared_control_reason
        return shared_control_reason(self.shared_control_gate)

    def _platform_block(self, alias: str, *,
                        evidence: dict[str, Any] | None = None) -> tuple[str, str] | None:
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
            if evidence is not None and self.platform_gate_evidence is not None:
                return self.platform_gate_evidence(
                    alias, evidence=evidence, platform=self.workflow._batch_platform_proof(alias, evidence))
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
            # This coordinator admits at most one active Batch per PPU.
            # Carry its exact owner across readiness I/O: a healthy peer may
            # acquire the lease while this Site's HTTP response is delayed.
            owner = next((batch["batch_id"] for batch in self._batches.values()
                          if batch["outcome"] is None and any(
                              t["ppu_alias"] == alias for t in batch["targets"])), None)
            for batch in self._batches.values():
                for unit in batch["units"]:
                    if (unit["ppu_alias"] != alias or not _unknown_unacknowledged(unit)
                            or not unknown_blocks(unit["site_id"], batch["batch_id"], site, owner)):
                        continue
                    attempts = unit.get("attempts") or []
                    run = self._run_of(alias, attempts[-1] if attempts else None)
                    # An absent Run answer cannot clear a durable Batch unknown.
                    if run is None or not run.get("acknowledged"):
                        return TARGET_NOT_READY, "OUTCOME_UNKNOWN_UNRESOLVED"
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
            platform_evidence: dict[str, Any] = {}
            platform = self._platform_block(alias, evidence=platform_evidence)
            if platform is not None:
                return platform
            site_block = self._site_block(alias, site, evidence=evidence)
            if site_block is None and evidence is not None:
                evidence.update(platform_evidence)
            return site_block
        finally:
            if started is not None:
                _m0_timing("manager_admission", ppu_alias=alias, site_id=site,
                           duration_ms=round((self.monotonic() - started) * 1000, 3))

    def reconcile_start(self, start_id: str,
                        caller: Machine | None = None) -> dict[str, Any]:
        """Read-only: what became of the Start that carried ``start_id``."""
        def find_batch(wanted: str) -> dict[str, Any] | None:
            with self._lock:
                for batch in self._batches.values():
                    if batch.get("start_id") == wanted:
                        return self._view(batch)
            return None
        return self.workflow.reconcile_start(start_id, find_batch, caller)

    def status_batch(self, batch_id: str, *, observation: bool = False,
                     caller: Machine | None = None) -> dict[str, Any]:
        # Preserve coordinator -> workflow order and one consistent snapshot.
        with self._lock.observe(), self.workflow._lock:
            return {"ok": True, "batch": self._view(
                self._get(batch_id, caller), observation=observation)}

    def request_stop_batch(self, batch_id: str,
                           body: Mapping[str, Any] | None = None,
                           caller: Machine | None = None) -> dict[str, Any]:
        """Stop queuing. Never cancels, resets or releases anything on the PPU."""
        if body is not None and dict(body) != {"stop": STOP_TOKEN}:
            raise ProgrammingError(400, "invalid_request",
                                   f"stop requires stop={STOP_TOKEN}")
        with self._lock:
            batch = self._get(batch_id, caller)
            if batch["outcome"] is None and not batch["stop_requested"]:
                batch["stop_requested"] = True
                batch["updated_at"] = _now()
                self._emit_locked([self._batch_event(batch, "BATCH.STOP", "STOP REQUESTED",
                                                     severity="WARN")], barrier=True)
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
                or not actor.isprintable() or actor.startswith(ACTOR_PREFIX)):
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
                cycle.update(continued_seq=seq, last_continue=event)
                batch["updated_at"] = _now()
                # B4: the Continue is durable before the lane may act on it.
                self._emit_locked([self._history_event(
                    batch, unit, "BATCH.CONTINUE", event, fields=("cycle",))], barrier=True)
            except Exception as exc:  # noqa: BLE001 - reported as a refusal
                cycle["continued_seq"], cycle["last_continue"] = previous
                raise ProgrammingError(503, "manager_shared_control_failure",
                                       self._control_failure
                                       or f"BATCH_JOURNAL_{type(exc).__name__}") from exc
            return {"ok": True, "duplicate": False, "batch": self._view(batch)}

    def cycle_records(self, batch_id: str, offset: int = 0, limit: int = 100,
                      caller: Machine | None = None) -> dict[str, Any]:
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
            retained = batch is not None
        if retained and not owned(batch, caller):
            self._get(batch_id, caller)  # the existing missing-Batch error
        if not retained:
            # A pruned Batch (or one with no Cycle History yet) is read from
            # Production History - the same records, never a second copy.
            history = self._read_history(
                lambda r, _at: r.get("batch_id") == batch_id and owned(r, caller))
            if batch is None and not history:
                self._get(batch_id, caller)  # preserve the existing missing-Batch error
            total = len(history)
            page = [(seq, record) for seq, record in enumerate(history)
                    if offset <= seq < offset + limit]
            batch, missing = batch or {}, self._missing_files(None)
        else:
            (total, page), missing = self._ledger_page(batch_id, offset, limit), []
        # planned_cycles serves Production History; the page omits it.
        records = [{**{key: value for key, value in record.items() if key != "planned_cycles"},
                    "seq": seq} for seq, record in page if record is not None]
        return {"ok": True, "batch_id": batch_id,
                "ppu_class": batch.get("ppu_class") or PPU_CLASS_UNKNOWN,
                "total": total, "offset": offset,
                "next_offset": offset + len(page), "records": records,
                # Never a silent gap: a record or a file that is gone.
                "missing_records": len(page) - len(records), "missing_files": missing}

    # ---------------------------------------------------------------- execution
    def _execute(self, batch: dict[str, Any], plan_body: Mapping[str, Any],
                 preparation: BatchPreparation) -> None:
        try:
            self._run_units(batch, plan_body, preparation)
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
            self._staged = []
        ended: list[dict[str, Any]] = []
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
                    self._settle_cycle(batch, unit, outcome, run.get("reason"), run,
                                       persist=False)
                    if cycle["settled"] < cycle["planned"]:
                        outcome = None
                elif outcome == "BLOCKED" and cycle["settled"]:
                    outcome = None
                outcome, _why = self._conclude(unit, outcome, None)
                cycle["state"] = "ENDED"
                unit.update(status=_unit_status(outcome, stopped=outcome is None),
                            outcome=outcome, reason=f"SHARED_CONTROL_FAILURE_{reason}",
                            failure_domain=SHARED_CONTROL_FAILURE)
                ended.append(unit)
        with self._lock:
            events = self._staged + [self._unit_event(batch, unit, "SITE.ENDED", _site_detail(unit),
                                                      fields=("cycle", "attempts"))
                                     for unit in ended]
            self._staged = []
        self._finish(batch, f"SHARED_CONTROL_FAILURE_{reason}", events)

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

    def _finish(self, batch: dict[str, Any], reason: str | None,
                events: Iterable[dict[str, Any]] = ()) -> None:
        outcome = aggregate_outcome(batch["units"])
        changes = {
            "state": "finished", "outcome": outcome,
            "finished_at": self._terminal_time(batch),
            "execution_status": "STOPPED" if batch["stop_requested"] else "COMPLETED",
            "reason": batch_reason(batch["units"], outcome, reason),
        }
        try:
            with self._lock:
                events = list(events)
                for unit in batch["units"]:
                    if unit.get("outcome") in {"OUTCOME_UNKNOWN", "BLOCKED"}:
                        events.append(self._history_event(batch, None, "SITE.TERMINAL", {
                            "type": "run_terminal", "batch_id": batch["batch_id"],
                            "ppu_alias": unit["ppu_alias"], "site_id": unit["site_id"],
                            "outcome": unit["outcome"], "reason": unit.get("reason"),
                            "attempts": unit.get("attempts", []),
                            "finished_at": changes["finished_at"]}))
                batch.update(changes, updated_at=_now())
                start = self.workflow.settle_start(batch.get("start_id"), outcome,
                                                   changes["reason"])
                # B7: the Batch end, its Sites' history, its Work Order's
                # counts and the start's outcome in one durable group.
                events += self._count_order(batch)
                self._emit_locked(events + ([start] if start else []) + [self._batch_event(
                    batch, "BATCH.FINISHED", _batch_detail({**batch, **changes}),
                    severity="WARN" if outcome == "PASS" and unreleased_ppus(batch) else None,
                    category="DAT")], barrier=True)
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
            self._emit_locked([self._unit_event(batch, unit, "SITE.SKIPPED", f"{status} {reason}")])

    def _dispatch_block(self, batch: Mapping[str, Any], alias: str, *,
                        storage: bool = True) -> str | None:
        """Called with the journal lock at every new attempt boundary.
        ``storage=False`` is only for a lane that waits and starts nothing."""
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
        if storage and self.workflow.storage_refusal() is not None:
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

    def _run_units(self, batch: dict[str, Any], plan_body: Mapping[str, Any],
                   preparation: BatchPreparation) -> None:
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
                    self._emit_locked([self._unit_event(
                        batch, unit, "SITE.ENDED", _site_detail(unit),
                        fields=("cycle", "attempts"))])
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
        # Batch-once immutable preparation (WO-2 F2 M2), made before acceptance
        # and shared by every lane of this Batch run and by none other. It
        # carries no PPU state.
        mock = preparation.mock
        # The Job requirement the loaded FPGA Image must satisfy (ADR-0004).
        operations = (list(plan_body["operations"]) if "operations" in plan_body
                      else [plan_body["operation"]])
        owner_id = batch["batch_id"]
        blocks: dict[str, tuple[str, str]] = {}
        self._reservation_blocks[owner_id] = blocks
        prepared = preparation.prepared
        resource, resource_sha, bundle, _, _ = prepared.resources
        # The one Set each PPU must keep Active once its FPGA Image was accepted.
        fpga_sets: dict[str, str] = {}
        reserved: list[str] = []
        # Per PPU: start of the last request that acquired or renewed, next renewal.
        held: dict[str, float] = {}
        renew_at: dict[str, float] = {}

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
                    self._release_resource(batch, held_alias)
                self._reservation_blocks.pop(owner_id, None)
                raise _SharedControlFailure(
                    f"SITE_AUTHORITY_UNJUDGEABLE_{type(exc).__name__}") from exc

        def change_block(alias: str) -> tuple[str, str] | None:
            """Asked only right before the PPU's Resources or FPGA Image change."""
            read: dict[str, Any] = {}
            return (self._platform_block(alias, evidence=read)
                    or self.workflow.programmer_block(alias, prepared.route, read.get("platform"),
                                                      prepared.parsed["programmer"]))

        observed: dict[str, tuple | None] = {}
        broken = threading.Event()

        # U1: every PPU's Resources are made Active (or found Active) BEFORE
        # any Reservation, so no Reservation waits on another PPU's B3. The
        # PPUs do this side by side (#1774); each one still does its own steps
        # in order, once, and every answer is in before the first Reservation.
        def prepare(target: Mapping[str, Any]) -> None:
            alias = target["ppu_alias"]
            if broken.is_set():
                return  # a shared failure: no PPU starts any more
            site = next((site for site in target["site_ids"] if self.workflow._unknown_latched(
                alias, site, owner_id) is None), None)
            if site is None:
                blocks[alias] = (TARGET_NOT_READY, "OUTCOME_UNKNOWN_UNRESOLVED")
                return
            if batch["stop_requested"]:
                # Stop queuing: start no Platform mutation. The lanes report
                # the stop exactly as they always have.
                return
            steps: list[dict[str, Any]] = []

            def record_step(name: str, result: str, _steps=steps, **detail: Any) -> None:
                _steps.append({"step": name, "result": result, "at": _now(), **detail})

            fpga_load = False
            try:
                activated = self.workflow.activate_batch_resource(
                    alias, prepared, site, step=record_step, owner_id=owner_id,
                    platform_block=lambda alias=alias: change_block(alias))
                if resource["fpga_package"] is not None:
                    fpga_sets[alias] = (activated[0]["asset_set_sha256"] if activated
                                        else bundle.archive_sha256)
                if not mock:
                    # ADR-0004: the loaded FPGA Image must fit this Batch's
                    # Sites and operations before any Reservation.
                    fpga_load = self.workflow.resolve_batch_fpga(
                        alias, target["site_ids"], operations, step=record_step,
                        expected_asset_set_sha256=fpga_sets.get(alias),
                        platform_block=lambda alias=alias: change_block(alias))
                # A switch re-admits every Site: the Reservation re-reads identity.
                observed[alias] = None if fpga_load else activated
            except Exception as exc:
                refuse(alias, exc)
            finally:
                # B1 or an FPGA decision other than a plain reuse was reached:
                # keep its evidence whatever followed. A reuse alone changed
                # nothing on the Platform and records no activation.
                if steps and not (len(steps) == 1 and steps[0]["step"] == "FPGA_RESOLVE"
                                  and steps[0]["result"] == "PASS"):
                    done = alias in observed
                    with self._lock:
                        batch.setdefault("resource_activation", {})[alias] = {
                            "steps": steps, "fpga_load": fpga_load,
                            "result": "PASS" if done else "BLOCKED",
                            "reason": None if done else blocks.get(
                                alias, (None, "SHARED_CONTROL_FAILURE"))[1]}
                        batch["updated_at"] = _now()
                        self._emit_locked([self._batch_event(
                            batch, "BATCH.RESOURCE_ACTIVATION",
                            f"PPU {alias} {'PASS' if done else 'BLOCKED'}",
                            severity="INFO" if done else "WARN", category="PPU")])

        def prepare_or_stop(target: Mapping[str, Any]) -> None:
            try:
                prepare(target)
            except BaseException:
                broken.set()
                raise

        with ThreadPoolExecutor(max_workers=min(MAX_PREPARING_PPUS, len(batch["targets"])),
                                thread_name_prefix="plasma-batch-prepare") as pool:
            preparing = [pool.submit(prepare_or_stop, target) for target in batch["targets"]]
        # All have ended: a step that was already sent is settled and recorded.
        for future in preparing:
            future.result()
        for target in batch["targets"]:
            alias = target["ppu_alias"]
            if alias in blocks:
                continue
            asked = time.monotonic()
            try:
                self.workflow.begin_batch_resource(alias, owner_id, resource_sha,
                                                   target["site_ids"][0],
                                                   observed=observed.get(alias),
                                                   dispatch_sites=len(target["site_ids"]),
                                                   expected_asset_set_sha256=fpga_sets.get(alias))
                reserved.append(alias)
                held[alias], renew_at[alias] = asked, asked + RENEW_EVERY_S
            except Exception as exc:
                refuse(alias, exc)

        def renewed(alias: str, asked: float, future: Future) -> None:
            """One lost answer is not a lost Reservation (#1918): the PPU keeps it
            for its own ``ttl_s``, so ask again until just before that. Every
            refusal or untrusted answer still ends the dispatch at once, and the
            PPU itself checks the token of every Job."""
            try:
                future.result()
            except (PPUTransportError, TimeoutError, ConnectionError):
                if time.monotonic() + RENEW_AGAIN_S < (
                        held[alias] + self.workflow.batch_resource_hold_s(alias, owner_id)):
                    renew_at[alias] = time.monotonic() + RENEW_AGAIN_S
                    return
            except Exception:
                pass
            else:
                held[alias], renew_at[alias] = asked, asked + RENEW_EVERY_S
                return
            blocks[alias] = (TARGET_NOT_READY, "RESOURCE_RESERVATION_LOST")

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
            # Renewals have their own threads: a PPU that does not answer holds
            # up neither the lanes nor the renewal of another PPU.
            with (ThreadPoolExecutor(max_workers=max(1, len(reserved)),
                                     thread_name_prefix="plasma-batch-renew") as renewer,
                  ThreadPoolExecutor(max_workers=len(lanes),
                                     thread_name_prefix="plasma-batch-lane") as pool):
                try:
                    pending = {pool.submit(advance, *lane): lane for lane in lanes}
                    renewing: dict[Future, tuple[str, float]] = {}
                    while pending:
                        now = time.monotonic()
                        asking = {alias for alias, _ in renewing.values()}
                        idle = [alias for alias in reserved
                                if alias not in blocks and alias not in asking]
                        for alias in idle:
                            if now >= renew_at[alias]:
                                renewing[renewer.submit(self.workflow.renew_batch_resource,
                                                        alias, owner_id)] = (alias, now)
                        due = [renew_at[alias] - now for alias in idle if now < renew_at[alias]]
                        ready, _ = wait([*pending, *renewing], timeout=min(due, default=RENEW_EVERY_S),
                                        return_when=FIRST_COMPLETED)
                        for future in ready:
                            if future in renewing:
                                renewed(*renewing.pop(future), future)
                                continue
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
            self._release_resource(batch, alias)
        self._reservation_blocks.pop(owner_id, None)
        if failure is not None:
            raise _SharedControlFailure(failure)
        self._finish(batch, RELEASE_NOT_CONFIRMED if unreleased_ppus(batch) else None)

    def _release_resource(self, batch: dict[str, Any], alias: str) -> None:
        """One release request; its result becomes durable with BATCH.FINISHED."""
        entry = {"result": "RELEASED", "reason": None, "detail": None}
        try:
            self.workflow.end_batch_resource(alias, batch["batch_id"])
        except Exception as exc:  # noqa: BLE001 - recorded, never resent
            entry = {"result": "NOT_CONFIRMED", "detail": str(exc)[:300],
                     "reason": exc.code.upper() if isinstance(exc, ProgrammingError)
                     else type(exc).__name__}
        with self._lock:
            batch.setdefault("resource_release", {})[alias] = entry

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
                        # The loads of one Work Order may be one Batch each: they
                        # share its first good sync while the PPU keeps running.
                        order_id = (batch.get(ORDER_KEY) or {}).get("work_order_id")
                        epoch = session["reservation"].get("epoch")
                        with self._lock:
                            known = self._order_syncs.get((order_id, alias))
                        if known is not None and known[0] == epoch:
                            observation = {**known[1], "reused": True}
                        else:
                            observation = self.workflow.pre_start_time_sync(
                                alias, batch["batch_id"], session["reservation"]["ppu_id"])
                            with self._lock:
                                self._order_syncs = {
                                    key: value for key, value in self._order_syncs.items()
                                    if (self._orders.get(key[0]) or {}).get("state") == "OPEN"}
                                if (order_id is not None and epoch is not None
                                        and observation["status"] in ("SYNCED", "CORRECTED")):
                                    self._order_syncs[order_id, alias] = epoch, observation
                    with self._lock:
                        batch.setdefault("time_sync", {})[alias] = observation
                        batch["updated_at"] = _now()
                        self._emit_locked([self._batch_event(
                            batch, "BATCH.TIME_SYNC", _words(
                                f"PPU {alias}", observation.get("status"),
                                observation.get("reused") and "REUSED",
                                observation.get("service"),
                                observation.get("after_offset_ms") is not None
                                and f"OFFSET {observation['after_offset_ms']} ms",
                                observation.get("warning_code")),
                            category="SYS", severity="INFO")])
                except BaseException as exc:
                    time_sync.set_exception(exc)
                    raise
                else:
                    time_sync.set_result(observation)
            else:
                # The PPU-wide observation precedes every first Job. A warning
                # never changes a Site's Programming Admission or outcome.
                time_sync.result()
        order = self._orders.get((batch.get(ORDER_KEY) or {}).get("work_order_id"))
        handler = order is not None and bool(order.get("handler"))
        # A Site of a Handler session never waits for the first Cycle of a peer.
        first = not handler
        # Why the last Job of this Site was refused, after it was really sent.
        refused: str | None = None
        while True:
            if handler:
                stopped = yield from self._await_load(batch, unit, order)
                if stopped is not None:
                    return self._conclude(unit, None, _stop_reason(stopped, refused))
            outcome, reason = yield from self._run_cycle(
                batch, unit, plan_body, platform, platform_leader, first, preparation)
            first = False
            denied = outcome == "BLOCKED" and reason == SITE_DENIED_BEFORE_HARDWARE
            if outcome == "BLOCKED" and unit.get("attempts"):
                last = self._run_of(alias, unit["attempts"][-1])
                if last is not None and last["job_submission_count"]:
                    refused = reason
            elif outcome in ("PASS", "FAIL"):
                refused = None
            if handler and outcome not in ("PASS", "FAIL"):
                if outcome == "BLOCKED" and reason not in work_orders.QUOTA_BLOCKS:
                    self._withhold(batch, unit, order, reason)
                elif outcome == "OUTCOME_UNKNOWN":
                    with self._lock:
                        self._emit_locked([self._order_event(
                            order, "WORK_ORDER.SITE_HELD",
                            *self._end_load(order, unit, outcome, reason))])
                    return self._conclude(unit, outcome, reason)
                yield
                continue
            if outcome in ("PASS", "FAIL"):
                attempts = unit.get("attempts") or []
                run = self._run_of(alias, attempts[-1]) if attempts else None
                self._settle_cycle(batch, unit, outcome, reason, run)
                # Cycle ledger + Controller archive are durable: the lane has
                # consumed these Runs, so ordinary retention may prune them.
                self._release_attempt_runs(batch, unit.get("attempts") or [])
                if handler:
                    continue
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
                    return self._conclude(unit, None, _stop_reason(stopped, refused))
                continue
            return self._conclude(unit, outcome, _stop_reason(reason, refused))

    def _withhold(self, batch: dict[str, Any], unit: dict[str, Any], order: dict[str, Any],
                  reason: str | None) -> None:
        """This load gets no Job. Durable before anybody may unload it, so that
        its number can never be used again."""
        with self._lock:
            fields = self._end_load(order, unit, work_orders.NOT_PROCESSED, reason)
            work_orders.count(order, ["blocked"], 0)
            self._emit_locked([self._order_event(order, "WORK_ORDER.WITHHELD", "counts", *fields)],
                              barrier=True)

    def _await_load(self, batch: dict[str, Any], unit: dict[str, Any],
                    order: dict[str, Any]) -> Generator[None, None, str | None]:
        """Handler session, this Site only: None when a new load has its place
        in the quota as far as can be seen, else why the lane ends. A lane never
        ends by itself while an IC waits for its unloading."""
        alias, cycle, key = unit["ppu_alias"], unit["cycle"], _order_site(unit)
        read_due = storage_due = self.monotonic()
        while True:
            with self._lock:
                unit["status"] = AWAITING_HANDLER
                site, now = order[key], self.monotonic()
                storage = site["state"] == "LOADED" or now >= storage_due
                if storage:
                    storage_due = now + WAIT_STORAGE_CHECK_S
                block = self._dispatch_block(batch, alias, storage=storage)
                if site["state"] == "HELD" or alias in self._reservation_blocks[batch["batch_id"]]:
                    return block or "SITE_HELD"
                if site["state"] != "TERMINAL":
                    # No running unit can give this order another place.
                    block = block or work_orders.quota_block(order, 0, 0) or (
                        "SESSION_CYCLES_USED" if cycle["index"] >= cycle["planned"] else None)
                    if site["state"] == "EMPTY" and block is not None:
                        cycle["state"] = "ENDED"  # under this lock: no load comes after it
                        return block
                    if site["state"] == "LOADED" and block is not None:
                        self._withhold(batch, unit, order, block)
                    elif site["state"] == "LOADED" and work_orders.quota_block(
                            order, *self._order_use(order["work_order_id"])[:2]) is None:
                        before = list(unit["attempts"] or [])
                        if cycle["cycle_id"] != site["cycle_id"]:
                            self._begin_next_cycle(batch, unit, site["cycle_id"])
                        cycle["load_seq"], unit["status"] = site["load_seq"], "RUNNING"
                        break
            if site["state"] == "TERMINAL" and now >= read_due:
                if self.workflow.site_released(alias, unit["site_id"], batch["batch_id"]):
                    self._released[site["cycle_id"]] = now
                    read_due = now + RELEASE_READ_S
            yield
        # Only now: until the next Cycle is logged, a restart reads these Runs.
        self._release_attempt_runs(batch, before)
        return None

    def _await_continue(self, batch: dict[str, Any], unit: dict[str, Any],
                        why: str) -> Generator[None, None, str | None]:
        """Pause this lane only. None: continued; else why the session ended."""
        alias, cycle = unit["ppu_alias"], unit["cycle"]
        with self._lock:
            cycle.update(state=AWAITING_CONTINUE, wait_reason=why,
                         continue_seq=cycle["continue_seq"] + 1)
            unit["status"] = AWAITING_CONTINUE
            batch["updated_at"] = _now()
            self._emit_locked([self._unit_event(
                batch, unit, "CYCLE.AWAIT", f"AWAITING CONTINUE {cycle['continue_seq']} {why}",
                fields=("cycle",), severity="INFO")])
        storage_due = self.monotonic()
        while True:
            with self._lock:
                resumed = cycle["continued_seq"] == cycle["continue_seq"]
                # Always checked before resuming; a waiting lane needs it rarely.
                storage = resumed or self.monotonic() >= storage_due
                if storage:
                    storage_due = self.monotonic() + WAIT_STORAGE_CHECK_S
                block = self._dispatch_block(batch, alias, storage=storage)
                if block is None and resumed:
                    cycle.update(state="ACTIVE", wait_reason=None)
                    unit["status"] = "RUNNING"
                    batch["updated_at"] = _now()
                    self._emit_locked([self._unit_event(
                        batch, unit, "CYCLE.RESUMED", f"CONTINUE {cycle['continued_seq']}",
                        fields=("cycle",), severity="INFO")])
                    return None
            if block is not None:
                return block
            yield

    def _begin_next_cycle(self, batch: dict[str, Any], unit: dict[str, Any],
                          cycle_id: str | None = None) -> None:
        with self._lock:
            cycle = unit["cycle"]
            cycle.update(index=cycle["index"] + 1, cycle_id=cycle_id or secrets.token_hex(16))
            # The previous Cycle's attempts live in its segment record; the
            # counter moves with them in the same journal write.
            cycle["attempts_archived"] = (cycle.get("attempts_archived", 0)
                                          + len(unit.get("attempts") or []))
            unit["attempts"] = []
            batch["updated_at"] = _now()
            self._emit_locked([self._unit_event(
                batch, unit, "CYCLE.BEGIN", f"CYCLE {cycle['index']} {cycle['cycle_id']}",
                fields=("cycle", "attempts"), severity="INFO")])

    def _record_blocked_dispatch(self, batch: dict[str, Any], unit: dict[str, Any],
                                 reason: str | None,
                                 run: Mapping[str, Any] | None = None) -> None:
        with self._lock:
            attempts = unit.get("attempts") or []
            consumed = list(attempts)
            record = {
                "type": "blocked_dispatch", "batch_id": batch["batch_id"],
                "ppu_alias": unit["ppu_alias"], "site_id": unit["site_id"],
                "cycle_index": unit["cycle"]["index"], "cycle_id": unit["cycle"]["cycle_id"],
                "reason": reason, "attempts": [dict(a) for a in attempts],
                # The refused Job's evidence (SITE_DENIED_BEFORE_HARDWARE).
                **({"receipt": _receipt_summary(run)} if run is not None else {}),
                "at": _now()}
            unit["cycle"]["attempts_archived"] = (
                unit["cycle"].get("attempts_archived", 0) + len(attempts))
            unit["attempts"] = []
            batch["updated_at"] = _now()
            if attempts:
                event = self._history_event(batch, unit, "BATCH.BLOCKED_DISPATCH", record,
                                            fields=("cycle", "attempts"))
            else:
                event = self._unit_event(batch, unit, "CYCLE.BLOCKED", str(reason),
                                         fields=("cycle", "attempts"))
            self._emit_locked([event])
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
                    shared_evidence: dict[str, Any] = {}
                    verdict = self._platform_block(alias, evidence=shared_evidence)
                    platform.set_result((verdict, shared_evidence))
                verdict, shared_evidence = platform.result()
                with self._lock:
                    self._dispatch_block(batch, alias)
                if verdict is None:
                    verdict = self._site_block(alias, site, evidence=evidence)
                    if verdict is None:
                        evidence.update(shared_evidence)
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
                    if (number == 1 and release_deadline is not None
                            and self.monotonic() < release_deadline
                            and self.workflow.release_pending(alias, site, batch["batch_id"])):
                        # Still releasing: no Bundle is verified to wait.
                        verdict = (TARGET_NOT_READY, "SITE_NOT_READY_OR_BUSY")
                    elif site_verdict_fresh:
                        site_verdict_fresh = False
                        session = self.workflow._batch_session(alias, batch["batch_id"])
                        if "platform_reservation" in evidence and (
                                session is None or evidence["platform_reservation"] != (
                                    session["reservation"]["token"], session["reservation"]["epoch"])):
                            verdict = (TARGET_NOT_READY, "RESOURCE_RESERVATION_LOST")
                        else:
                            # Keep the canonical Gate (including current fleet trust).
                            # Only its already-proven remote status read is reusable.
                            verdict = self._platform_block(alias, evidence=evidence)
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
                        if exc.code == "bootstrap_authentication_unavailable":
                            with self._lock:
                                unit["failure_domain"] = TARGET_STATE_UNAVAILABLE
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
                block = self._reserve(batch, plan) if number == 1 else None
                if block is not None:
                    return "BLOCKED", block
                # Not logged here: R3. Only a Run whose RUN.INTENT is durable
                # can have reached the PPU, and that Run names this attempt
                # (CR07 job_key), so recovery never needs this record first.
                attempt["state"] = "starting"
                unit["attempts"].append(attempt)
                unit["status"] = "RUNNING"
                batch["updated_at"] = _now()
            try:
                with self._lock:
                    block = self._dispatch_block(batch, alias)
                    if block is not None:
                        attempt.update(state="finished", outcome="BLOCKED", reason=block)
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
                    execution_owner_id=batch["batch_id"],
                    job_key={**attempt["job_key"], "cycle_id": cycle["cycle_id"],
                             **({"reservation": {
                                 **batch[ORDER_KEY], "unit": cycle["cycle_id"],
                                 **({"load_seq": cycle["load_seq"]} if "load_seq" in cycle else {})}}
                                if batch.get(ORDER_KEY) else {})},
                    **mock_kwargs)["run"]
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
                self._emit_locked([self._unit_event(
                    batch, unit, "ATTEMPT.STARTED",
                    f"CYCLE {cycle['index']} ATTEMPT {number} RUN {started['run_id']}",
                    fields=("attempts",), severity="INFO")])
            run = started
            while run.get("outcome") is None:
                yield
                run = self.workflow.run_status(alias, started["run_id"])["run"]
            with self._lock:
                # The Run's own RUN.RESULT is the record; the attempt copy is
                # logged with the next attempt, the Cycle or the Site end.
                self._record_attempt(attempt, run)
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
                blocked = self.workflow.retry_block(alias, site, batch["batch_id"])
                if blocked is not None:
                    decision.update(eligible=False, reason=f"PPU_NOT_RELEASED_{blocked}")
                    final = f"RETRY_NOT_ELIGIBLE_PPU_NOT_RELEASED_{blocked}"
                else:
                    decision["decision"] = "RETRY"
                    final = None
            with self._lock:
                # Logged with the next attempt or the settled Cycle.
                attempt["retry"] = decision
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
