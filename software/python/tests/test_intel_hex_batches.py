"""An Intel HEX Batch in the Manager: refusal, the operator's approval, and what
the Receipt proves. The PPU is a fake that answers with the real plan contract."""
from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path

import pytest

from plasma_manager.bootstrap import PPU_CLASS_PHYSICAL
from plasma_manager.programming import ProgrammingError
from plasma_opf import bundle_v3

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "ps/runtime"), str(ROOT / "scripts"),
                str(ROOT / "utilities/plasmactl/src")]
from plasma_cli import programming as cli  # noqa: E402
from plasma_cli.api import FleetError  # noqa: E402
from plasma_cli.targets import Target  # noqa: E402
from ppu_site_adapter_abi5 import hex_file, hex_sections  # noqa: E402

from .test_customer_routes import (  # noqa: E402
    CUSTOMER_IC, OWN, REAL_TARGET, add, bench as customer_bench, load, order, refused, reports)
from .test_acknowledged_unknown_batches import restarted  # noqa: E402
from .test_programming_batch_targets import one, rig, with_start  # noqa: E402

BASE, SIZE, PAGE = 0x08000000, 0x10000, 1024
INSIDE = [(BASE, b"firmware"), (BASE + 0x2000, b"odd")]
CROSSING = [(BASE + SIZE - 8, bytes(range(16))), (0x1FFFF800, b"\x5a\xa5")]
DROPPED = [{"address": BASE + SIZE, "length": 8}, {"address": 0x1FFFF800, "length": 2}]


def answer(job, post, change):
    """Turn a fake terminal raw-binary Job into the C-3 answer for a HEX file."""
    asset, binding = post["image_asset"], post["job_binding"]
    plan = bundle_v3.image_plan(
        hex_sections(base64.b64decode(post["asset_base64"])), image_sha256=asset["sha256"],
        icpn=asset["icpn"], resource_set_sha256=binding["resource_set_sha256"],
        window=(binding["range"]["address"], binding["range"]["length"]), erase_unit=PAGE)[0]
    digest = bundle_v3.sha256_hex(bundle_v3.canonical_json(plan))
    if plan["dropped"] and binding.get("truncation_approval") != digest:
        safety = {"schema": "plasma.ppu.site-safety.v1", "class": "PRE_HARDWARE_DENIED",
                  "job_id": job["job_id"], "session_id": "5" * 32, "site": job["site_id"],
                  "operation": "programming", "stage": "run", "code": "TRUNCATION_REQUIRED",
                  "hardware_touched": False, "safe_off": None, "image_plan": plan, **change}
        job["state"] = job["result"]["state"] = "error"
        job["result"].update(details={}, error={
            "error_code": "E5002", "error_type": "INTERFACE_FAILURE", "message": "refused",
            "recoverable": False, "site_id": job["site_id"], "job_id": job["job_id"],
            "operation": "programming", "retry_count": 0, "context": {
                "site_worker_stage": "run", "outcome_unknown": False,
                "site_worker_code": "TRANSPORT_DENIED:" + safety["code"],
                "job_id": job["job_id"], "site_id": job["site_id"], "operation": "programming",
                "site_worker_safety": safety}})
        return
    details = job["result"]["details"]["programming"]
    details.update(image_plan=plan,
                   steps=bundle_v3.image_plan_steps(plan, post["operations"]))
    details.update(change)


def bench(tmp_path, change=None, **kw):
    batches, workflow, gateways, _ = rig(tmp_path, **kw)
    answer_as_hex(gateways, change)
    return batches, workflow, gateways


def answer_as_hex(gateways, change=None):
    for gateway in gateways.values():
        relay = gateway.relay

        def hexed(method, path, *, _relay=relay, _gateway=gateway, **kwargs):
            status, headers, raw = _relay(method, path, **kwargs)
            if method == "GET" and (path.startswith("/api/status") or path.endswith("/receipt")):
                payload = json.loads(raw)
                rows = [payload.get("job"), *payload.get("terminal_evidence", [])]
                for job in filter(None, rows):
                    child = _gateway.jobs.get(job["job_id"])
                    if child is not None and job.get("result") and job["state"] == "success":
                        answer(job, child.posts[-1], change or {})
                raw = json.dumps(payload).encode()
            return status, headers, raw
        gateway.relay = hexed


def submit(batches, workflow, sections, *, sites=(2, 3), **extra):
    raw = hex_file(sorted(sections)) if isinstance(sections, list) else sections
    request = with_start(workflow, [one("z2", *sites)],
                         image_base64=base64.b64encode(raw).decode(),
                         image_filename="app.hex", **extra)
    accepted = batches.start_batch(request)["batch"]
    return batches.status_batch(accepted["batch_id"])["batch"], raw


def receipts(workflow, batch):
    return [workflow._runs[unit["attempts"][-1]["run_id"]].receipt for unit in batch["units"]]


def test_a_file_inside_the_window_passes_and_keeps_two_different_hashes(tmp_path):
    batches, workflow, _ = bench(tmp_path)
    batch, raw = submit(batches, workflow, INSIDE)
    assert batch["outcome"] == "PASS", batch
    assert "truncation" not in batch and "truncation_approval" not in batch
    for receipt in receipts(workflow, batch):
        assert receipt["expected_image_sha256"] == hashlib.sha256(raw).hexdigest()
        assert receipt["readback_sha256"] is None and receipt["bytes_verified"] == 11
        assert receipt["observed_steps"]["verify"]["readback_sha256s"] == [
            hashlib.sha256(data).hexdigest() for _, data in INSIDE]
        assert receipt["truncated"] is False and receipt["image_plan"]["dropped"] == []


@pytest.mark.parametrize("source", ["image", "bundle"])
def test_a_hex_file_reaches_the_ppu_unchanged_and_declared_as_hex(tmp_path, source):
    batches, workflow, gateways = bench(tmp_path)
    raw = hex_file(INSIDE)
    request = with_start(workflow, [one("z2", 2)], image_filename="My App.HEX",
                         image_base64=base64.b64encode(raw).decode())
    if source == "bundle":
        route = bundle_v3.load_route(next(workflow.routes_root.glob("z2-*.json")))
        built = bundle_v3.build_user_image_bundle(route, raw, filename="app.hex")
        del request["image_base64"], request["image_filename"]
        request["bundle_base64"] = base64.b64encode(built.archive).decode()
    batch = batches.start_batch(request)["batch"]
    assert batches.status_batch(batch["batch_id"])["batch"]["outcome"] == "PASS"
    post = gateways["z2"].posts[0]
    assert post["image_asset"]["format"] == "intel_hex"
    assert base64.b64decode(post["asset_base64"]) == raw
    assert post["job_binding"]["range"] == {"address": BASE, "length": SIZE}


def test_dropped_bytes_block_the_batch_until_this_exact_plan_is_accepted(tmp_path):
    batches, workflow, gateways = bench(tmp_path)
    refused, _ = submit(batches, workflow, CROSSING, retry_limit=2)
    assert (refused["outcome"], refused["reason"]) == ("BLOCKED", "TRUNCATION_REQUIRED")
    assert refused["state"] == "finished"  # nobody waits for a useless Continue
    cut = refused["truncation"]
    assert (cut["dropped"], cut["dropped_bytes"], cut["accepted"]) == (DROPPED, 10, False)
    assert len(gateways["z2"].posts) == 2  # one Job per Site, never retried
    assert all(r["safe_off_state"] == "NOT_TOUCHED" for r in receipts(workflow, refused))

    passed, _ = submit(batches, workflow, CROSSING, truncation_approval=cut["plan_sha256"])
    assert passed["outcome"] == "PASS", passed
    assert passed["truncation"] == {**cut, "accepted": True}
    assert passed["truncation_approval"] == cut["plan_sha256"]
    for receipt in receipts(workflow, passed):
        assert receipt["truncated"] is True and receipt["image_plan"]["dropped"] == DROPPED
        assert receipt["truncation_approval"] == receipt["image_plan_sha256"] == cut["plan_sha256"]

    # Another file never runs on the approval of this one.
    changed, _ = submit(batches, workflow, [CROSSING[0], (0x1FFFF800, b"\x5a\xa4")],
                        truncation_approval=cut["plan_sha256"])
    assert changed["reason"] == "TRUNCATION_REQUIRED"
    assert changed["truncation"]["plan_sha256"] != cut["plan_sha256"]


def plan_with(**change):
    raw = hex_file(sorted(CROSSING))
    return bundle_v3.image_plan(
        CROSSING, image_sha256=hashlib.sha256(raw).hexdigest(), icpn="X",
        resource_set_sha256="0" * 64, window=(BASE, SIZE), erase_unit=PAGE)[0] | change


@pytest.mark.parametrize("change,reason", [
    ({"image_plan": None}, "SITE_DENIED_BEFORE_HARDWARE"),
    ({"image_plan": plan_with()}, "SITE_DENIED_BEFORE_HARDWARE"),
    ({"code": "IMAGE_HEX_REFUSED:OVERLAP"}, "IMAGE_HEX_REFUSED"),
    ({"code": "ADMISSION_DENIED"}, "SITE_DENIED_BEFORE_HARDWARE")])
def test_only_a_proven_plan_can_be_offered_for_approval(tmp_path, change, reason):
    # A Site refusal that Continue may solve waits for the operator, as before.
    batches, workflow, _ = bench(tmp_path, change)
    waiting = []

    def sleep(_seconds):
        for batch in batches._batches.values():
            if any(u["cycle"]["state"] == "AWAITING_CONTINUE" for u in batch["units"]):
                waiting.append(batch["batch_id"])
                raise RuntimeError("the Site waits for the operator")
    batches.sleep = sleep
    batch, _ = submit(batches, workflow, CROSSING, sites=(2,))
    assert [(run.outcome, run.reason) for run in workflow._runs.values()] == [("BLOCKED", reason)]
    assert bool(waiting) is (reason == "SITE_DENIED_BEFORE_HARDWARE")
    assert batch["outcome"] != "PASS" and "truncation" not in batch


@pytest.mark.parametrize("change", [
    {"image_plan": None}, {"steps": {}}, {"image_plan": plan_with(dropped=[])}])
def test_a_pass_without_the_plan_of_this_job_is_not_a_pass(tmp_path, change):
    batches, workflow, _ = bench(tmp_path, change)
    batch, _ = submit(batches, workflow, INSIDE, sites=(2,))
    assert batch["outcome"] == "FAIL" and batch["units"][0]["reason"]


@pytest.mark.parametrize("raw", [hex_file(INSIDE), b":" * (SIZE + 1)])
def test_a_mock_ppu_refuses_a_hex_file_as_before(tmp_path, raw):
    batches, workflow, gateways, *_ = customer_bench(tmp_path)
    add(workflow, tmp_path)
    reports(gateways, workflow, OWN)
    status, code, _ = refused(batches, workflow, gateways, icpn=CUSTOMER_IC, route_id=OWN,
                              image_filename="app.hex",
                              image_base64=base64.b64encode(raw).decode())
    assert (status, code) == (422, "image_format_unsupported")


@pytest.mark.parametrize("extra,status", [
    ({"truncation_approval": "x"}, 400), ({"truncation_approval": None}, 400),
    ({"truncation_approval": "a" * 64, "image_filename": "app.bin"}, 422)])
def test_an_unusable_approval_never_starts_a_batch(tmp_path, extra, status):
    batches, workflow, gateways = bench(tmp_path)
    with pytest.raises(ProgrammingError) as caught:
        batches.start_batch(with_start(workflow, [one("z2", 2)], **extra))
    assert caught.value.status == status and gateways["z2"].posts == []


def test_the_cli_shows_the_ranges_and_sends_only_an_explicit_approval(tmp_path):
    source = tmp_path / "app.hex"
    source.write_bytes(hex_file(sorted(CROSSING)))
    common = {"icpn": "X", "operations": ["program"], "image": source,
              "targets": (Target("z2", (2,)),)}
    assert "truncation_approval" not in cli.build_request(**common)[0]
    assert cli.build_request(**common, accept_truncation="a" * 64)[0][
        "truncation_approval"] == "a" * 64
    with pytest.raises(FleetError):
        cli.build_request(**common, accept_truncation="yes")
    cut = {"plan_sha256": "a" * 64, "dropped": DROPPED, "dropped_bytes": 10, "accepted": False}
    shown = cli.summarize_batch({"outcome": "BLOCKED", "units": [], "truncation": cut})["truncation"]
    assert shown["display"] == "TRUNCATION_REQUIRED"
    assert "10 bytes" in shown["message"] and "0x08010000+8" in shown["message"]
    assert "--accept-truncation " + "a" * 64 in shown["message"]
    done = {"outcome": "PASS", "truncation": {**cut, "accepted": True},
            "units": [{"ppu_alias": "z2", "site_id": 2, "outcome": "PASS"}]}
    assert cli.summarize_batch(done)["truncation"]["display"] == "PASS — TRUNCATED"
    assert "z2:2 PASS — TRUNCATED" in cli._progress_line(done)


def test_a_customer_work_order_is_cut_only_with_the_approval_of_each_load(tmp_path):
    """The same flow as an official Route: the Order binds the file, the Batch the cut."""
    batches, workflow, gateways, *_ = customer_bench(tmp_path, PPU_CLASS_PHYSICAL)
    add(workflow, tmp_path, target=REAL_TARGET)
    reports(gateways, workflow, OWN, target=REAL_TARGET)
    answer_as_hex(gateways)
    raw = hex_file(sorted(CROSSING))
    batches.submit_work_order(order(source_sha256=hashlib.sha256(raw).hexdigest()))
    source = {"image_base64": base64.b64encode(raw).decode(), "image_filename": "app.hex"}

    def batch(number, **extra):
        started = batches.start_batch(load(workflow, number, **source, **extra))["batch"]
        return batches.status_batch(started["batch_id"])["batch"]

    refused_ = batch(1)
    assert (refused_["outcome"], refused_["reason"]) == ("BLOCKED", "TRUNCATION_REQUIRED")
    cut = refused_["truncation"]
    assert (cut["dropped"], cut["accepted"]) == (DROPPED, False)
    passed = batch(2, truncation_approval=cut["plan_sha256"])
    assert passed["outcome"] == "PASS" and passed["truncation"]["accepted"] is True
    assert passed["customer_route"]["route_id"] == OWN
    # One approval, one Batch: the next load is asked again.
    assert batch(3)["reason"] == "TRUNCATION_REQUIRED"


def test_the_cut_survives_a_restart_and_the_log_never_says_plain_pass(tmp_path):
    batches, workflow, _ = bench(tmp_path)
    first, _ = submit(batches, workflow, CROSSING, sites=(2,))
    done, _ = submit(batches, workflow, CROSSING, sites=(2,),
                     truncation_approval=first["truncation"]["plan_sha256"])
    lines = [line for path in sorted(tmp_path.rglob("*")) if path.is_file()
             for line in path.read_text(errors="replace").splitlines() if done["batch_id"] in line]
    results = [line for line in lines if "RUN.RESULT" in line or "BATCH.FINISHED" in line]
    assert len(results) >= 2 and all("PASS — TRUNCATED" in line or "PASS \\u2014 TRUNCATED" in line
                                     for line in results), results
    after = restarted(tmp_path).status_batch(done["batch_id"])["batch"]
    assert after["outcome"] == "PASS" and after["truncation"] == done["truncation"]
    assert after["truncation_approval"] == done["truncation_approval"]
