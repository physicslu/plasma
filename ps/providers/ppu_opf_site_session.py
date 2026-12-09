"""OPF admission into the existing C-3 Site Session boundary.

The trusted Runtime supplies the Job and device-side observation. This module
does not add an executor or hardware authority.
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping

from plasma_opf import TimeoutPolicy, parse_programming_selection

import ppu_provider_contract


@dataclass(frozen=True)
class BoundSession:
    session_id: str
    job_id: str
    route: ppu_provider_contract.ProviderRoute
    timeout_ms: int
    timeout_source: str
    deadline_monotonic: float
    worker_epoch: str | None = None
    worker_engine_selection_sha256: str | None = None
    stage_events: bool = False


def open_provider_job_session(
    client: Any, *, product_root: Path, asset_set_sha256: str,
    selection: Mapping[str, Any], policy: TimeoutPolicy,
    job_id: str, target: str, operation: str, site_id: int,
    image_size: int, hardware: Mapping[str, Any],
    job_deadline_monotonic: float, job_timeout_s: float,
    profile: Mapping[str, Any] | None = None,
    expected_engine_selection_sha256: str | None = None,
    expected_worker_identity: Mapping[str, Any] | None = None,
    operations: tuple[str, ...] | None = None,
) -> BoundSession:
    """Resolve once, then pin the exact route and the Job's existing deadline.

    A caller must already own the PPU Job lease. The C-3 Worker checks that
    lease, per-Site ownership, FPGA identity and safety state at admission.
    """
    selected = parse_programming_selection(selection, policy=policy)
    route = ppu_provider_contract.resolve(
        product_root, asset_set_sha256=asset_set_sha256, target=target,
        provider=selected.provider, profile=selected.profile,
        operation=operation, site_id=site_id, image_size=image_size,
        hardware=hardware, options=selected.options, operations=operations)
    if (not math.isfinite(job_deadline_monotonic)
            or job_timeout_s != selected.timeout_ms / 1000.0):
        raise ValueError("JOB_TIMEOUT_BINDING_MISMATCH")
    deadline = job_deadline_monotonic
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError("JOB_DEADLINE_EXPIRED")
    # C-3's integer max is only an admission ceiling; its effective expiry is
    # the same absolute monotonic deadline used by the PPU Job.
    route_wire = {key: value for key, value in asdict(route).items()
                  if key not in ("options_json", "target", "operations")}
    if route.operations is not None:
        route_wire["operations"] = list(route.operations)
    extra = ({"expected_engine_selection_sha256": expected_engine_selection_sha256}
             if expected_engine_selection_sha256 is not None else {})
    if profile is not None:
        extra["profile"] = dict(profile)
    opened = client.open_job_session(
        job_id=job_id, sites=[site_id], max_runtime_s=math.ceil(remaining),
        provider_route=route_wire,
        deadline_monotonic=deadline, **extra)
    if (opened.get("provider_route") != route_wire
            or opened.get("deadline_monotonic") != deadline):
        if isinstance(opened.get("session_id"), str):
            client.call("close_session", session_id=opened["session_id"])
        raise ValueError("SESSION_BINDING_MISMATCH")
    if expected_engine_selection_sha256 is not None and (
        opened.get("worker_engine_selection_sha256") != expected_engine_selection_sha256
        or type(opened.get("epoch")) is not str
        or re.fullmatch(r"[0-9a-f]{32}", opened["epoch"]) is None
    ):
        if isinstance(opened.get("session_id"), str):
            client.call("close_session", session_id=opened["session_id"])
        raise ValueError("WORKER_ENGINE_RECEIPT_MISMATCH")
    if expected_worker_identity is not None and opened.get("identity") != dict(expected_worker_identity):
        if isinstance(opened.get("session_id"), str):
            client.call("close_session", session_id=opened["session_id"])
        raise ValueError("WORKER_FPGA_IDENTITY_MISMATCH")
    return BoundSession(opened["session_id"], job_id, route,
                        selected.timeout_ms, selected.timeout_source, deadline,
                        opened.get("epoch") if expected_engine_selection_sha256 is not None else None,
                        opened.get("worker_engine_selection_sha256")
                        if expected_engine_selection_sha256 is not None else None,
                        opened.get("stage_events") is True)



async def execute_neutral_memory(
    client: Any, *, product_root: Path, active_asset_set: Mapping[str, Any],
    job_id: str, site_id: int, target: str, operation: str, image: bytes,
    image_root: Path, job_binding: Mapping[str, Any],
    job_deadline_monotonic: float, job_timeout_s: float,
    attempt: int = 1, stage_event=None, fpga_identity_guard=None,
) -> dict[str, Any]:
    """Execute the admitted no-erase Profile v2 through the existing C-3 path.

    The caller owns the Runtime Job lease and supplies the admitted Binding,
    not the Manager's unchecked intent. Resolve the Resource from the PPU's
    own Active Set; the selected Worker (not Bundle data or legacy engine)
    supplies platform, capability and same-boot FPGA observations.
    No automatic fallback and no live provider registration here.
    """
    from plasma_core import job_timing
    from plasma_core.errors import ErrorCode, PlasmaError
    from plasma_interfaces.site_worker_c3 import run_job_operations
    from plasma_opf import bundle_v3, profile_v2
    import ppu_asset_set

    def need(ok: bool, code: str) -> None:
        if not ok:
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED, code)

    observed = await job_timing.in_thread(
        "neutral_resource", ppu_asset_set.read_active_resource_identity, product_root)
    resource = observed["resource_set"]
    digest = observed["asset_set_sha256"]
    need(active_asset_set.get("state") == "ACTIVE"
         and active_asset_set.get("asset_set_sha256") == digest
         and active_asset_set.get("generation") == observed["generation"]
         and job_binding.get("asset_set_sha256") == digest
         and job_binding.get("generation") == observed["generation"]
         and job_binding.get("resource_set_sha256") == observed["resource_set_sha256"],
         "NEUTRAL_ACTIVE_SET_MISMATCH")
    constraints, abi = resource["constraints"], resource["abi"]
    need("memory_base" in constraints and constraints["icpn"] == target
         and resource["fpga_package"] is None and abi["transport"] == "fpga",
         "NEUTRAL_MEMORY_ROUTE_REQUIRED")
    kinds = {p["kind"]: p["id"] for p in resource["packages"]}
    provider, profile = kinds["platform-provider"], kinds["programming-profile"]
    need(operation in ("programming", "read")
         and job_binding.get("operation") == operation
         and job_binding.get("site_id") == site_id
         and job_binding.get("profile") == profile
         and job_binding.get("target_finalization") == "NO_RESET",
         "NEUTRAL_JOB_BINDING_MISMATCH")
    operations = (tuple(bundle_v3.normalize_operations(job_binding.get("operations")))
                  if operation == "programming" else None)
    need((operations is None and image == b"") or
         (operations in (("program",), ("verify",), ("program", "verify"))
          and type(image) is bytes and bool(image)), "NEUTRAL_OPERATIONS_UNSUPPORTED")
    address, length = (job_binding["range"][key] for key in ("address", "length"))
    asset = (bundle_v3.image_asset_descriptor(resource, image, load_address=address)
             if operations is not None else None)
    expected = bundle_v3.job_image_binding(
        resource, asset, ppu_id=job_binding["ppu_id"], site_id=site_id,
        operation=operation, address=address, length=length, operations=operations)
    binding_sha = bundle_v3.sha256_hex(bundle_v3.canonical_json(expected))
    need(all(job_binding.get(k) == v for k, v in expected.items())
         and job_binding.get("job_binding_sha256") == binding_sha,
         "NEUTRAL_JOB_BINDING_MISMATCH")
    remaining = job_deadline_monotonic - time.monotonic()
    need(math.isfinite(remaining) and remaining > 0, "JOB_DEADLINE_EXPIRED")
    status = await job_timing.in_thread("neutral_worker_status", client.call,
                                       "status", timeout_s=remaining)
    rows = [row for row in status.get("provider_adapters", ())
            if (row.get("provider_package"), row.get("transport"), row.get("driver_abi"))
            == (provider, abi["transport"], abi["driver_abi"])]
    need(len(rows) == 1, "NEUTRAL_PROVIDER_NOT_INSTALLED")
    selected = rows[0]
    need(not selected.get("not_ready") and site_id in selected["supported_sites"]
         and operation in selected["operations"], "NEUTRAL_PROVIDER_NOT_READY")
    identity = selected["identity"]
    need(identity.get("status") == "IMAGE"
         and bool(identity.get("image_id"))
         and identity.get("boot_id") == Path("/proc/sys/kernel/random/boot_id").read_text().strip()
         and ppu_provider_contract.SHA64.fullmatch(str(identity.get("firmware_sha256"))) is not None,
         "NEUTRAL_FPGA_IDENTITY_UNVERIFIED")
    if fpga_identity_guard is not None:
        fpga_identity_guard(dict(identity))
    caps = profile_v2.installed_capabilities(provider, selected["execution_procedures"])
    execution = profile_v2.managed_execution_identity(
        resource, caps, job_id=job_id, job_binding=expected, asset_set_sha256=digest,
        target_finalization="NO_RESET")
    need(all(job_binding.get(k) == v for k, v in execution.items()),
         "NEUTRAL_EXECUTION_PLAN_MISMATCH")
    timeout_ms = round(job_timeout_s * 1000)
    need(timeout_ms / 1000 == job_timeout_s and 0 < timeout_ms <= 3600000,
         "NEUTRAL_TIMEOUT_INVALID")
    policy = TimeoutPolicy(timeout_ms, 3600000)
    selection = {"schema": "plasma.opf.programming.v1", "provider": provider,
                 "profile": profile, "options": {}}
    hardware = {**selected["platform"], "sites": selected["supported_sites"],
                "driver_abi": abi["driver_abi"], "loaded_fpga_package": None,
                "fpga_identity_proven": True, "worker_identity": identity}
    snapshot = profile_v2.profile_from_resource_set(resource)
    bound = None

    def open_session() -> dict[str, Any]:
        nonlocal bound
        bound = open_provider_job_session(
            client, product_root=product_root, asset_set_sha256=digest,
            selection=selection, policy=policy, job_id=job_id, target=target,
            operation=operation, operations=operations, site_id=site_id,
            image_size=len(image), hardware=hardware,
            job_deadline_monotonic=job_deadline_monotonic,
            job_timeout_s=job_timeout_s, profile=snapshot.data,
            expected_worker_identity=identity)
        return {"session_id": bound.session_id, "stage_events": bound.stage_events}

    result = await run_job_operations(
        client, operation=operation, operations=operations, job_id=job_id,
        site_id=site_id, icpn=target, image=image or None, image_root=image_root,
        max_runtime_s=math.ceil(job_timeout_s), session_factory=open_session,
        address=address, length=length, attempt=attempt, stage_event=stage_event)
    if (bound is None or result.get("safe_off") is not True
            or ("program" in (operations or ()) and
                result["steps"]["program"].get("image_sha256") != asset["sha256"])):
        raise PlasmaError(ErrorCode.INTERFACE_FAILURE, "NEUTRAL_RECEIPT_UNPROVEN",
                          context={"outcome_unknown": "program" in (operations or ())})
    return {**result, "opf_provider_package": provider, "opf_profile_package": profile,
            "opf_asset_set_sha256": digest, "opf_profile_sha256": snapshot.sha256,
            "opf_driver_abi": bound.route.driver_abi, "job_binding_sha256": binding_sha}
