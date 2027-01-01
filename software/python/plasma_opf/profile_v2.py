"""Host-only, provider-neutral Programming Profile v2 and execution-plan contract.

This module does not admit a Bundle, execute a Provider, grant a Site lease,
control hardware or authorize any production use. The existing Runtime remains
the execution authority. In particular, a digest is identity, not approval.

Reused contracts (not duplicated here):
* the Job is the existing ``plasma.opf.job-image-binding.v1`` document; its
  ``operation`` (``programming`` + ordered E/P/V ``operations`` or an
  independent ``read``), ``range`` and ``site_id`` drive the Plan;
* the legal E/P/V list rule is ``bundle_v3.normalize_operations``;
* electrical facts stay in the frozen IC Support manufacturer baseline; a
  Profile only references it by ``baseline_id`` + canonical file SHA-256.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Mapping

from . import bundle_v3

PROFILE_SCHEMA = "plasma.programming-profile.v2"
EXECUTION_CAPABILITIES_SCHEMA = "plasma.opf.provider-execution-capabilities.v1"
HARDWARE_CAPABILITIES_SCHEMA = "plasma.opf.hardware-action-capabilities.v1"
PLAN_SCHEMA = "plasma.opf.execution-plan.v1"
MAX_PROFILE_BYTES = 16384
MAX_PLAN_BYTES = 32768
MAX_STEPS = 32
MAX_REGIONS = 16
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_EPV = bundle_v3.SEQUENCE_OPERATIONS
_EPVR = bundle_v3.OPERATIONS
JOB_KINDS = (bundle_v3.PROGRAMMING, "read")
# Requested end state after the last Provider segment. NO_RESET is always the
# default and always permitted; any other value needs the Profile to permit it
# AND an explicit Job request
# (docs/architecture/opf-target-finalization-controlled-run-todo.md).
FINALIZATIONS = bundle_v3.COMPLETION_POLICIES
DEFAULT_FINALIZATION = "NO_RESET"
# Hardware actions allowed after the finalizing segment, per requested state.
# A reset or power change there would contradict the requested end state
# (or, after NO_RESET, start the user application); powering off keeps NO_RESET true.
_AFTER_FINAL = {"NO_RESET": {"power.set:off"}, "RESET_HALT": set(), "RESET_RUN": set()}
# Observed target state reported by a Provider/Hardware after finalization.
OBSERVED_STATES = ("NOT_OBSERVED", "HALTED", "RUNNING", "UNKNOWN")
_FINAL_EXPECTS = {"RESET_HALT": "HALTED", "RESET_RUN": "RUNNING"}
_HARDWARE_ACTIONS = {
    "power.set": {"domain_id", "state"},
    "power.wait_good": {"domain_id", "timeout_ms"},
    "reset.set": {"reset_id", "state"},
    "signal.set": {"signal_id", "state"},
    "signal.read": {"signal_id"},
    "delay": {"duration_ms"},
}


class ProfileV2Error(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _need(condition: bool, code: str) -> None:
    if not condition:
        raise ProfileV2Error(code)


def _id(value: object, code: str) -> str:
    _need(type(value) is str and _ID.fullmatch(value) is not None, code)
    return value


def _sha(value: object, code: str) -> str:
    _need(type(value) is str and _SHA.fullmatch(value) is not None, code)
    return value


def _uint(value: object, code: str, *, positive: bool = False) -> int:
    _need(type(value) is int and (value > 0 if positive else value >= 0)
          and value < 1 << 64, code)
    return value


def _exact(obj: object, keys: set[str], code: str, optional: set[str] = frozenset()) -> dict:
    _need(type(obj) is dict and keys <= set(obj) and set(obj) <= keys | optional, code)
    return obj


def _ordered(raw: object, vocabulary: tuple[str, ...], code: str) -> list[str]:
    """Non-empty, unique, in vocabulary order."""
    _need(type(raw) is list and bool(raw) and all(type(x) is str for x in raw)
          and raw == [x for x in vocabulary if x in raw], code)
    return raw


def _epv(raw: object, code: str = "OPERATIONS_INVALID") -> list[str]:
    try:
        return bundle_v3.normalize_operations(raw)
    except bundle_v3.BundleBuildError as exc:
        raise ProfileV2Error(code) from exc


def _pairs(items: list[tuple[str, Any]]) -> dict:
    result: dict = {}
    for key, value in items:
        _need(key not in result, "DUPLICATE_JSON_FIELD")
        result[key] = value
    return result


def _json(value: Any, *, maximum: int) -> bytes:
    try:
        result = json.dumps(value, sort_keys=True, separators=(",", ":"),
                            ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, OverflowError, UnicodeError) as exc:
        raise ProfileV2Error("NON_JSON_VALUE") from exc
    _need(len(result) <= maximum, "DOCUMENT_TOO_LARGE")
    # A depth bound prevents an accidental or hostile deeply nested settings tree.
    def check(item: Any, depth: int) -> None:
        _need(depth <= 12, "JSON_DEPTH_EXCEEDED")
        if type(item) is dict:
            _need(len(item) <= 64 and all(type(k) is str and len(k) <= 128
                                          for k in item), "JSON_OBJECT_INVALID")
            for child in item.values():
                check(child, depth + 1)
        elif type(item) is list:
            _need(len(item) <= 128, "JSON_ARRAY_TOO_LONG")
            for child in item:
                check(child, depth + 1)
        elif type(item) is str:
            _need(len(item) <= 4096, "JSON_STRING_TOO_LONG")
        else:
            _need(item is None or type(item) in (bool, int, float), "NON_JSON_VALUE")
    check(value, 0)
    return result


def _input(value: Mapping[str, Any] | bytes | str) -> dict:
    if isinstance(value, (str, bytes)):
        _need(len(value) <= MAX_PLAN_BYTES, "DOCUMENT_TOO_LARGE")
        try:
            value = json.loads(value, object_pairs_hook=_pairs,
                               parse_constant=lambda _: (_need(False, "NON_JSON_VALUE")))
        except (ValueError, UnicodeError, TypeError) as exc:
            if isinstance(exc, ProfileV2Error):
                raise
            raise ProfileV2Error("INVALID_JSON") from exc
    _need(type(value) is dict, "DOCUMENT_NOT_OBJECT")
    return value


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Frozen canonical bytes; callers cannot mutate data after hashing."""
    canonical_json: bytes
    sha256: str

    @property
    def data(self) -> dict:
        return json.loads(self.canonical_json)


def _snapshot(data: dict, *, maximum: int) -> Snapshot:
    raw = _json(data, maximum=maximum)
    return Snapshot(raw, hashlib.sha256(raw).hexdigest())


def _hardware_step(step: dict) -> None:
    action = step.get("action")
    _need(type(action) is str and action in _HARDWARE_ACTIONS, "HARDWARE_ACTION_UNKNOWN")
    _exact(step, {"id", "type", "action"} | _HARDWARE_ACTIONS[action],
           "HARDWARE_ACTION_FIELDS_INVALID")
    if action in ("power.set", "power.wait_good"):
        _id(step["domain_id"], "POWER_DOMAIN_INVALID")
    if action == "reset.set":
        _id(step["reset_id"], "RESET_ID_INVALID")
        _need(step["state"] in ("assert", "release")
              and type(step["state"]) is str, "RESET_STATE_INVALID")
    if action in ("signal.set", "signal.read"):
        _id(step["signal_id"], "SIGNAL_ID_INVALID")
    if action == "signal.set":
        _need(type(step["state"]) is str and step["state"] in
              ("active", "inactive", "high_z"), "SIGNAL_STATE_INVALID")
    if action == "power.set":
        _need(type(step["state"]) is str and step["state"] in ("on", "off"),
              "POWER_STATE_INVALID")
    if action in ("delay", "power.wait_good"):
        key = "duration_ms" if action == "delay" else "timeout_ms"
        _need(type(step[key]) is int and 0 < step[key] <= 60000,
              "HARDWARE_TIMEOUT_INVALID")


def _regions(raw: object) -> None:
    memory = _exact(raw, {"regions"}, "MEMORY_INVALID")
    regions = memory["regions"]
    _need(type(regions) is list and 0 < len(regions) <= MAX_REGIONS, "MEMORY_REGIONS_INVALID")
    seen: set[str] = set()
    spans: list[tuple[int, int]] = []
    for region in regions:
        _exact(region, {"id", "address", "size", "erase_unit", "program_unit", "operations"},
               "MEMORY_REGION_FIELDS_INVALID")
        rid = _id(region["id"], "MEMORY_REGION_ID_INVALID")
        _need(rid not in seen, "MEMORY_REGION_ID_DUPLICATE")
        seen.add(rid)
        address = _uint(region["address"], "MEMORY_REGION_GEOMETRY_INVALID")
        size = _uint(region["size"], "MEMORY_REGION_GEOMETRY_INVALID", positive=True)
        erase = _uint(region["erase_unit"], "MEMORY_REGION_GEOMETRY_INVALID", positive=True)
        prog = _uint(region["program_unit"], "MEMORY_REGION_GEOMETRY_INVALID", positive=True)
        _need(address + size <= 1 << 64 and size % erase == 0 and address % erase == 0
              and erase % prog == 0, "MEMORY_REGION_GEOMETRY_INVALID")
        _ordered(region["operations"], _EPVR, "MEMORY_REGION_OPERATIONS_INVALID")
        spans.append((address, address + size))
    spans.sort()
    _need(all(a[1] <= b[0] for a, b in zip(spans, spans[1:])), "MEMORY_REGION_OVERLAP")


def _workflow(raw: object, kind: str, power_source: str) -> None:
    flow = _exact(raw, {"steps"}, "WORKFLOW_INVALID")
    steps = flow["steps"]
    _need(type(steps) is list and 0 < len(steps) <= MAX_STEPS, "WORKFLOW_LENGTH_INVALID")
    seen: set[str] = set()
    declared: list[str] = []
    providers = 0
    for step in steps:
        _need(type(step) is dict and "id" in step and "type" in step,
              "WORKFLOW_STEP_INVALID")
        sid = _id(step["id"], "WORKFLOW_STEP_ID_INVALID")
        _need(sid not in seen, "WORKFLOW_STEP_ID_DUPLICATE")
        seen.add(sid)
        if step["type"] == "provider.execute":
            _exact(step, {"id", "type", "procedure"}, "PROVIDER_STEP_INVALID",
                   {"operations"})
            _id(step["procedure"], "PROCEDURE_INVALID")
            if kind == "read":
                _need(step.get("operations", ["read"]) == ["read"], "OPERATIONS_INVALID")
            elif "operations" in step:
                declared += _ordered(step["operations"], _EPV, "OPERATIONS_INVALID")
            providers += 1
        elif step["type"] == "hardware.action":
            _hardware_step(step)
            _need(not (power_source == "external" and step["action"] == "power.set"),
                  "EXTERNAL_POWER_CONTROL_DENIED")
        else:
            raise ProfileV2Error("STEP_TYPE_UNSUPPORTED")
    _need(providers > 0, "PROVIDER_STEP_REQUIRED")
    _need(kind == bundle_v3.PROGRAMMING or providers == 1, "READ_SEGMENTATION_UNSUPPORTED")
    if kind == bundle_v3.PROGRAMMING and providers > 1:
        # Segments partition E -> P -> V in order; each declares its share.
        _need(all("operations" in s for s in steps if s["type"] == "provider.execute")
              and declared == [x for x in _EPV if x in declared],
              "SEGMENT_OPERATIONS_INVALID")


def parse_profile_v2(raw: Mapping[str, Any] | bytes | str) -> Snapshot:
    """Validate a saved local configuration. No approval or qualification gate.

    The snapshot is the normalized document: omitted ``hardware`` and
    ``completion`` are written with their defaults, so the digest names the
    effective policy. ``completion.permitted`` only lists what a Job may
    explicitly request; it never changes the NO_RESET default.
    """
    data = _input(raw)
    _exact(data, {"schema", "identity", "provider", "memory", "workflows"},
           "PROFILE_FIELDS_INVALID", {"hardware", "completion", "electrical_evidence"})
    _need(data["schema"] == PROFILE_SCHEMA, "PROFILE_SCHEMA_UNSUPPORTED")
    identity = _exact(data["identity"],
                      {"profile_id", "part_number", "manufacturer_icpn"},
                      "PROFILE_IDENTITY_INVALID")
    for value in identity.values():
        _id(value, "PROFILE_IDENTITY_INVALID")
    provider = _exact(data["provider"], {"id", "settings"}, "PROFILE_PROVIDER_INVALID")
    _id(provider["id"], "PROFILE_PROVIDER_INVALID")
    _need(type(provider["settings"]) is dict, "PROVIDER_SETTINGS_INVALID")
    if "electrical_evidence" in data:
        ref = _exact(data["electrical_evidence"], {"manufacturer_baseline_id", "sha256"},
                     "ELECTRICAL_EVIDENCE_INVALID")
        _id(ref["manufacturer_baseline_id"], "ELECTRICAL_EVIDENCE_INVALID")
        _sha(ref["sha256"], "ELECTRICAL_EVIDENCE_INVALID")
    _regions(data["memory"])
    completion = _exact(data.get("completion", {}), set(), "PROFILE_COMPLETION_INVALID",
                        {"permitted"})
    permitted = completion.get("permitted", [DEFAULT_FINALIZATION])
    _ordered(permitted, FINALIZATIONS, "PROFILE_COMPLETION_INVALID")
    _need(DEFAULT_FINALIZATION in permitted, "PROFILE_COMPLETION_INVALID")
    hardware = data.get("hardware", {"power_source": "external"})
    _exact(hardware, {"power_source"}, "PROFILE_HARDWARE_INVALID")
    _need(type(hardware["power_source"]) is str and hardware["power_source"]
          in ("external", "ppu", "fixture"), "POWER_SOURCE_INVALID")
    workflows = _exact(data["workflows"], {bundle_v3.PROGRAMMING}, "WORKFLOWS_INVALID",
                       {"read"})
    for kind, flow in workflows.items():
        _workflow(flow, kind, hardware["power_source"])
    normalized = dict(data, hardware=hardware,
                      completion={"permitted": permitted})
    return _snapshot(normalized, maximum=MAX_PROFILE_BYTES)


def parse_provider_execution_capabilities(raw: Mapping[str, Any] | bytes | str) -> Snapshot:
    """Procedure descriptions complement, never replace, existing Bundle v3 capabilities."""
    data = _input(raw)
    _exact(data, {"schema", "provider_id", "procedures", "hardware_callback"},
           "CAPABILITIES_FIELDS_INVALID")
    _need(data["schema"] == EXECUTION_CAPABILITIES_SCHEMA, "CAPABILITIES_SCHEMA_UNSUPPORTED")
    _id(data["provider_id"], "CAPABILITIES_PROVIDER_INVALID")
    _need(data["hardware_callback"] is False, "HARDWARE_CALLBACK_NOT_IMPLEMENTED")
    items = data["procedures"]
    _need(type(items) is list and 0 < len(items) <= 32, "PROCEDURES_INVALID")
    ids: set[str] = set()
    for proc in items:
        _exact(proc, {"id", "operations", "segmented", "finalizations"},
               "PROCEDURE_FIELDS_INVALID")
        pid = _id(proc["id"], "PROCEDURE_ID_INVALID")
        _need(pid not in ids, "PROCEDURE_ID_DUPLICATE")
        ids.add(pid)
        _ordered(proc["operations"], _EPVR, "PROCEDURE_OPERATIONS_INVALID")
        _need(type(proc["segmented"]) is bool, "PROCEDURE_SEGMENTED_INVALID")
        # Finalizations the Procedure can honour when asked. A Procedure whose
        # ending always resets/runs the target cannot list NO_RESET.
        _ordered(proc["finalizations"], FINALIZATIONS, "PROCEDURE_FINALIZATIONS_INVALID")
    return _snapshot(data, maximum=MAX_PROFILE_BYTES)


def parse_hardware_action_capabilities(raw: Mapping[str, Any] | bytes | str) -> Snapshot:
    """Declarative mock capability input, not trusted physical hardware evidence."""
    data = _input(raw)
    _exact(data, {"schema", "actions", "power_domains", "reset_ids", "signal_ids"},
           "HARDWARE_CAPABILITIES_INVALID")
    _need(data["schema"] == HARDWARE_CAPABILITIES_SCHEMA, "HARDWARE_SCHEMA_UNSUPPORTED")
    for key, permitted in (("actions", set(_HARDWARE_ACTIONS)),
                           ("power_domains", None), ("reset_ids", None),
                           ("signal_ids", None)):
        value = data[key]
        _need(type(value) is list and len(value) <= 64
              and all(type(x) is str and _ID.fullmatch(x) for x in value)
              and len(set(value)) == len(value)
              and (permitted is None or set(value) <= permitted),
              "HARDWARE_CAPABILITIES_INVALID")
    return _snapshot(data, maximum=MAX_PROFILE_BYTES)


def _job(binding: object) -> tuple[dict, str]:
    """Read the existing Job Binding v1; its verification stays with the PPU."""
    _need(type(binding) is dict and binding.get("schema") == bundle_v3.JOB_BINDING_SCHEMA,
          "JOB_BINDING_INVALID")
    kind = binding.get("operation")
    _need(kind in JOB_KINDS, "JOB_OPERATION_UNSUPPORTED")
    if kind == bundle_v3.PROGRAMMING:
        operations = _epv(binding.get("operations"))
    else:
        _need("operations" not in binding, "OPERATIONS_INVALID")
        operations = ["read"]
    rng = _exact(binding.get("range"), {"address", "length"}, "JOB_RANGE_INVALID")
    _uint(rng["address"], "JOB_RANGE_INVALID")
    _uint(rng["length"], "JOB_RANGE_INVALID", positive=True)
    site = binding.get("site_id")
    _need(type(site) is int and 1 <= site <= 8, "SITE_ID_INVALID")
    digest = bundle_v3.sha256_hex(bundle_v3.canonical_json(binding))
    return {"operation": kind, "operations": operations, "range": dict(rng),
            "site_id": site, "job_binding_sha256": digest}, kind


def _region_for(profile: dict, job: dict) -> dict:
    """The one Memory Region holding the Job range, and its eligibility."""
    start = job["range"]["address"]
    end = start + job["range"]["length"]
    hits = [r for r in profile["memory"]["regions"]
            if r["address"] <= start and end <= r["address"] + r["size"]]
    _need(len(hits) == 1, "MEMORY_RANGE_OUTSIDE_REGION")
    region = hits[0]
    ops = job["operations"]
    _need(set(ops) <= set(region["operations"]), "REGION_OPERATION_NOT_ELIGIBLE")
    offset = start - region["address"]
    if "erase" in ops:
        _need(offset % region["erase_unit"] == 0, "MEMORY_RANGE_ALIGNMENT_INVALID")
        if ops == ["erase"]:
            _need(job["range"]["length"] % region["erase_unit"] == 0,
                  "MEMORY_RANGE_ALIGNMENT_INVALID")
    if "program" in ops:
        _need(offset % region["program_unit"] == 0, "MEMORY_RANGE_ALIGNMENT_INVALID")
    return region


def build_execution_plan(
    profile: Snapshot, provider_capabilities: Snapshot, *,
    job_id: str, job_binding: Mapping[str, Any], asset_set_sha256: str,
    hardware_capabilities: Snapshot | None = None,
    target_finalization: str | None = None,
    electrical_evidence: Mapping[str, Any] | None = None,
) -> Snapshot:
    """Pure plan: does not resolve/trust Bundle bytes, claim hardware or execute.

    ``job_binding`` is the existing Job Binding v1 document (E/P/V list or
    READ, range, Site, ICPN). ``target_finalization`` is the Job's explicit
    request; None means NO_RESET. ``electrical_evidence`` is what the caller
    resolved from the existing IC Support manufacturer baseline:
    ``{manufacturer_baseline_id, sha256, icpn}``.
    """
    _id(job_id, "JOB_ID_INVALID")
    _sha(asset_set_sha256, "ASSET_SET_SHA_INVALID")
    job, kind = _job(job_binding)
    verified_profile = parse_profile_v2(profile.canonical_json)
    verified_caps = parse_provider_execution_capabilities(provider_capabilities.canonical_json)
    _need(verified_profile.sha256 == profile.sha256, "PROFILE_SNAPSHOT_CHANGED")
    _need(verified_caps.sha256 == provider_capabilities.sha256,
          "CAPABILITIES_SNAPSHOT_CHANGED")
    profile_obj = verified_profile.data
    caps = verified_caps.data
    icpn = profile_obj["identity"]["manufacturer_icpn"]
    _need(job_binding.get("icpn") == icpn, "ICPN_MISMATCH")
    _need(caps["provider_id"] == profile_obj["provider"]["id"], "PROVIDER_ID_MISMATCH")
    procs = {p["id"]: p for p in caps["procedures"]}
    hardware = None
    if hardware_capabilities is not None:
        verified_hw = parse_hardware_action_capabilities(hardware_capabilities.canonical_json)
        _need(verified_hw.sha256 == hardware_capabilities.sha256,
              "HARDWARE_SNAPSHOT_CHANGED")
        hardware = verified_hw.data
    region = _region_for(profile_obj, job)
    requested = DEFAULT_FINALIZATION if target_finalization is None else target_finalization
    _need(type(requested) is str and requested in FINALIZATIONS, "FINALIZATION_INVALID")
    _need(requested in profile_obj["completion"]["permitted"], "FINALIZATION_NOT_AUTHORIZED")
    # An independent READ never starts or resets the target.
    _need(kind != "read" or requested == DEFAULT_FINALIZATION, "READ_FINALIZATION_DENIED")
    flow = profile_obj["workflows"].get(kind)
    _need(flow is not None, "WORKFLOW_UNDEFINED")
    provider_steps = [s for s in flow["steps"] if s["type"] == "provider.execute"]
    if len(provider_steps) > 1:
        _need(all(procs.get(s["procedure"], {}).get("segmented") is True
                  for s in provider_steps), "PROVIDER_SEGMENTATION_UNSUPPORTED")
    remaining = list(job["operations"])
    steps: list[dict] = []
    for step in flow["steps"]:
        if step["type"] == "provider.execute":
            proc = procs.get(step["procedure"])
            _need(proc is not None, "PROCEDURE_UNSUPPORTED")
            share = [op for op in remaining if op in step.get("operations", remaining)]
            remaining = [op for op in remaining if op not in share]
            if share:
                _need(set(share) <= set(proc["operations"]),
                      "PROCEDURE_OPERATIONS_UNSUPPORTED")
                steps.append(dict(step, operations=share))
        else:
            _need(hardware is not None and step["action"] in hardware["actions"],
                  "HARDWARE_ACTION_UNSUPPORTED")
            action = step["action"]
            if action.startswith("power."):
                _need(step["domain_id"] in hardware["power_domains"],
                      "POWER_DOMAIN_UNSUPPORTED")
            elif action == "reset.set":
                _need(step["reset_id"] in hardware["reset_ids"], "RESET_UNSUPPORTED")
            elif action.startswith("signal."):
                _need(step["signal_id"] in hardware["signal_ids"], "SIGNAL_UNSUPPORTED")
            steps.append(step)
    _need(not remaining, "PROCEDURE_OPERATIONS_UNSUPPORTED")
    segments = [s for s in steps if s["type"] == "provider.execute"]
    # Intermediate segments must leave the target alone; the last one finalizes.
    for seg in segments[:-1]:
        _need("NO_RESET" in procs[seg["procedure"]]["finalizations"],
              "FINALIZATION_UNSUPPORTED")
    _need(requested in procs[segments[-1]["procedure"]]["finalizations"],
          "FINALIZATION_UNSUPPORTED")
    tail = steps[steps.index(segments[-1]) + 1:]
    _need(all(f"{s['action']}:{s.get('state')}" in _AFTER_FINAL[requested]
              for s in tail if s["action"] in ("power.set", "reset.set")),
          "FINALIZATION_HARDWARE_CONFLICT")
    reference = profile_obj.get("electrical_evidence")
    if electrical_evidence is not None:
        resolved_ref = _exact(electrical_evidence, {"manufacturer_baseline_id", "sha256", "icpn"},
                              "ELECTRICAL_EVIDENCE_INVALID")
        _need(reference is not None
              and resolved_ref["manufacturer_baseline_id"] == reference["manufacturer_baseline_id"]
              and resolved_ref["sha256"] == reference["sha256"],
              "ELECTRICAL_EVIDENCE_MISMATCH")
        # Exact ICPN only: the baseline must describe the Profile's part.
        _need(resolved_ref["icpn"] == icpn, "ELECTRICAL_EVIDENCE_ICPN_MISMATCH")
    resolved = electrical_evidence is not None
    # Enabling DUT power needs resolved electrical facts (docs/development/todo.md).
    _need(resolved or not any(s.get("action") == "power.set" and s["state"] == "on"
                              for s in steps), "ELECTRICAL_EVIDENCE_REQUIRED")
    document = {
        "schema": PLAN_SCHEMA,
        "job": dict(job, job_id=job_id, asset_set_sha256=asset_set_sha256),
        "profile_snapshot_sha256": profile.sha256,
        "provider_capabilities_sha256": provider_capabilities.sha256,
        "hardware_capabilities_sha256":
            hardware_capabilities.sha256 if hardware_capabilities is not None else None,
        "provider_id": profile_obj["provider"]["id"],
        "provider_settings": profile_obj["provider"]["settings"],
        "memory_region": region,
        "electrical_evidence": {
            "reference": reference,
            "status": "RESOLVED" if resolved else
                      ("UNRESOLVED" if reference is not None else "NOT_REFERENCED"),
            "site_electrical_compatibility": "not_evaluated",
        },
        "steps": steps,
        "target_finalization": {"requested": requested,
                                "applied_by_step": segments[-1]["id"]},
    }
    return _snapshot(document, maximum=MAX_PLAN_BYTES)


def finalization_record(plan: Snapshot | str, observed: str = "NOT_OBSERVED") -> dict:
    """Requested vs observed target state; never upgrades an unobserved state.

    NO_RESET is "reset/run not requested", not proof the MCU is halted or
    stopped, so it is never ``verified``. ``plan`` is a Plan snapshot or the
    requested finalization itself (a Receipt reader has only that).
    """
    requested = (plan if type(plan) is str
                 else plan.data["target_finalization"]["requested"])
    _need(requested in FINALIZATIONS, "FINALIZATION_INVALID")
    _need(type(observed) is str and observed in OBSERVED_STATES, "OBSERVED_STATE_INVALID")
    expected = _FINAL_EXPECTS.get(requested)
    return {"requested": requested, "observed": observed,
            "verified": expected is not None and observed == expected}


# --------------------------------------------------------------------------
# Managed Runtime integration (Phase 2). The Profile is not a second store:
# it is derived from the Programming Resource Set the Manager builds from its
# Controller-local Route and the PPU re-derives from its verified Active Set,
# so both sides hash the same document. The procedures are what an installed
# Site interface declares, never a Route, Bundle or frontend claim.
# --------------------------------------------------------------------------

#: What the Provider reports it did about the requested finalization.
FINALIZATION_EXECUTIONS = ("NOT_REQUESTED", "SUCCEEDED", "FAILED", "NOT_EXECUTED", "UNKNOWN")
PROGRAMMING_PROCEDURE = "programming"
READ_PROCEDURE = "read"
#: One Site session per Job: the ordered E/P/V list, or an independent READ.
#: READ never resets or starts the target.
SINGLE_SESSION_PROCEDURES = (
    {"id": PROGRAMMING_PROCEDURE, "operations": list(_EPV), "segmented": False,
     "finalizations": list(FINALIZATIONS)},
    {"id": READ_PROCEDURE, "operations": ["read"], "segmented": False,
     "finalizations": [DEFAULT_FINALIZATION]},
)


_PROGRAMMING_KEYS = (("programming_pacing_us", "pacing_us"), ("busy_check_enable", "busy_check"),
                     *((name, key) for key, name in bundle_v3.FLASH_WAITS.items()))


def effective_programming(document: Mapping[str, Any]) -> dict[str, Any] | None:
    """Effective Flash settings of a Profile, with their risks; None: not set."""
    chosen = _chosen_programming(document)
    return bundle_v3.effective_programming_settings(chosen) if chosen else None


def _chosen_programming(document: Mapping[str, Any]) -> dict[str, Any]:
    settings = document["provider"]["settings"]
    return {key: settings[name] for name, key in _PROGRAMMING_KEYS if name in settings}


def _derived_document(resource: Mapping[str, Any]) -> dict[str, Any]:
    """The Profile v2 document a Resource Set's own Route fields describe."""
    c = resource["constraints"]
    kinds = {p["kind"]: p["id"] for p in resource["packages"]}
    operations = [op for op in _EPVR if op in c["operations"]]
    workflows: dict[str, Any] = {bundle_v3.PROGRAMMING: {"steps": [
        {"id": PROGRAMMING_PROCEDURE, "type": "provider.execute",
         "procedure": PROGRAMMING_PROCEDURE}]}}
    if "read" in operations:
        workflows["read"] = {"steps": [{"id": READ_PROCEDURE, "type": "provider.execute",
                                        "procedure": READ_PROCEDURE}]}
    return {
        "schema": PROFILE_SCHEMA,
        "identity": {"profile_id": kinds["programming-profile"],
                     "part_number": c["icpn"], "manufacturer_icpn": c["icpn"]},
        "provider": {"id": kinds["platform-provider"], "settings": (
            {**({} if "transport_clock_hz" not in c
                else {"swd_clock_hz": c["transport_clock_hz"]}),
             **({} if "programming_settings" not in c
                else {name: c["programming_settings"][key] for name, key in _PROGRAMMING_KEYS
                      if key in c["programming_settings"]})})},
        "memory": {"regions": [{
            "id": FLASH_REGION_ID, "address": c["flash_base"], "size": c["flash_size"],
            "erase_unit": c["erase_granularity"],
            "program_unit": c["erase_granularity"], "operations": operations}]},
        "workflows": workflows,
        "completion": {"permitted": list(c.get("completion_permitted",
                                               [DEFAULT_FINALIZATION]))},
    }


def profile_from_resource_set(resource: Mapping[str, Any]) -> Snapshot:
    """The Profile v2 of one Programming Resource Set (OFE-1A descriptor).

    One Memory Region is exactly the Route's Flash window (``flash_base`` /
    ``flash_size`` / ``erase_granularity``); Banks are not Regions, so a
    legal cross-Bank window stays one Region. ``program_unit`` is the erase
    unit because the existing Flash window already admits an Image only on
    an erase boundary: nothing is relaxed. ``completion_permitted`` comes
    from the Route Profile (``NO_RESET`` only when the Route declares none);
    ``swd_clock_hz`` is the Route's SWD clock (absent: Engine default).

    A user Profile (Phase 3) reaches execution through these same Route
    fields; the Resource Set carries the document itself only when it holds
    something the Route cannot express (the electrical evidence reference).
    That embedded document must be canonical and agree with every Route
    field, so there is one execution authority, never two.
    """
    if isinstance(resource, Mapping) and "memory_base" in resource.get("constraints", {}):
        try:
            verified = bundle_v3.parse_resource_set(dict(resource))
        except bundle_v3.BundleBuildError as exc:
            raise ProfileV2Error("RESOURCE_SET_INVALID") from exc
        return parse_profile_v2(verified["programming_profile"])
    try:
        derived = parse_profile_v2(_derived_document(resource))
        embedded = resource.get("programming_profile")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ProfileV2Error("RESOURCE_SET_INVALID") from exc
    if embedded is None:
        return derived
    snapshot = parse_profile_v2(embedded)
    _need(snapshot.data == embedded, "PROFILE_NOT_CANONICAL")
    rest = {k: v for k, v in snapshot.data.items() if k != "electrical_evidence"}
    _need("electrical_evidence" in snapshot.data and rest == derived.data,
          "PROFILE_RESOURCE_MISMATCH")
    return snapshot


# --------------------------------------------------------------------------
# Phase 3: a user's Profile applied to its base Route. The Manager validates
# the document against the Route (the Profile may narrow, never widen it) and
# turns it into the effective Route the existing Bundle writer, Resource
# identity, PPU admission and Provider already consume.
# --------------------------------------------------------------------------

FLASH_REGION_ID = "flash"
POWER_SOURCES_SUPPORTED = ("external",)


def builtin_profile(route: bundle_v3.ProgrammingRoute) -> Snapshot:
    """The Route-derived (built-in) Profile: the template every user Profile starts from."""
    return profile_from_resource_set(bundle_v3.resource_set_descriptor(route))


def provider_settings_schema(provider_id: str) -> dict[str, dict[str, Any]]:
    """The settings this Provider really has; any other one is refused."""
    return {name: rule for name, rule in bundle_v3.PROVIDER_SETTINGS_SCHEMA.items()
            if provider_id in rule.get("providers", [provider_id])}


def _provider_settings(settings: Mapping[str, Any], provider_id: str) -> dict[str, Any]:
    schema = provider_settings_schema(provider_id)
    _need(set(settings) <= set(schema), "PROVIDER_SETTING_UNSUPPORTED")
    for name, value in settings.items():
        rule = schema[name]
        if rule["type"] == "boolean":
            _need(type(value) is bool, "PROVIDER_SETTING_INVALID")
            continue
        _need(type(value) is int and rule["minimum"] <= value <= rule["maximum"]
              and value % rule["multiple_of"] == 0, "PROVIDER_SETTING_INVALID")
    return dict(settings)


def apply_profile(route: bundle_v3.ProgrammingRoute,
                  profile: Snapshot) -> bundle_v3.ProgrammingRoute:
    """The effective Route of one user Profile on its base Route.

    Narrowing only: a Region inside the Route's Flash window on its erase
    grid, a subset of the Route's operations and Completion Policies, and a
    Provider setting inside the Provider's own range. The manufacturer
    geometry (erase / program unit) is read-only. A Profile equal to the
    built-in one returns the base Route itself (same Resource identity).
    """
    verified = parse_profile_v2(profile.canonical_json)
    _need(verified.sha256 == profile.sha256, "PROFILE_SNAPSHOT_CHANGED")
    doc = verified.data
    identity = doc["identity"]
    _need(identity["manufacturer_icpn"] == route.icpn and identity["part_number"] == route.icpn,
          "ICPN_MISMATCH")
    _need(identity["profile_id"] == route.profile_id
          and doc["provider"]["id"] == route.provider_id, "PROFILE_ROUTE_MISMATCH")
    _need(route.flash_profile is not None, "ROUTE_PROFILE_EDIT_UNSUPPORTED")
    settings = _provider_settings(doc["provider"]["settings"], route.provider_id)
    regions = doc["memory"]["regions"]
    _need(len(regions) == 1, "PROVIDER_SINGLE_REGION_ONLY")
    region = regions[0]
    flash = route.flash_profile
    _need(region["id"] == FLASH_REGION_ID, "MEMORY_REGION_ID_FIXED")
    _need(region["erase_unit"] == flash["erase_granularity"]
          and region["program_unit"] == flash["erase_granularity"],
          "MEMORY_GEOMETRY_READ_ONLY")
    _need(flash["flash_base"] <= region["address"]
          and region["address"] + region["size"] <= flash["flash_base"] + flash["flash_size"],
          "MEMORY_REGION_OUTSIDE_FLASH_WINDOW")
    route_ops = route.capabilities["operations"]
    _need(set(region["operations"]) <= set(route_ops), "REGION_OPERATION_NOT_IN_ROUTE")
    _need(bool(set(region["operations"]) & set(_EPV)), "REGION_OPERATION_NOT_IN_ROUTE")
    route_permitted = route.completion_permitted or (DEFAULT_FINALIZATION,)
    permitted = doc["completion"]["permitted"]
    _need(set(permitted) <= set(route_permitted), "COMPLETION_NOT_PERMITTED_BY_ROUTE")
    _need(doc["hardware"]["power_source"] in POWER_SOURCES_SUPPORTED, "POWER_SOURCE_UNSUPPORTED")
    transport = ({"protocol": "swd", "clock_hz": settings["swd_clock_hz"]}
                 if "swd_clock_hz" in settings else None)
    new_flash = {k: v for k, v in flash.items()
                 if k not in ("transport_settings", "programming_settings")}
    new_flash.update(flash_base=region["address"], flash_size=region["size"])
    if transport is not None:
        new_flash["transport_settings"] = transport
    programming = {key: settings[name] for name, key in _PROGRAMMING_KEYS if name in settings}
    if programming:
        try:
            bundle_v3.check_programming_settings(programming, route.provider_id)
        except bundle_v3.BundleBuildError as exc:
            raise ProfileV2Error(str(exc)) from exc
        new_flash["programming_settings"] = programming
    new_caps = dict(route.capabilities,
                    operations=[op for op in route_ops if op in region["operations"]],
                    max_image_bytes=min(route.max_image_bytes, region["size"]))
    completion = (route.completion_permitted
                  if tuple(permitted) == tuple(route_permitted) else tuple(permitted))
    effective = dataclasses.replace(
        route, capabilities=new_caps, flash_profile=new_flash,
        completion_permitted=completion,
        programming_profile=doc if "electrical_evidence" in doc else None)
    try:
        resource = bundle_v3.resource_set_descriptor(effective)
    except bundle_v3.BundleBuildError as exc:
        raise ProfileV2Error("PROFILE_ROUTE_INVALID") from exc
    # One authority: what the PPU re-derives from these bytes is this Profile.
    _need(profile_from_resource_set(resource).sha256 == profile.sha256,
          "PROFILE_RESOURCE_MISMATCH")
    return effective


#: The time of one Job on the PPU, from its start to its end: the default and the
#: limits of the Job setting ``job_timeout_s``. The Manager sends it with every
#: programming Job. One Programmer session ends after 300 s, so no Job may have more.
JOB_TIMEOUT_S = 180
JOB_TIMEOUT_MIN_S, JOB_TIMEOUT_MAX_S = 10, 300

#: Timing parameters that no Profile sets, as (native STM32F1, OpenOCD). A number
#: is fixed in the code and only shown; MANAGED: the Provider decides it itself;
#: None: nothing in PLASMA implements it, so nothing may claim it.
_MANAGED = "PROVIDER_MANAGED"
_FIXED_PARAMETERS: tuple[tuple[str, str, Any, Any], ...] = (
    ("idle_clocks", "clocks", 8, 8),
    ("turnaround", "clocks", 1, 1),
    ("wait_retry_interval", "us", 0, 0),
    ("wait_retry_limit", "retries", 64, 64),
    ("transaction_timeout", "ms", 10, 10),
    ("mass_erase_timeout", "ms", None, _MANAGED),
    ("hardware_watchdog", "ms", None, None),
)


def timing_parameters(route: bundle_v3.ProgrammingRoute) -> list[dict[str, Any]]:
    """Every timing parameter of this Route's Provider and who decides it."""
    settings = provider_settings_schema(route.provider_id)
    rows = [{"name": name, "state": "CONFIGURABLE" if name in settings else _MANAGED}
            for name in bundle_v3.PROVIDER_SETTINGS_SCHEMA]
    # A Job setting of every Config, not a Provider setting.
    job = {"name": "job_timeout", "state": "CONFIGURABLE", "value": JOB_TIMEOUT_S, "unit": "s",
           "minimum": JOB_TIMEOUT_MIN_S, "maximum": JOB_TIMEOUT_MAX_S}
    if route.site_interface != "openocd":  # a Mock has no wires and no Flash
        return [*(row for row in rows if row["name"] in settings), job]
    column = 2 if "programming_pacing_us" in settings else 3
    for fixed in _FIXED_PARAMETERS:
        value = fixed[column]
        rows.append({"name": fixed[0], "state": _MANAGED} if value == _MANAGED else
                    {"name": fixed[0], "state": "NOT_IMPLEMENTED"} if value is None else
                    {"name": fixed[0], "value": value, "unit": fixed[1], "state": "READ_ONLY"})
    return [*rows, job]


def profile_constraints(route: bundle_v3.ProgrammingRoute) -> dict[str, Any]:
    """What a Profile on this Route may set, and who limits each value."""
    flash = route.flash_profile
    _need(flash is not None, "ROUTE_PROFILE_EDIT_UNSUPPORTED")
    clock = (flash.get("transport_settings") or {}).get("clock_hz")
    programming = flash.get("programming_settings") or {}
    route_values = {"swd_clock_hz": clock,
                    **{name: programming.get(key) for name, key in _PROGRAMMING_KEYS}}
    return {
        "base_route": {"route_id": route.route_id, "platform": route.target["platform"],
                       "site_interface": route.site_interface,
                       "provider": route.provider_id, "profile": route.profile_id,
                       "driver_abi": route.capabilities["driver_abi"],
                       "target_config": flash["target_config"]},
        "memory": {
            "flash_window": {"address": flash["flash_base"], "size": flash["flash_size"],
                             "erase_unit": flash["erase_granularity"],
                             "program_unit": flash["erase_granularity"]},
            "operations": [op for op in _EPVR if op in route.capabilities["operations"]],
            "max_regions": 1,
            "editable": ["address", "size", "operations"],
            # No Memory backend other than the Route's Flash window exists.
            "backends": {"eeprom": "UNSUPPORTED", "otp": "UNSUPPORTED",
                         "option_bytes": "UNSUPPORTED"},
        },
        "provider_settings": {name: {
            **{k: v for k, v in rule.items() if k not in ("route_field", "providers")},
            "provider_range": (None if rule["type"] == "boolean" else
                               {"minimum": rule["minimum"], "maximum": rule["maximum"]}),
            # No locked manufacturer source states an SWD clock limit.
            "manufacturer_limit": None,
            "route_value": route_values[name],
            "editable": True,
        } for name, rule in provider_settings_schema(route.provider_id).items()},
        "parameters": timing_parameters(route),
        "read_only_settings": {"target_config": flash["target_config"]},
        "completion": {"policies": list(FINALIZATIONS), "default": DEFAULT_FINALIZATION,
                       "route_permitted": list(route.completion_permitted
                                               or (DEFAULT_FINALIZATION,))},
        "power_sources": {"external": "SUPPORTED", "ppu": "UNSUPPORTED", "fixture": "UNSUPPORTED"},
    }


def installed_capabilities(provider_id: str, procedures: object) -> Snapshot:
    """Execution capabilities of the Provider an installed interface runs."""
    return parse_provider_execution_capabilities({
        "schema": EXECUTION_CAPABILITIES_SCHEMA, "provider_id": provider_id,
        "procedures": ([dict(p) for p in procedures]
                       if type(procedures) in (list, tuple) else procedures),
        "hardware_callback": False})


def managed_execution_identity(
    resource: Mapping[str, Any], capabilities: Snapshot, *, job_id: str,
    job_binding: Mapping[str, Any], asset_set_sha256: str,
    target_finalization: str | None,
) -> dict[str, Any]:
    """Profile / Capability / Plan identity of one managed Job.

    The Manager and the PPU call this with their own copies of the same
    inputs (Resource Set, installed capabilities, Job Binding, Job ID, Active
    Asset Set, requested finalization); equal digests are the agreement.
    The Plan references the Job Binding digest, so its own digest travels
    beside the Binding (admission identity / Receipt), never inside it.
    """
    profile = profile_from_resource_set(resource)
    plan = build_execution_plan(
        profile, capabilities, job_id=job_id, job_binding=job_binding,
        asset_set_sha256=asset_set_sha256, target_finalization=target_finalization)
    return {"profile_snapshot_sha256": profile.sha256,
            "provider_capabilities_sha256": capabilities.sha256,
            "execution_plan_sha256": plan.sha256,
            "target_finalization": plan.data["target_finalization"]["requested"],
            # The Plan's Provider settings, handed to the Site interface with
            # the admitted Binding (the OpenOCD Worker reads the same value
            # from the verified Bundle Flash Profile).
            "provider_settings": plan.data["provider_settings"]}
