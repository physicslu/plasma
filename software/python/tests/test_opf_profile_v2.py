"""Host-only tests. No Provider processes, sockets, Site hardware or DUT.

The Mock Vendor Provider intentionally uses no OpenOCD/Tcl/Session model, and
the Mock Hardware is an in-memory recorder, not an installed PPU Runtime.
Jobs are real ``plasma.opf.job-image-binding.v1`` documents built by the
existing bundle_v3 code from the committed Site 2 operations Route.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from plasma_opf import bundle_v3
from plasma_opf.profile_v2 import (
    EXECUTION_CAPABILITIES_SCHEMA, HARDWARE_CAPABILITIES_SCHEMA, PLAN_SCHEMA,
    PROFILE_SCHEMA, ProfileV2Error, Snapshot, build_execution_plan,
    finalization_record, parse_hardware_action_capabilities, parse_profile_v2,
    parse_provider_execution_capabilities,
)

REPO = Path(__file__).resolve().parents[3]
ROUTE = REPO / "data/opf/programming-routes/z2-site2-stm32f103c8t6-operations.json"
BASELINE_LOCK = REPO / ("data/ic-support/manufacturer-baseline/"
                        "stm32f103c8t6-manufacturer-only-v1.lock.json")
B = "b" * 64
FLASH = 0x0800_0000
IMAGE = bytes(range(256)) * 8  # 2 KiB


def resource():
    return bundle_v3.resource_set_descriptor(bundle_v3.load_route(ROUTE))


def binding(operations=("erase", "program", "verify"), *, read=None, erase=None, site=2):
    res = resource()
    if read is not None:
        return bundle_v3.job_image_binding(res, ppu_id="ppu-1", site_id=site,
                                           operation="read", address=read[0], length=read[1])
    if erase is not None:
        return bundle_v3.job_image_binding(res, ppu_id="ppu-1", site_id=site,
                                           operation="programming", operations=["erase"],
                                           address=erase[0], length=erase[1])
    asset = bundle_v3.image_asset_descriptor(res, IMAGE)
    return bundle_v3.job_image_binding(res, asset, ppu_id="ppu-1", site_id=site,
                                       operation="programming", operations=list(operations))


def profile(*, provider="mock-vendor", steps=None, settings=None, power="external",
            completion=None, read_steps=True):
    doc = {
        "schema": PROFILE_SCHEMA,
        "identity": {"profile_id": "example-v2", "part_number": "LOCAL-001",
                     "manufacturer_icpn": "STM32F103C8T6"},
        "provider": {"id": provider, "settings": settings if settings is not None
                     else {"api_mode": "rom_isp"}},
        "hardware": {"power_source": power},
        "memory": {"regions": [
            {"id": "main_flash", "address": FLASH, "size": 65536, "erase_unit": 1024,
             "program_unit": 2, "operations": ["erase", "program", "verify", "read"]},
            {"id": "system_memory", "address": 0x1FFF_F000, "size": 2048,
             "erase_unit": 2048, "program_unit": 2, "operations": ["read"]}]},
        "workflows": {"programming": {"steps": steps if steps is not None else [
            {"id": "main", "type": "provider.execute", "procedure": "programming"}]}},
    }
    if read_steps:
        doc["workflows"]["read"] = {"steps": [
            {"id": "read", "type": "provider.execute", "procedure": "read"}]}
    if completion is not None:
        doc["completion"] = completion
    return doc


def provider(*, name="mock-vendor", segmented=False, final=("NO_RESET",)):
    return {
        "schema": EXECUTION_CAPABILITIES_SCHEMA,
        "provider_id": name,
        "hardware_callback": False,
        "procedures": [
            {"id": "programming", "operations": ["erase", "program", "verify"],
             "segmented": segmented, "finalizations": list(final)},
            {"id": "read", "operations": ["read"], "segmented": False,
             "finalizations": ["NO_RESET"]},
        ],
    }


def hardware():
    return {
        "schema": HARDWARE_CAPABILITIES_SCHEMA,
        "actions": ["power.set", "power.wait_good", "signal.set", "reset.set", "delay"],
        "power_domains": ["vdd"], "reset_ids": ["nrst"],
        "signal_ids": ["boot0"],
    }


def plan(p=None, c=None, hw=None, *, job=None, **kw):
    return build_execution_plan(
        parse_profile_v2(profile() if p is None else p),
        parse_provider_execution_capabilities(provider() if c is None else c),
        job_id="job-mock-1", job_binding=binding() if job is None else job,
        asset_set_sha256=B,
        hardware_capabilities=(parse_hardware_action_capabilities(hw)
                               if hw is not None else None), **kw)


def denied(code, fn, *args, **kw):
    with pytest.raises(ProfileV2Error) as exc:
        fn(*args, **kw)
    assert exc.value.code == code


class MockVendor:
    """Independent vendor-SDK style Provider: one call per Plan segment."""
    def __init__(self, calls, end_state="NOT_OBSERVED"):
        self.calls, self.end_state = calls, end_state

    def execute(self, procedure, operations, finalize):
        self.calls.append(("vendor-sdk", procedure, tuple(operations), finalize))
        return "PASS"


class MockHardware:
    def __init__(self, calls):
        self.calls = calls

    def execute(self, action, step):
        self.calls.append(("hardware", action, step.get("state")))
        return "PASS"


def run_mock(built, vendor, fixture):
    """Host-only walk of a Plan; NOT an installed PPU Runtime."""
    data = built.data
    last = data["target_finalization"]["applied_by_step"]
    for step in data["steps"]:
        if step["type"] == "provider.execute":
            finalize = data["target_finalization"]["requested"] if step["id"] == last \
                else "NO_RESET"
            assert vendor.execute(step["procedure"], step["operations"], finalize) == "PASS"
        else:
            assert fixture.execute(step["action"], step) == "PASS"
    return finalization_record(built, vendor.end_state)


# --- Snapshot / identity -------------------------------------------------

def test_single_call_vendor_provider_and_immutable_snapshot():
    record = profile()
    snap = parse_profile_v2(record)
    record["memory"]["regions"].clear()
    assert len(snap.data["memory"]["regions"]) == 2
    assert hashlib.sha256(snap.canonical_json).hexdigest() == snap.sha256
    assert parse_profile_v2(snap.canonical_json).sha256 == snap.sha256
    built = plan()
    assert built.data["schema"] == PLAN_SCHEMA
    assert [s["operations"] for s in built.data["steps"]] == [["erase", "program", "verify"]]
    assert built.data["memory_region"]["id"] == "main_flash"
    assert built.sha256 == plan().sha256


def test_defaults_are_normalized_into_the_snapshot():
    p = profile()
    del p["hardware"]
    snap = parse_profile_v2(p)
    assert snap.data["completion"] == {"permitted": ["NO_RESET"]}
    assert snap.data["hardware"] == {"power_source": "external"}
    assert plan(p).data["target_finalization"] == {"requested": "NO_RESET",
                                                   "applied_by_step": "main"}


def test_plan_digest_binds_profile_job_binding_and_finalization():
    p = profile()
    original = plan(p)
    p["provider"]["settings"]["api_mode"] = "different"
    assert plan(p).sha256 != original.sha256
    assert plan(job=binding(site=3)).sha256 != original.sha256
    allow = profile(completion={"permitted": ["NO_RESET", "RESET_HALT"]})
    caps = provider(final=("NO_RESET", "RESET_HALT"))
    assert plan(allow, caps).sha256 != plan(allow, caps,
                                            target_finalization="RESET_HALT").sha256


def test_same_contract_with_another_provider_and_no_openocd_required():
    built = plan(profile(provider="independent-sdk", settings={"boot_method": "rom"}),
                 provider(name="independent-sdk"))
    assert built.data["provider_id"] == "independent-sdk"
    text = built.canonical_json.decode().lower()
    assert "tcl" not in text and "openocd" not in text


# --- Profile parsing -----------------------------------------------------

def test_bad_profile_schema_and_fields_are_rejected():
    p = profile()
    p["schema"] = "plasma.programming-profile.v1"
    denied("PROFILE_SCHEMA_UNSUPPORTED", parse_profile_v2, p)
    p = profile()
    p["arbitrary_tcl"] = "shutdown"
    denied("PROFILE_FIELDS_INVALID", parse_profile_v2, p)
    p = profile()
    p["identity"]["approval"] = "required"
    denied("PROFILE_IDENTITY_INVALID", parse_profile_v2, p)
    p = profile()
    p["workflows"]["flash_cycle"] = p["workflows"]["programming"]
    denied("WORKFLOWS_INVALID", parse_profile_v2, p)


@pytest.mark.parametrize("ops", [
    [], ["verify", "erase"], ["erase", "erase"], ["read"], ["flash_cycle"],
    ["erase", "program", "verify", "read"]])
def test_invalid_workflow_operation_declarations(ops):
    p = profile(steps=[{"id": "main", "type": "provider.execute",
                        "procedure": "programming", "operations": ops}])
    denied("OPERATIONS_INVALID", parse_profile_v2, p)


def test_read_workflow_is_one_independent_provider_step():
    p = profile()
    p["workflows"]["read"]["steps"][0]["operations"] = ["program"]
    denied("OPERATIONS_INVALID", parse_profile_v2, p)
    p = profile()
    p["workflows"]["read"]["steps"].append(
        {"id": "again", "type": "provider.execute", "procedure": "read"})
    denied("READ_SEGMENTATION_UNSUPPORTED", parse_profile_v2, p)


def test_duplicate_id_and_unknown_step_denied():
    p = profile()
    steps = p["workflows"]["programming"]["steps"]
    steps.append(copy.deepcopy(steps[0]))
    denied("WORKFLOW_STEP_ID_DUPLICATE", parse_profile_v2, p)
    steps[1]["id"] = "second"
    steps[1]["type"] = "raw.tcl"
    denied("STEP_TYPE_UNSUPPORTED", parse_profile_v2, p)


def test_duplicate_json_key_and_nonfinite_numbers_denied():
    denied("DUPLICATE_JSON_FIELD", parse_profile_v2, '{"schema":"one","schema":"two"}')
    p = profile()
    p["provider"]["settings"]["invalid"] = float("nan")
    denied("NON_JSON_VALUE", parse_profile_v2, p)


# --- Memory Regions ------------------------------------------------------

@pytest.mark.parametrize("change,code", [
    ({"size": 1000}, "MEMORY_REGION_GEOMETRY_INVALID"),          # not erase multiple
    ({"address": FLASH + 2}, "MEMORY_REGION_GEOMETRY_INVALID"),  # unaligned base
    ({"program_unit": 3}, "MEMORY_REGION_GEOMETRY_INVALID"),     # erase % program
    ({"size": True}, "MEMORY_REGION_GEOMETRY_INVALID"),
    ({"operations": ["read", "erase"]}, "MEMORY_REGION_OPERATIONS_INVALID"),
    ({"operations": ["flash_cycle"]}, "MEMORY_REGION_OPERATIONS_INVALID"),
    ({"mmio": True}, "MEMORY_REGION_FIELDS_INVALID"),
])
def test_memory_region_geometry_rejections(change, code):
    p = profile()
    p["memory"]["regions"][0].update(change)
    denied(code, parse_profile_v2, p)


def test_memory_regions_overlap_and_duplicates_denied():
    p = profile()
    p["memory"]["regions"][1]["address"] = FLASH + 63488
    denied("MEMORY_REGION_OVERLAP", parse_profile_v2, p)
    p = profile()
    p["memory"]["regions"][1]["id"] = "main_flash"
    denied("MEMORY_REGION_ID_DUPLICATE", parse_profile_v2, p)
    p = profile()
    p["memory"]["regions"] = []
    denied("MEMORY_REGIONS_INVALID", parse_profile_v2, p)


def test_job_range_must_sit_in_an_eligible_region():
    p = profile()
    p["memory"]["regions"][0]["size"] = 1024  # image (2 KiB) no longer fits
    denied("MEMORY_RANGE_OUTSIDE_REGION", plan, p)
    p = profile()
    p["memory"]["regions"][0]["operations"] = ["program", "verify", "read"]
    denied("REGION_OPERATION_NOT_ELIGIBLE", plan, p)
    assert plan(p, job=binding(("program", "verify"))).data["job"]["operations"] == [
        "program", "verify"]
    # Split the route's Flash: the top 2 KiB becomes a read-only Region.
    p = profile()
    p["memory"]["regions"][0]["size"] = 63488
    p["memory"]["regions"][1]["address"] = FLASH + 63488
    denied("REGION_OPERATION_NOT_ELIGIBLE", plan, p,
           job=binding(erase=(FLASH + 63488, 1024)))
    assert plan(p, job=binding(read=(FLASH + 63488, 1024))).data["memory_region"]["id"] == \
        "system_memory"


def test_erase_alignment_uses_region_erase_unit():
    p = profile()
    p["memory"]["regions"][0]["erase_unit"] = 2048  # route says 1 KiB, Profile 2 KiB
    denied("MEMORY_RANGE_ALIGNMENT_INVALID", plan, p, job=binding(erase=(FLASH + 1024, 1024)))
    assert plan(p, job=binding(erase=(FLASH, 2048))).data["steps"][0]["operations"] == ["erase"]


# --- E/P/V/R from Job Binding v1 -----------------------------------------

@pytest.mark.parametrize("ops", [["erase", "program"], ["program"], ["verify"],
                                 ["program", "verify"], ["erase", "program", "verify"]])
def test_every_legal_epv_list_is_one_programming_plan(ops):
    built = plan(job=binding(ops))
    assert built.data["job"]["operation"] == "programming"
    assert [s["operations"] for s in built.data["steps"]] == [ops]


def test_read_is_an_independent_job_with_its_own_workflow():
    built = plan(job=binding(read=(FLASH, 4096)))
    assert built.data["job"]["operation"] == "read"
    assert built.data["job"]["operations"] == ["read"]
    assert [(s["procedure"], s["operations"]) for s in built.data["steps"]] == [
        ("read", ["read"])]
    denied("WORKFLOW_UNDEFINED", plan, profile(read_steps=False),
           job=binding(read=(FLASH, 4096)))


def test_binding_digest_equals_existing_verify_job_binding():
    res = resource()
    asset = bundle_v3.image_asset_descriptor(res, IMAGE)
    job = binding()
    expected = bundle_v3.verify_job_binding(
        job, res, asset, ppu_id="ppu-1", site_id=2, operation="programming",
        operations=["erase", "program", "verify"])
    built = plan(job=job)
    assert built.data["job"]["job_binding_sha256"] == expected
    assert built.data["job"]["site_id"] == 2
    assert built.data["job"]["range"] == {"address": FLASH, "length": len(IMAGE)}


@pytest.mark.parametrize("mutate,code", [
    (lambda b: b.update(schema="plasma.opf.job-image-binding.v0"), "JOB_BINDING_INVALID"),
    (lambda b: b.update(operation="flash_cycle"), "JOB_OPERATION_UNSUPPORTED"),
    (lambda b: b.update(operation="erase"), "JOB_OPERATION_UNSUPPORTED"),
    (lambda b: b.update(operations=["erase", "verify"]), "OPERATIONS_INVALID"),
    (lambda b: b.update(operations=["verify", "program"]), "OPERATIONS_INVALID"),
    (lambda b: b.update(site_id=True), "SITE_ID_INVALID"),
    (lambda b: b.update(site_id=9), "SITE_ID_INVALID"),
    (lambda b: b["range"].update(length=0), "JOB_RANGE_INVALID"),
])
def test_malformed_or_illegal_bindings_denied(mutate, code):
    job = binding()
    mutate(job)
    denied(code, plan, job=job)


def test_read_binding_cannot_carry_operations():
    job = binding(read=(FLASH, 1024))
    job["operations"] = ["read"]
    denied("OPERATIONS_INVALID", plan, job=job)


# --- Completion Policy / Target Finalization -----------------------------

def test_default_no_reset_and_unauthorized_finalization_denied():
    assert plan().data["target_finalization"]["requested"] == "NO_RESET"
    denied("FINALIZATION_NOT_AUTHORIZED", plan, target_finalization="RESET_RUN")
    denied("FINALIZATION_NOT_AUTHORIZED", plan, target_finalization="RESET_HALT")
    denied("FINALIZATION_INVALID", plan, target_finalization="reset run")
    denied("PROFILE_COMPLETION_INVALID", parse_profile_v2,
           profile(completion={"post_program_reset": "none"}))
    # NO_RESET is always permitted; a Profile cannot remove the safe default.
    denied("PROFILE_COMPLETION_INVALID", parse_profile_v2,
           profile(completion={"permitted": ["RESET_RUN"]}))


def test_profile_cannot_make_reset_run_the_implicit_default():
    # A Profile-level default would trigger RESET_RUN without Job intent.
    denied("PROFILE_COMPLETION_INVALID", parse_profile_v2,
           profile(completion={"target_finalization": "RESET_RUN",
                               "permitted": ["NO_RESET", "RESET_RUN"]}))
    allow = profile(completion={"permitted": ["NO_RESET", "RESET_RUN"]})
    caps = provider(final=("NO_RESET", "RESET_RUN"))
    assert plan(allow, caps).data["target_finalization"]["requested"] == "NO_RESET"
    assert plan(allow, caps, target_finalization="RESET_RUN").data[
        "target_finalization"]["requested"] == "RESET_RUN"


def test_read_job_always_no_reset():
    allow = profile(completion={"permitted": ["NO_RESET", "RESET_HALT", "RESET_RUN"]})
    caps = provider()
    caps["procedures"][1]["finalizations"] = ["NO_RESET", "RESET_HALT", "RESET_RUN"]
    read_job = binding(read=(FLASH, 1024))
    assert plan(allow, caps, job=read_job).data["target_finalization"]["requested"] == \
        "NO_RESET"
    for final in ("RESET_RUN", "RESET_HALT"):
        denied("READ_FINALIZATION_DENIED", plan, allow, caps, job=read_job,
               target_finalization=final)


def test_hardware_after_finalization_cannot_contradict_end_state():
    def flow(*tail):
        return [{"id": "run", "type": "provider.execute", "procedure": "programming"},
                *tail]
    off = {"id": "off", "type": "hardware.action", "action": "power.set",
           "domain_id": "vdd", "state": "off"}
    on = dict(off, id="on", state="on")
    hold = {"id": "hold", "type": "hardware.action", "action": "reset.set",
            "reset_id": "nrst", "state": "assert"}
    release = dict(hold, id="release", state="release")
    delay = {"id": "wait", "type": "hardware.action", "action": "delay", "duration_ms": 5}
    allow = {"permitted": ["NO_RESET", "RESET_HALT", "RESET_RUN"]}
    caps = provider(final=("NO_RESET", "RESET_HALT", "RESET_RUN"))
    hw, ev = hardware(), {"electrical_evidence": resolved_evidence()}
    p = profile(power="ppu", steps=flow(delay, off), completion=allow)
    p["electrical_evidence"] = electrical_ref()
    assert plan(p, caps, hw)  # NO_RESET then power off: consistent
    for final in ("RESET_HALT", "RESET_RUN"):
        denied("FINALIZATION_HARDWARE_CONFLICT", plan, p, caps, hw,
               target_finalization=final)
    for tail in ((release,), (hold,), (off, on)):
        q = profile(power="ppu", steps=flow(*tail), completion=allow)
        q["electrical_evidence"] = electrical_ref()
        for final in ("NO_RESET", "RESET_HALT", "RESET_RUN"):
            denied("FINALIZATION_HARDWARE_CONFLICT", plan, q, caps, hw,
                   target_finalization=final, **ev)
    # Resets before the finalizing segment are untouched by this rule.
    q = profile(steps=[hold, release, *flow()], completion=allow)
    assert plan(q, caps, hw, target_finalization="RESET_RUN")


def test_provider_must_support_requested_finalization():
    allow = profile(completion={"permitted": ["NO_RESET", "RESET_HALT", "RESET_RUN"]})
    # A Procedure that always ends in reset run (the current ABI-v5 adapter
    # shape) cannot honour the NO_RESET default.
    denied("FINALIZATION_UNSUPPORTED", plan, profile(), provider(final=("RESET_RUN",)))
    denied("FINALIZATION_UNSUPPORTED", plan, allow, provider(),
           target_finalization="RESET_HALT")
    built = plan(allow, provider(final=("NO_RESET", "RESET_RUN")),
                 target_finalization="RESET_RUN")
    assert built.data["target_finalization"]["requested"] == "RESET_RUN"


def test_requested_vs_observed_finalization_is_never_upgraded():
    assert finalization_record(plan()) == {
        "requested": "NO_RESET", "observed": "NOT_OBSERVED", "verified": False}
    # Even a HALTED observation does not turn "reset not requested" into a claim.
    assert finalization_record(plan(), "HALTED")["verified"] is False
    allow = profile(completion={"permitted": ["NO_RESET", "RESET_HALT"]})
    halted = plan(allow, provider(final=("NO_RESET", "RESET_HALT")),
                  target_finalization="RESET_HALT")
    assert finalization_record(halted)["verified"] is False
    assert finalization_record(halted, "RUNNING")["verified"] is False
    assert finalization_record(halted, "HALTED")["verified"] is True
    denied("OBSERVED_STATE_INVALID", finalization_record, halted, "VERIFIED")


# --- Electrical evidence reference ---------------------------------------

def electrical_ref():
    lock = json.loads(BASELINE_LOCK.read_text())
    return {"manufacturer_baseline_id": lock["baseline_id"],
            "sha256": lock["canonical_file_sha256"]}


def resolved_evidence():
    """The approved electrical reference a caller supplies from the locked baseline.

    The Product consumes the frozen baseline data by digest; resolving it from
    manufacturer research is the Catalog side's responsibility.
    """
    import hashlib
    lock = json.loads(BASELINE_LOCK.read_text())
    raw = (REPO / lock["baseline_path"]).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == lock["canonical_file_sha256"]
    baseline = json.loads(raw)
    return {"manufacturer_baseline_id": baseline["baseline_id"],
            "sha256": lock["canonical_file_sha256"], "icpn": baseline["target"]["icpn"]}


def test_electrical_evidence_reuses_existing_ic_support_baseline():
    p = profile()
    p["electrical_evidence"] = electrical_ref()
    assert plan(p).data["electrical_evidence"]["status"] == "UNRESOLVED"
    built = plan(p, electrical_evidence=resolved_evidence())
    assert built.data["electrical_evidence"] == {
        "reference": electrical_ref(), "status": "RESOLVED",
        "site_electrical_compatibility": "not_evaluated"}
    # Only a reference: no voltage values are copied into the Profile or Plan.
    assert "vdd" not in json.dumps(p["electrical_evidence"]).lower()
    wrong = dict(resolved_evidence(), sha256="c" * 64)
    denied("ELECTRICAL_EVIDENCE_MISMATCH", plan, p, electrical_evidence=wrong)
    denied("ELECTRICAL_EVIDENCE_MISMATCH", plan, electrical_evidence=resolved_evidence())
    wrong = dict(resolved_evidence(), manufacturer_baseline_id="other-baseline-v1")
    denied("ELECTRICAL_EVIDENCE_MISMATCH", plan, p, electrical_evidence=wrong)
    denied("ELECTRICAL_EVIDENCE_INVALID", plan, p,
           electrical_evidence={"sha256": electrical_ref()["sha256"]})
    assert plan().data["electrical_evidence"]["status"] == "NOT_REFERENCED"
    p["electrical_evidence"]["sha256"] = "XYZ"
    denied("ELECTRICAL_EVIDENCE_INVALID", parse_profile_v2, p)


def test_power_enable_requires_resolved_electrical_evidence():
    p = profile(power="ppu", steps=[
        {"id": "on", "type": "hardware.action", "action": "power.set",
         "domain_id": "vdd", "state": "on"},
        {"id": "run", "type": "provider.execute", "procedure": "programming"}])
    denied("ELECTRICAL_EVIDENCE_REQUIRED", plan, p, hw=hardware())
    p["electrical_evidence"] = electrical_ref()
    denied("ELECTRICAL_EVIDENCE_REQUIRED", plan, p, hw=hardware())
    assert plan(p, hw=hardware(), electrical_evidence=resolved_evidence()).data["steps"]


def test_exact_icpn_must_match_binding_and_electrical_baseline():
    # Job Binding v1 carries the Resource Set ICPN (STM32F103C8T6).
    p = profile()
    p["identity"]["manufacturer_icpn"] = "STM32F103CBT6"
    denied("ICPN_MISMATCH", plan, p)
    job = binding()
    job["icpn"] = "STM32F103C8T7"
    denied("ICPN_MISMATCH", plan, job=job)
    del job["icpn"]
    denied("ICPN_MISMATCH", plan, job=job)
    # The baseline must describe the exact part, not a family sibling.
    p = profile()
    p["electrical_evidence"] = electrical_ref()
    sibling = dict(resolved_evidence(), icpn="STM32F103C8T7")
    denied("ELECTRICAL_EVIDENCE_ICPN_MISMATCH", plan, p, electrical_evidence=sibling)
    assert resolved_evidence()["icpn"] == "STM32F103C8T6"


# --- Hardware + Mock Vendor / Mock Hardware execution --------------------

def test_external_power_can_be_monitored_but_not_driven():
    denied("EXTERNAL_POWER_CONTROL_DENIED", parse_profile_v2, profile(steps=[
        {"id": "on", "type": "hardware.action", "action": "power.set",
         "domain_id": "vdd", "state": "on"},
        {"id": "run", "type": "provider.execute", "procedure": "programming"}]))
    p = profile(steps=[
        {"id": "sense", "type": "hardware.action",
         "action": "power.wait_good", "domain_id": "vdd", "timeout_ms": 1000},
        {"id": "program", "type": "provider.execute", "procedure": "programming"}])
    assert [s["id"] for s in plan(p, hw=hardware()).data["steps"]] == ["sense", "program"]
    denied("HARDWARE_ACTION_UNSUPPORTED", plan, p)


def test_hw_before_after_mock_vendor_single_execute():
    p = profile(power="ppu", steps=[
        {"id": "on", "type": "hardware.action", "action": "power.set",
         "domain_id": "vdd", "state": "on"},
        {"id": "good", "type": "hardware.action", "action": "power.wait_good",
         "domain_id": "vdd", "timeout_ms": 1000},
        {"id": "program", "type": "provider.execute", "procedure": "programming"},
        {"id": "off", "type": "hardware.action", "action": "power.set",
         "domain_id": "vdd", "state": "off"}])
    p["electrical_evidence"] = electrical_ref()
    built = plan(p, hw=hardware(), electrical_evidence=resolved_evidence())
    calls: list = []
    record = run_mock(built, MockVendor(calls), MockHardware(calls))
    assert calls == [
        ("hardware", "power.set", "on"),
        ("hardware", "power.wait_good", None),
        ("vendor-sdk", "programming", ("erase", "program", "verify"), "NO_RESET"),
        ("hardware", "power.set", "off")]
    assert record == {"requested": "NO_RESET", "observed": "NOT_OBSERVED",
                      "verified": False}


def test_segmented_provider_with_interleaved_hardware_mock():
    steps = [
        {"id": "first", "type": "provider.execute", "procedure": "programming",
         "operations": ["erase"]},
        {"id": "reset", "type": "hardware.action", "action": "reset.set",
         "reset_id": "nrst", "state": "assert"},
        {"id": "second", "type": "provider.execute", "procedure": "programming",
         "operations": ["program", "verify"]},
    ]
    p = profile(steps=steps, completion={"permitted": ["NO_RESET", "RESET_HALT"]})
    denied("PROVIDER_SEGMENTATION_UNSUPPORTED", plan, p, provider(), hardware())
    caps = provider(segmented=True, final=("NO_RESET", "RESET_HALT"))
    built = plan(p, caps, hardware(), target_finalization="RESET_HALT")
    calls: list = []
    record = run_mock(built, MockVendor(calls, "HALTED"), MockHardware(calls))
    assert calls == [
        ("vendor-sdk", "programming", ("erase",), "NO_RESET"),
        ("hardware", "reset.set", "assert"),
        ("vendor-sdk", "programming", ("program", "verify"), "RESET_HALT")]
    assert record["verified"] is True
    # A verify-only Job drops the empty erase segment but keeps hardware steps.
    only = plan(p, caps, hardware(), job=binding(["verify"]))
    assert [s["id"] for s in only.data["steps"]] == ["reset", "second"]
    assert only.data["target_finalization"]["applied_by_step"] == "second"


def test_segment_declarations_must_partition_epv_in_order():
    bad = profile(steps=[
        {"id": "a", "type": "provider.execute", "procedure": "programming",
         "operations": ["program"]},
        {"id": "b", "type": "provider.execute", "procedure": "programming",
         "operations": ["erase"]}])
    denied("SEGMENT_OPERATIONS_INVALID", parse_profile_v2, bad)
    bad = profile(steps=[
        {"id": "a", "type": "provider.execute", "procedure": "programming"},
        {"id": "b", "type": "provider.execute", "procedure": "programming",
         "operations": ["verify"]}])
    denied("SEGMENT_OPERATIONS_INVALID", parse_profile_v2, bad)


def test_unsupported_operations_and_capabilities_denied():
    denied("PROVIDER_ID_MISMATCH", plan, profile(), provider(name="other"))
    caps = provider()
    caps["procedures"][0]["operations"] = ["program", "verify"]
    denied("PROCEDURE_OPERATIONS_UNSUPPORTED", plan, profile(), caps)
    assert plan(profile(), caps, job=binding(["program"])).data["steps"]
    p = profile(steps=[
        {"id": "gpio", "type": "hardware.action", "action": "signal.set",
         "signal_id": "boot0", "state": "active"},
        {"id": "run", "type": "provider.execute", "procedure": "programming"}])
    denied("HARDWARE_ACTION_UNSUPPORTED", plan, p)
    hw = hardware()
    hw["signal_ids"] = []
    denied("SIGNAL_UNSUPPORTED", plan, p, provider(), hw)
    p = profile()
    p["workflows"]["programming"]["steps"][0]["procedure"] = "missing"
    denied("PROCEDURE_UNSUPPORTED", plan, p)
    caps = provider()
    caps["procedures"][0]["finalizations"] = []
    denied("PROCEDURE_FINALIZATIONS_INVALID", parse_provider_execution_capabilities, caps)
    caps = provider()
    caps["procedures"][0]["completion"] = {"auto_run": False}
    denied("PROCEDURE_FIELDS_INVALID", parse_provider_execution_capabilities, caps)


def test_hardware_action_invalid_and_missing_procedure():
    denied("PROVIDER_STEP_REQUIRED", parse_profile_v2, profile(steps=[
        {"id": "only", "type": "hardware.action", "action": "delay", "duration_ms": 10}]))
    denied("HARDWARE_TIMEOUT_INVALID", parse_profile_v2, profile(steps=[
        {"id": "step", "type": "hardware.action", "action": "delay", "duration_ms": 0},
        {"id": "run", "type": "provider.execute", "procedure": "programming"}]))


def test_identity_inputs_and_callback_runtime_denied():
    denied("ASSET_SET_SHA_INVALID", build_execution_plan,
           parse_profile_v2(profile()), parse_provider_execution_capabilities(provider()),
           job_id="job-1", job_binding=binding(), asset_set_sha256="not-a-sha")
    caps = provider()
    caps["hardware_callback"] = True
    denied("HARDWARE_CALLBACK_NOT_IMPLEMENTED", parse_provider_execution_capabilities, caps)
    doc = profile(settings={"vendor_mode": "special", "vendor_flags": [1, 2]})
    assert plan(doc).data["provider_settings"] == doc["provider"]["settings"]
    assert "site_lease_granted" not in plan(doc).data


def test_forged_snapshots_fail_closed():
    good = parse_profile_v2(profile())
    caps = parse_provider_execution_capabilities(provider())
    kw = dict(job_id="job-mock-1", job_binding=binding(), asset_set_sha256=B)
    denied("PROFILE_SNAPSHOT_CHANGED", build_execution_plan,
           Snapshot(good.canonical_json, "0" * 64), caps, **kw)
    denied("CAPABILITIES_SNAPSHOT_CHANGED", build_execution_plan,
           good, Snapshot(caps.canonical_json, "0" * 64), **kw)


def test_existing_bundle_v3_and_binding_v1_unchanged():
    assert bundle_v3.JOB_BINDING_SCHEMA == "plasma.opf.job-image-binding.v1"
    assert bundle_v3.PROGRAMMING == "programming"
    job = binding()
    assert set(job) == {"schema", "resource_set_sha256", "operation", "range",
                        "image_asset_sha256", "ppu_id", "site_id", "icpn", "profile",
                        "operations"}
    assert "read" not in bundle_v3.SEQUENCE_OPERATIONS
    # The Plan reads the Binding; it never rewrites it.
    before = bundle_v3.canonical_json(job)
    plan(job=job)
    assert bundle_v3.canonical_json(job) == before


# ------------------------------------------ Phase 2: Resource-derived Profile

from plasma_opf import profile_v2 as _pv2  # noqa: E402


def _route_doc(completion=None):
    """The shipped Route, with its Completion Policy replaced (None: absent)."""
    data = json.loads(ROUTE.read_text())
    data["profile"].pop("completion", None)
    if completion is not None:
        data["profile"]["completion"] = completion
    return data


def test_shipped_c8t6_route_permits_every_finalization_with_no_reset_default():
    """Owner Gate 1 2026-11-29 (R-1 = a): the physical C8T6 Route permits
    NO_RESET, RESET_HALT and RESET_RUN; a Job still defaults to NO_RESET."""
    route = bundle_v3.parse_route(json.loads(ROUTE.read_text()))
    resource = bundle_v3.resource_set_descriptor(route)
    assert resource["constraints"]["completion_permitted"] == [
        "NO_RESET", "RESET_HALT", "RESET_RUN"]
    assert _pv2.profile_from_resource_set(resource).data["completion"] == {
        "permitted": ["NO_RESET", "RESET_HALT", "RESET_RUN"]}


def test_route_without_completion_keeps_its_resource_digest_and_permits_no_reset_only():
    route = bundle_v3.parse_route(_route_doc())
    resource = bundle_v3.resource_set_descriptor(route)
    assert "completion_permitted" not in resource["constraints"]
    assert all(not f["path"].endswith(bundle_v3.COMPLETION_FILE)
               for p in resource["packages"] for f in p["files"])
    profile = _pv2.profile_from_resource_set(resource)
    assert profile.data["completion"] == {"permitted": ["NO_RESET"]}
    assert profile.data["identity"]["manufacturer_icpn"] == "STM32F103C8T6"


def test_route_completion_travels_in_the_profile_package_and_resource_set():
    route = bundle_v3.parse_route(_route_doc({"permitted": ["NO_RESET", "RESET_RUN"]}))
    resource = bundle_v3.resource_set_descriptor(route)
    assert resource["constraints"]["completion_permitted"] == ["NO_RESET", "RESET_RUN"]
    built = bundle_v3.build_user_image_bundle(route, IMAGE)
    # The PPU re-derives the same Resource Set (and so the same Profile) from bytes.
    derived, _image = bundle_v3.identity_from_archive(built.archive)
    assert derived == resource
    assert _pv2.profile_from_resource_set(derived).sha256 == \
        _pv2.profile_from_resource_set(resource).sha256
    plain = bundle_v3.resource_set_descriptor(bundle_v3.parse_route(_route_doc()))
    assert bundle_v3.resource_set_sha256(plain) != bundle_v3.resource_set_sha256(resource)


@pytest.mark.parametrize("completion", [
    {"permitted": ["RESET_RUN"]},                 # NO_RESET is always permitted
    {"permitted": ["RESET_RUN", "NO_RESET"]},     # order
    {"permitted": ["NO_RESET", "TEST_RUN"]},      # not modelled
    {"permitted": []}, {"default": "RESET_RUN"}, ["NO_RESET"],
])
def test_invalid_route_completion_is_refused(completion):
    with pytest.raises(bundle_v3.BundleBuildError, match="ROUTE_COMPLETION_INVALID"):
        bundle_v3.parse_route(_route_doc(completion))


def test_managed_identity_is_bound_to_job_id_binding_and_finalization():
    route = bundle_v3.parse_route(_route_doc({"permitted": list(_pv2.FINALIZATIONS)}))
    resource = bundle_v3.resource_set_descriptor(route)
    asset = bundle_v3.image_asset_descriptor(resource, IMAGE)
    binding = bundle_v3.job_image_binding(resource, asset, ppu_id="ppu-1", site_id=2,
                                          operation="programming",
                                          operations=["erase", "program", "verify"])
    caps = _pv2.installed_capabilities("openocd-platform-reference",
                                       _pv2.SINGLE_SESSION_PROCEDURES)
    base = dict(job_id="job-1", job_binding=binding, asset_set_sha256=B,
                target_finalization="RESET_RUN")
    one = _pv2.managed_execution_identity(resource, caps, **base)
    assert one["target_finalization"] == "RESET_RUN"
    for change in ({"job_id": "job-2"}, {"target_finalization": "RESET_HALT"},
                   {"asset_set_sha256": "c" * 64},
                   {"job_binding": {**binding, "site_id": 1}}):
        other = _pv2.managed_execution_identity(resource, caps, **{**base, **change})
        assert other["execution_plan_sha256"] != one["execution_plan_sha256"]
    # The Binding never carries the Plan digest (no circular hash).
    assert "execution_plan_sha256" not in binding
