"""The open UNKNOWN Runs and what their PPU recorded (#1857).

The list asks no PPU. One read fetches one exact Receipt and is a statement for
the operator only: the outcome stays OUTCOME_UNKNOWN, nothing is sent again.
"""
from __future__ import annotations

import copy
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from plasma_manager import asgi, production_log as pl, programming
from plasma_manager.bootstrap_server import BootstrapManagerRequest
from plasma_manager.programming import ProgrammingError, _Run
from plasma_opf import bundle_v3

from . import test_c3_rest_flash_cycle as c3
from .test_acknowledged_unknown_batches import ACK, latched, restarted, unknown

SUCCESS = ("RECORDED", "success", "VERIFIED")


def verdict(record):
    return record["state"], record["job_state"], record["safe_off_state"]


def real_receipt(fail=None):
    """The Receipt a real SiteManager keeps, with simulated OpenOCD."""
    async def go():
        with c3.short_tmp() as directory:
            async with c3.Stack(Path(directory)) as stack:
                stack.sim.fail_at = fail
                job_id, _job = await stack.flash(b"UNKNOWN-FOR-THE-MANAGER")
                return stack.manager.output.terminal_receipt(job_id)
    return c3.run(go())


@pytest.fixture(scope="module")
def receipt():
    return real_receipt()


def held(job):
    """The UNKNOWN Run as a restarted Manager still holds it."""
    binding = job["original_job_binding"]
    return _Run(run_id="a" * 32, alias="z2", site=job["site_id"], outcome="OUTCOME_UNKNOWN",
                job={"job_id": job["job_id"], "state": "submission_intent"},
                plan={"operation": job["operation"], "job_binding": binding,
                      "job_binding_sha256": bundle_v3.sha256_hex(bundle_v3.canonical_json(binding))})


def test_a_real_success_and_a_real_failure_are_recognised(receipt):
    record = programming._judge_unknown_receipt(held(receipt), receipt)
    assert verdict(record) == SUCCESS and record["receipt_sha256"] == pl.record_digest(receipt)
    failed = real_receipt("write")
    record = programming._judge_unknown_receipt(held(failed), failed)
    # The existing judgment also finds the SAFE_OFF proof of a failure.
    assert verdict(record) == ("RECORDED", failed["state"], "VERIFIED") and failed["state"] != "success"


@pytest.mark.parametrize("where,value", [
    ("job_id", "job-20270101-000000-00000000"), ("site_id", 1), ("state", "running"),
    ("state", "failed"), ("operation", "read"), ("job_binding", None),
    ("job_binding.job_binding_sha256", "0" * 64), ("job_binding.ppu_id", "other"),
    # The digest and the original Binding are right, only one echoed field differs (#1857).
    ("job_binding.site_id", 7), ("job_binding.operation", "read"),
    ("job_binding.operations", ["erase"]), ("job_binding.range", {"address": 1, "length": 1}),
    ("job_binding.resource_set_sha256", "0" * 64), ("job_binding.image_asset_sha256", "0" * 64),
    ("original_job_binding", None), ("original_job_binding.site_id", 1), ("result", None),
    ("result.state", "failed"), ("result.attempts", 2), ("result.attempts", True),
    ("result.job_id", "x"), ("result.site_id", 1)])
def test_any_mismatch_proves_nothing(receipt, where, value):
    run, job = held(copy.deepcopy(receipt)), copy.deepcopy(receipt)
    *path, key = where.split(".")
    target = job
    for name in path:
        target = target[name]
    target[key] = value
    assert verdict(programming._judge_unknown_receipt(run, job)) == ("NO_PROOF", None, None)


def test_no_receipt_body_proves_nothing_and_a_success_without_safe_off_says_so(receipt):
    for job in (None, [], "x"):
        assert verdict(programming._judge_unknown_receipt(held(receipt), job)) == ("NO_PROOF", None, None)
    job = copy.deepcopy(receipt)
    job["result"]["details"]["programming"]["safe_off"] = None
    assert verdict(programming._judge_unknown_receipt(held(receipt), job)) == ("RECORDED", "success", "NOT_VERIFIED")


# --------------------------------------------------------------- the Manager

def answering(h, answer):
    """The PPU answers Receipt reads with ``answer(job_id, run)``; every call is kept."""
    gateway, calls = h.gateways["z2"], []
    endpoint = h.workflow.registry.record_by_alias("z2").endpoint

    def relay(method, path, **_kw):
        calls.append((method, path))
        return answer(path.split("/")[3])
    gateway.relay = relay
    h.workflow.gateway_client_factory = lambda wanted, _timeout: (
        gateway if wanted == endpoint else pytest.fail("another PPU was asked"))
    return calls


def proven(h):
    """The Receipt the PPU would keep for each Run of this Batch."""
    runs = {run.job["job_id"]: run for run in h.workflow._runs.values()}

    def answer(job_id):
        run = runs[job_id]
        binding, sha = run.plan["job_binding"], run.plan["job_binding_sha256"]
        operation = run.plan["operation"]
        return h.gateways["z2"]._resp(200, {"job": {
            "job_id": job_id, "state": "success", "site_id": run.site, "operation": operation,
            "job_binding": {**binding, "job_binding_sha256": sha}, "original_job_binding": binding,
            "result": {"job_id": job_id, "site_id": run.site, "state": "success", "attempts": 1,
                       "details": {operation: {"safe_off": True}}}}})
    return answer


def blocked(h, site):
    """Whether this UNKNOWN still blocks the Site for a new Batch."""
    return h.workflow._unknown_latched("z2", site, "another-batch") is not None


def rows(workflow):
    return workflow.unknown_runs()["unknown_runs"]


def acknowledgements(h):
    h.workflow.flush_log()
    directory = h.workflow.production_log.directory
    return [record["data"] for path in pl.history_paths(directory, full=True).values()
            for _o, _n, record in pl.iter_lines(path) if record["event"] == "RUN.UNKNOWN_ACKNOWLEDGED"]


def test_the_list_names_every_blocked_site_and_asks_no_ppu(tmp_path):
    h, batch, runs = unknown(tmp_path, sites=(1, 2))
    calls = answering(h, proven(h))
    listed = rows(h.workflow)
    assert {(r["ppu_alias"], r["site_id"], r["run_id"]) for r in listed} == {
        ("z2", site, runs["z2", site]) for site in (1, 2)}
    assert all(r["batch_id"] == batch["batch_id"] and r["job_id"] and r["reason"]
               and r["created_at"] and r["ppu_record"] is None for r in listed)
    assert calls == []


def test_one_read_then_one_acknowledgement_releases_one_site(tmp_path):
    h, batch, runs = unknown(tmp_path, sites=(1, 2))
    calls, posts, run_id = answering(h, proven(h)), len(h.gateways["z2"].posts), runs["z2", 1]
    for _ in range(2):  # a proven Receipt is read once
        assert verdict(h.workflow.unknown_run(run_id)["unknown_run"]["ppu_record"]) == SUCCESS
    job_id = h.workflow._runs[run_id].job["job_id"]
    assert calls == [("GET", f"/api/jobs/{job_id}/receipt")]
    # It is a statement, not a result, and releases nothing.
    assert h.workflow._runs[run_id].outcome == "OUTCOME_UNKNOWN"
    assert blocked(h, 1) and blocked(h, 2)
    h.batches.acknowledge("z2", run_id, ACK)
    assert not blocked(h, 1) and blocked(h, 2)
    assert [r["site_id"] for r in rows(h.workflow)] == [2]
    assert len(calls) == 1 and len(h.gateways["z2"].posts) == posts
    with pytest.raises(ProgrammingError):
        h.workflow.unknown_run(run_id)
    [kept] = acknowledgements(h)
    assert verdict(kept["ppu_record"]) == SUCCESS and len(kept["ppu_record"]["receipt_sha256"]) == 64
    after = h.batches.status_batch(batch["batch_id"])["batch"]
    assert (after["outcome"], after["counts"]["pass"]) == ("OUTCOME_UNKNOWN", 0)


def test_after_a_restart_the_run_is_listed_and_read_again(tmp_path):
    h, _batch, runs = unknown(tmp_path)
    answer = proven(h)
    again = restarted(tmp_path)
    assert [r["run_id"] for r in rows(again.workflow)] == [runs["z2", 1]]
    gateway = SimpleNamespace(relay=lambda _m, path, **_k: answer(path.split("/")[3]))
    again.workflow.gateway_client_factory = lambda _e, _t: gateway
    record = again.workflow.unknown_run(runs["z2", 1])["unknown_run"]["ppu_record"]
    assert verdict(record) == SUCCESS


@pytest.mark.parametrize("failure,state,reason", [
    (404, "NO_PROOF", "RECEIPT_MISSING"), (500, "NOT_READ", "PPU_NOT_READ"),
    (TimeoutError("lost"), "NOT_READ", "PPU_NOT_READ")])
def test_without_a_receipt_the_operator_can_still_acknowledge(tmp_path, failure, state, reason):
    h, _batch, runs = unknown(tmp_path)
    run_id = runs["z2", 1]

    def answer(_job_id):
        if isinstance(failure, Exception):
            raise failure
        return h.gateways["z2"]._resp(failure, {"ok": False})
    calls = answering(h, answer)
    for count in (1, 2):  # no proof yet: asked again when the operator looks again
        record = h.workflow.unknown_run(run_id)["unknown_run"]["ppu_record"]
        assert (record["state"], record["reason"], len(calls)) == (state, reason, count)
    h.batches.acknowledge("z2", run_id, ACK)
    assert not latched(h.batches) and rows(h.workflow) == []
    assert acknowledgements(h)[0]["ppu_record"]["state"] == state


def test_an_acknowledgement_without_a_look_says_not_read_and_asks_no_ppu(tmp_path):
    h, _batch, runs = unknown(tmp_path)
    calls = answering(h, proven(h))
    h.batches.acknowledge("z2", runs["z2", 1], ACK)
    assert calls == [] and acknowledgements(h)[0]["ppu_record"]["state"] == "NOT_READ"


def test_the_routes_are_read_only_and_a_settled_run_is_not_found(tmp_path):
    h, _batch, runs = unknown(tmp_path)
    answering(h, proven(h))

    class RequestType(BootstrapManagerRequest):
        def _batches(self):
            return h.batches
    client = TestClient(asgi.create_app(RequestType), client=("127.0.0.1", 1))
    path = "/api/programming/unknown-runs"
    assert [r["run_id"] for r in client.get(path).json()["unknown_runs"]] == [runs["z2", 1]]
    one = client.get(f"{path}/{runs['z2', 1]}").json()["unknown_run"]
    assert verdict(one["ppu_record"]) == SUCCESS
    assert client.get(f"{path}/{'0' * 32}").status_code == 404
    assert client.post(path, json={}).status_code == 405
    h.batches.acknowledge("z2", runs["z2", 1], ACK)
    assert client.get(path).json()["unknown_runs"] == []
