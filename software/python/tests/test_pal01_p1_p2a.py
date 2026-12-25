"""PAL-01 P1 / P2a security regression (Host-only).

P1: a Binding Job's admission fully verifies the Active Set ONCE, and only when
the pinning reader provably is the resolver's own ``read_active``; every
refusal keeps the exact code of the unchanged two-read path.
P2a: only Gateway ``/api/health/ready`` and (MON-01 A3) ``/api/node`` skip the
Resource resolution, and ``/api/node`` then says ``NOT_OBSERVED``; every other
STATUS (default, old frames, ``/api/status``) still verifies fully and reports
exactly as before.
"""
from __future__ import annotations

import asyncio
import json
import os
import stat
from functools import partial
from pathlib import Path

import pytest

from plasma_core.protocol import PROTOCOL_VERSION, Frame
from plasma_opf import bundle_v3

from .test_c3_rest_flash_cycle import run, short_tmp
from .test_ofe1b_resource_reuse_job_image import (
    FW_A, assets, c3_route, job_body, route_stack, submit,
)


def _count_verifications(stack, monkeypatch):
    """Count full verifications in the helper module the Runtime really loaded."""
    helper = stack.manager._active_resource_resolver.func.__globals__
    calls = []
    original = helper["verify_staged"]

    def counted(product_root, sha, *, _proofs=None):
        calls.append(sha)
        return original(product_root, sha, _proofs=_proofs)

    monkeypatch.setitem(helper, "verify_staged", counted)
    return calls


def _count_enqueue(stack, calls):
    seen = []
    original = stack.manager.enqueue

    def enqueue(request, **kw):
        before = len(calls)
        future = original(request, **kw)
        stack.manager.registry.get(request.job_id).admission.add_done_callback(
            lambda _admitted: seen.append(len(calls) - before))
        return future

    stack.manager.enqueue = enqueue
    return seen


def _writable(path: Path) -> Path:
    """The installed fixture is read-only; a fault injection needs a write."""
    for item in (path.parent, path):
        if item.exists():
            os.chmod(item, item.stat().st_mode | stat.S_IWUSR)
    return path


def _code(status, received):
    error = (received.get("admissions") or [received])[0].get("error", received)
    if isinstance(error, dict):
        error = {key: error.get(key) for key in ("error_code", "error_type", "message")}
    return status, error


# ------------------------------------------------------------------------ P1
def test_p1_production_wiring_is_recognized_and_lambda_wiring_is_not():
    async def scenario():
        with short_tmp() as folder:
            stack, _built = route_stack(folder)
            async with stack:
                assert stack.manager._reader_is_resolver_active_set() is True
                stack.manager._active_asset_set_reader = lambda: {"state": "EMPTY"}
                assert stack.manager._reader_is_resolver_active_set() is False
                stack.manager._active_asset_set_reader = partial(
                    assets.read_active, Path("/elsewhere"))
                assert stack.manager._reader_is_resolver_active_set() is False
    run(scenario())


def test_p1_binding_admission_verifies_once_and_pins_the_read_active_record(monkeypatch):
    async def scenario():
        with short_tmp() as folder:
            stack, built = route_stack(folder)
            async with stack:
                calls = _count_verifications(stack, monkeypatch)
                stack.manager._active_resource_resolver()  # warm the Snapshot (miss = 2)
                per_admission = _count_enqueue(stack, calls)
                resource = bundle_v3.resource_set_descriptor(c3_route())
                status, job = await submit(stack, job_body(resource, FW_A))
                assert status == 202 and job["state"] == "success", json.dumps(job)
                assert per_admission == [1]  # was 2: read_active + resolver
                runtime = stack.manager.registry.get(job["job_id"])
                assert runtime.active_asset_set == assets.read_active(stack.opf["product_root"])
                assert runtime.job_binding["asset_set_sha256"] == built.archive_sha256
    run(scenario())


@pytest.mark.parametrize("fault", ["tampered_payload", "active_pointer_removed",
                                   "generation_moved", "quiesced"])
def test_p1_refusals_keep_the_unchanged_code_and_never_execute(fault):
    """Same fault, P1 path vs the forced pre-P1 path: identical refusal."""
    async def one(p1: bool):
        with short_tmp() as folder:
            stack, built = route_stack(folder)
            async with stack:
                if not p1:
                    stack.manager._reader_is_resolver_active_set = lambda: False
                resource = bundle_v3.resource_set_descriptor(c3_route())
                if fault == "quiesced":
                    stack.manager.acquire_asset_set_quiesce()
                body = await stack.reserved(job_body(resource, FW_A), required=False)
                root = stack.opf["product_root"]
                stage = root / "assets/staged" / built.archive_sha256
                if fault == "tampered_payload":
                    victim = next(p for p in sorted(stage.rglob("*"))
                                  if p.is_file() and "payload" in p.parts)
                    data = bytearray(victim.read_bytes())
                    data[0] ^= 0xFF
                    _writable(victim).write_bytes(bytes(data))  # same size
                elif fault == "active_pointer_removed":
                    _writable(root / "assets/active.json").unlink()
                elif fault == "generation_moved":
                    active = json.loads((root / "assets/active.json").read_text())
                    active["generation"] += 1
                    _writable(root / "assets/active.json").write_text(json.dumps(active))
                status, received = await stack.api("POST", "/api/jobs", body)
                if status == 202:
                    # Admitted (pre-existing behaviour for an out-of-band pointer
                    # edit): compare the terminal outcome instead. It must not
                    # program the device.
                    job_id = received["job"]["job_id"]
                    for _ in range(500):
                        code, receipt = await stack.api("GET", f"/api/jobs/{job_id}/receipt")
                        if code == 200:
                            break
                        await asyncio.sleep(0.02)
                    job = receipt["job"]
                    error = (job.get("result") or {}).get("error") or {}
                    return 202, {"state": job["state"], "message": error.get("message"),
                                 "generation": (job.get("job_binding") or {}).get("generation"),
                                 "asset_set_sha256": (job.get("job_binding") or {}).get(
                                     "asset_set_sha256") == built.archive_sha256,
                                 "programmed": bool(stack.sim.argvs)}
                assert stack.sim.argvs == []
                assert '"accepted": true' not in json.dumps(received)
                return _code(status, received)
    p1, before = run(one(True)), run(one(False))
    print("PAL01_REFUSAL", fault, json.dumps(p1))
    assert p1 == before


# ----------------------------------------------------------------------- P2a
def test_p2a_only_readiness_and_node_skip_resolution_and_status_is_unchanged():
    async def scenario():
        with short_tmp() as folder:
            stack, built = route_stack(folder)
            async with stack:
                calls = []
                real = stack.manager._active_resource_resolver
                stack.manager._active_resource_resolver = partial(
                    lambda inner: (calls.append(1), inner())[1], real)
                status, ready = await stack.api("GET", "/api/health/ready")
                assert status == 200 and calls == []
                assert set(ready) == {"ok", "service", "gateway", "execution", "ppu_id",
                                      "operation_state", "revision"}
                assert ready["execution"] == "ready"
                status, node = await stack.api("GET", "/api/node")
                assert status == 200 and calls == []
                assert node["ppu"].pop("active_resources") == {"state": "NOT_OBSERVED"}
                status, body = await stack.api("GET", "/api/status")
                assert status == 200 and len(calls) == 1
                report = body["ppu"].pop("active_resources")
                assert report["state"] == "VERIFIED"
                assert report["asset_set_sha256"] == built.archive_sha256
                assert node["ppu"].keys() == body["ppu"].keys()
                assert node["ppu"]["ppu_id"] == body["ppu"]["ppu_id"]
    run(scenario())


def test_p2a_broken_assets_never_change_readiness_and_status_still_reports_them():
    async def scenario():
        with short_tmp() as folder:
            stack, _built = route_stack(folder)
            async with stack:
                _writable(stack.opf["product_root"] / "assets/active.json").write_text("{")
                status, ready = await stack.api("GET", "/api/health/ready")
                assert status == 200 and ready["execution"] == "ready"  # as before P2a
                _, body = await stack.api("GET", "/api/status")
                assert body["ppu"]["active_resources"]["state"] == "UNAVAILABLE"
    run(scenario())


@pytest.mark.parametrize("value", [None, "false", 0, "", True])
def test_p2a_runtime_skips_only_on_exact_false_and_old_frames_verify(value):
    async def scenario():
        with short_tmp() as folder:
            stack, _built = route_stack(folder)
            async with stack:
                seen = []
                original = stack.manager.status
                stack.manager.status = lambda **kw: (seen.append(kw), original(**kw))[1]
                frame = {"protocol_version": PROTOCOL_VERSION, "message_type": "request",
                         "operation": "status"}
                if value is not None:
                    frame["resolve_resources"] = value
                await stack.server._dispatch(Frame(metadata=frame), None)
                assert seen[-1]["resolve_resources"] is True
                seen.clear()
                frame["resolve_resources"] = False
                await stack.server._dispatch(Frame(metadata=frame), None)
                assert seen[-1]["resolve_resources"] is False
    run(scenario())


def test_p2a_old_runtime_ignoring_the_field_still_verifies():
    """A Runtime that predates P2a never reads the field: full verification."""
    async def scenario():
        with short_tmp() as folder:
            stack, _built = route_stack(folder)
            async with stack:
                calls = []
                real = stack.manager._active_resource_resolver
                stack.manager._active_resource_resolver = partial(
                    lambda inner: (calls.append(1), inner())[1], real)
                original = stack.manager.status
                stack.manager.status = lambda *, resolve_resources=True, **kw: original(**kw)
                status, ready = await stack.api("GET", "/api/health/ready")
                assert status == 200 and ready["execution"] == "ready" and calls == [1]
    run(scenario())
