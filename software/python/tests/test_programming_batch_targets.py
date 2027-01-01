"""Host-only: the Manager Batch over a Target Set.

Real ``BundleProgrammingWorkflow`` + ``ProgrammingBatchCoordinator``; fake
Bootstrap coordinators and fake PPU Gateways, one per PPU. No PPU, FPGA or
DUT. A PASS here proves the admission, isolation, aggregation and recovery
contract only. Event-controlled lane overlap is tested separately in
``test_programming_batch_lanes.py``; neither is physical HIL.

The Programming Routes shipped in ``data/opf`` declare Site 2 only, so the
multi-Site cases build a Route fixture under ``tmp_path``. Production route
data is never modified.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from types import SimpleNamespace

import pytest

from plasma_manager.bootstrap import BootstrapRequestRefused
from plasma_manager.programming import BundleProgrammingWorkflow, ProgrammingError, _StepFailure
from plasma_manager.client import PPUTransportError
from plasma_manager.programming_batch import (
    ProgrammingBatchCoordinator, aggregate_outcome,
    parse_policy, parse_targets,
)
from plasma_manager.server import PPUOperationGate
from plasma_opf import bundle_v3

from .test_bundle_programming_workflow import (
    CLOCK,
    ICPN, ROUTES, FakeCoordinator, FakeGateway, image,
)
from .event_log_fixture import log_snapshot, stored_journal

FULL = ["erase", "program", "verify"]
ACTIVE_SHA = "e" * 64


def route_fixture(tmp_path, sites=(2, 3)):
    """The shipped IC Profiles stay identical across any observed Sites.

    The Site set belongs to PPU topology, not a Profile or its Resource Set.
    """
    root = tmp_path / "routes"
    root.mkdir(parents=True, exist_ok=True)
    for name in ("z2-site2-stm32f103c8t6-operations.json", "z2-site2-stm32f103c8t6-operations.json"):
        data = json.loads((ROUTES / name).read_text(encoding="utf-8"))
        (root / name).write_text(json.dumps(data), encoding="utf-8")
    operations = bundle_v3.load_route(root / "z2-site2-stm32f103c8t6-operations.json")
    return root, bundle_v3.resource_set_sha256(bundle_v3.resource_set_descriptor(operations))


class Registry:
    def __init__(self, aliases, lifecycle="commissioned"):
        self.aliases = dict(aliases)
        self.lifecycle = lifecycle

    def record_by_alias(self, alias):
        endpoint = self.aliases.get(alias)
        if endpoint is None:
            return None
        return SimpleNamespace(alias=alias, endpoint=endpoint, lifecycle=self.lifecycle)


class Coordinators:
    """One Bootstrap view per PPU, so one PPU's state cannot speak for another."""

    def __init__(self, per_alias):
        self.per_alias = per_alias

    def status(self, alias):
        return self.per_alias[alias].status(alias)

    def deployment_record(self, alias):
        return self.per_alias[alias].deployment_record(alias)

    def assets(self, alias):
        return self.per_alias[alias].assets(alias)

    def start_deployment(self, alias, body):
        return self.per_alias[alias].start_deployment(alias, body)

    def __getattr__(self, name):
        return getattr(next(iter(self.per_alias.values())), name)


class MultiplexGateway(FakeGateway):
    """Legacy immediate-terminal fake, with independent per-Job receipts."""
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        import threading
        self.job_lock = threading.RLock()
        self.job_kwargs = kwargs
        self.jobs = {}
        self.reject_sites = set()
        self.reject_error = {'error_code': 'E4002', 'error_type': 'SITE_DISABLED',
                             'message': 'Site is disabled', 'recoverable': False}
        self.resource_reservation = None
        self.reservation_calls = []
        self.time_sync_calls, self.clock_offset_ms = [], 0

    def relay(self, method, path, **kwargs):
        if method == "GET" and path.endswith("/receipt"):
            child = self.jobs.get(path.split("/")[3])
            if child is None:
                CLOCK.expire()
                return self._resp(404, {"ok": False})
            return child.relay(method, path, **kwargs)
        with self.job_lock:
            if method == 'POST' and path == '/api/pre-start-time-sync':
                request = json.loads(kwargs['body'])
                self.time_sync_calls.append(request)
                moved = request['adjust_ms']
                self.clock_offset_ms += moved
                return self._resp(200, {'time_sync': {
                    'ppu_id': self.ppu_id, 'status': 'ADJUSTED' if moved else 'OBSERVED',
                    'adjustment_performed': bool(moved), 'warning_code': None,
                    'ppu_utc_ms': int(time.time() * 1000 + self.clock_offset_ms)}})
            if method == 'POST' and path == '/api/resource-reservations':
                request = json.loads(kwargs['body'])
                self.reservation_calls.append(request['action'])
                if request['action'] == 'acquire':
                    if self.resource_reservation is not None:
                        return self._resp(409, {'ok': False})
                    self.resource_reservation = {'state': 'ACTIVE', **request['expected'],
                                                 'owner_id': request['owner_id'],
                                                 'token': secrets.token_hex(16), 'epoch': 'test-epoch'}
                elif (self.resource_reservation is None or
                      request['owner_id'] != self.resource_reservation['owner_id'] or
                      request.get('token') != self.resource_reservation['token']):
                    return self._resp(409, {'ok': False})
                if request['action'] == 'release':
                    self.resource_reservation = None
                    return self._resp(200, {'reservation': {'state': 'RELEASED'}})
                return self._resp(200, {'reservation': dict(self.resource_reservation)})
            if method == 'GET' and path == '/api/status':
                status, headers, raw = super().relay(method, path, **kwargs)
                payload = json.loads(raw)
                if status == 200 and self.resource_reservation is not None:
                    payload['ppu']['resource_reservation'] = {
                        key: value for key, value in self.resource_reservation.items()
                        if key != 'token'}
                if not getattr(self, '_status_jobs_managed', False):
                    for job_id, child in list(self.jobs.items())[-32:]:
                        if child.never_found:
                            continue
                        _, _, job_raw = child.relay('GET', '/api/status?job=' + job_id, **kwargs)
                        job = json.loads(job_raw)['job']
                        if job['state'] in ('queued', 'running'):
                            next(row for row in payload['sites'] if row['site_id'] == job['site_id'])['latest_job'] = job
                        else:
                            payload['terminal_evidence'].append(job)
                return self._resp(status, payload)
            if method == 'POST' and path == '/api/jobs':
                command = json.loads(kwargs['body'])
                admissions = []
                for job in command['jobs']:
                    if job['site_id'] in self.reject_sites:
                        admissions.append({'site_id': job['site_id'], 'job_id': job['job_id'],
                                           'accepted': False, 'not_enqueued': True,
                                           'error': {**self.reject_error,
                                                     'site_id': job['site_id'],
                                                     'job_id': job['job_id']}})
                        continue
                    options = self._job_options(job)
                    if isinstance(self.job_final, list):
                        options['job_final'] = self.job_final[min(len(self.posts), len(self.job_final) - 1)]
                    child = FakeGateway(**options)
                    job_id = job['job_id']
                    child._job_id = lambda job_id=job_id: job_id
                    # Keep possibly-sent posts even when the answer is lost.
                    self.posts.append({**job,
                                       **{key: command[key] for key in ('image_asset', 'asset_base64')
                                          if key in command}})
                    self.jobs[job_id] = child
                    single = {**command, 'jobs': [job]}
                    status, headers, raw = child.relay(
                        method, path, **{**kwargs, 'body': json.dumps(single).encode()})
                    if status != 202:
                        return status, headers, raw
                    admissions.extend(json.loads(raw)['admissions'])
                return self._resp(202, {'ok': True, 'admissions': admissions})
            if method == 'GET' and path.startswith('/api/status?job='):
                child = self.jobs[path.split('=', 1)[1]]
                result = child.relay(method, path, **kwargs)
                self.polls += 1
                return result
            return super().relay(method, path, **kwargs)

    def _job_options(self, job):
        return dict(self.job_kwargs)


def rig(tmp_path, *, aliases=("z2",), sites=(2, 3), spawn_batch=None, per_alias=None,
        platform_gate=None, platform_gate_evidence=None, shared_control_gate=None, **gateway_kw):
    root, resource_sha = route_fixture(tmp_path, sites)
    coordinators, gateways, endpoints = {}, {}, {}
    for alias in aliases:
        coordinator = FakeCoordinator(active_sha=ACTIVE_SHA)
        kw = {**gateway_kw, **(per_alias or {}).get(alias, {})}
        gateway = MultiplexGateway(image=image(), coordinator=coordinator,
                              resource_for=lambda _a, sha=resource_sha: sha, **kw)
        endpoint = f"http://192.0.2.{10 + len(endpoints)}:18080"
        coordinators[alias], gateways[alias], endpoints[alias] = coordinator, gateway, endpoint
    by_endpoint = {endpoints[alias]: gateways[alias] for alias in aliases}
    workflow = BundleProgrammingWorkflow(
        coordinator=Coordinators(coordinators), registry=Registry(endpoints),
        gateway_client_factory=lambda endpoint, timeout: by_endpoint[endpoint],
        gate=PPUOperationGate(), request_timeout_s=5.0, routes_root=root,
        journal_path=tmp_path / "runs.json",
        sleep=lambda _s: None, spawn=lambda target: target(), poll_interval_s=0.0,
        monotonic=CLOCK)
    batches = ProgrammingBatchCoordinator(
        workflow, journal_path=tmp_path / "batches.json", platform_gate=platform_gate,
        platform_gate_evidence=platform_gate_evidence,
        shared_control_gate=shared_control_gate,
        sleep=lambda _s: None,
        spawn=spawn_batch or (lambda target: target()), poll_interval_s=0.0)
    return batches, workflow, gateways, coordinators


def body(targets, **extra):
    return {"icpn": ICPN, "targets": targets, "operations": FULL,
            "image_base64": base64.b64encode(image()).decode(),
            "image_filename": "app.bin", **extra}


def with_start(workflow, targets, **extra):
    """A canonical Batch body carrying the Manager-issued start it must have.

    The start is issued under no PPU at all (PR-C, ADR 5.8): the Batch is
    Manager-owned, and the token is an idempotency guard rather than an
    authority, so no Target Set ordering can make a legal start illegal.
    """
    if "start_id" not in extra:
        extra["start_id"] = workflow.issue_batch_start({"kind": "batch"})["start"]["start_id"]
    return body(targets, **extra)


def one(alias, *sites):
    return {"ppu_alias": alias, "site_ids": list(sites)}


def units_of(batch):
    return [(u["ppu_alias"], u["site_id"], u["outcome"], u["status"]) for u in batch["units"]]


def defer_admission(batches, workflow, predicate, event):
    original = batches._site_block
    def admission(alias, site, **kw):
        if predicate(alias, site):
            assert event.wait(10)
        return original(alias, site)
    batches._site_block = admission


# ---------------------------------------------------------------- Target Set

@pytest.mark.parametrize("targets, code", [
    ([], "invalid_request"),
    ("z2", "invalid_request"),
    ([{"ppu_alias": "z2"}], "invalid_request"),
    ([{"ppu_alias": "z2", "site_ids": []}], "invalid_request"),
    ([{"ppu_alias": "", "site_ids": [2]}], "invalid_request"),
    ([{"ppu_alias": "z2", "site_ids": [2, 2]}], "invalid_request"),
    ([{"ppu_alias": "z2", "site_ids": [0]}], "invalid_request"),
    ([{"ppu_alias": "z2", "site_ids": [True]}], "invalid_request"),
    ([one("z2", 2), one("z2", 3)], "invalid_request"),
])
def test_an_invalid_target_set_refuses_the_whole_batch(tmp_path, targets, code):
    batches, workflow, gateways, _c = rig(tmp_path)
    # Carry a real start so the refusal is about the Target Set, nothing else.
    start_id = workflow.issue_batch_start({"kind": "batch"})["start"]["start_id"]
    with pytest.raises(ProgrammingError) as caught:
        batches.start_batch(with_start(workflow, targets, start_id=start_id))
    assert caught.value.code == code
    assert batches._batches == {} and gateways["z2"].posts == []


def test_a_target_set_is_ordered_and_one_entry_per_ppu():
    parsed = parse_targets({"targets": [one("b", 3, 2), one("a", 2)]})
    assert parsed == ({"ppu_alias": "b", "site_ids": [3, 2]},
                      {"ppu_alias": "a", "site_ids": [2]})


# ------------------------------------------------------------------- policy

def test_the_stop_threshold_is_bounded_by_the_batch_site_count():
    for sites in (1, 2, 5):
        for threshold in range(1, sites + 1):
            policy = parse_policy({"stop_policy": {"kind": "failed_sites",
                                                   "threshold": threshold}}, sites)
            assert policy["stop_policy"]["threshold"] == threshold
        with pytest.raises(ProgrammingError):
            parse_policy({"stop_policy": {"kind": "failed_sites",
                                          "threshold": sites + 1}}, sites)


def test_a_threshold_a_batch_could_never_reach_is_refused(tmp_path):
    batches, workflow, _g, _c = rig(tmp_path, aliases=("z2",))
    with pytest.raises(ProgrammingError) as caught:
        batches.start_batch(with_start(workflow, [one("z2", 2)],
                                 stop_policy={"kind": "failed_sites", "threshold": 2}))
    assert caught.value.code == "invalid_request" and batches._batches == {}


# --------------------------------------------------------------- aggregation

@pytest.mark.parametrize("outcomes, expected", [
    (["PASS"], "PASS"),
    (["PASS", "PASS"], "PASS"),
    (["PASS", "FAIL"], "FAIL"),
    (["FAIL", "OUTCOME_UNKNOWN"], "OUTCOME_UNKNOWN"),
    (["PASS", "PASS", "OUTCOME_UNKNOWN"], "OUTCOME_UNKNOWN"),
    (["PASS", "BLOCKED"], "PARTIAL"),
    (["PASS", None], "PARTIAL"),
    (["BLOCKED"], "BLOCKED"),
    (["BLOCKED", None], "BLOCKED"),
    ([None], "BLOCKED"),
])
def test_the_outcome_is_derived_by_priority(outcomes, expected):
    assert aggregate_outcome([{"outcome": o} for o in outcomes]) == expected


def test_no_number_of_passes_dilutes_one_unknown():
    units = [{"outcome": "PASS"} for _ in range(20)] + [{"outcome": "OUTCOME_UNKNOWN"}]
    assert aggregate_outcome(units) == "OUTCOME_UNKNOWN"


# ------------------------------------------------------------- multi-PPU runs

def test_two_ppus_each_run_their_own_sites(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2", "z2b"))
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3), one("z2b", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "PASS" and batch["execution_status"] == "COMPLETED", batch
    assert units_of(batch) == [("z2", 2, "PASS", "FINISHED"), ("z2", 3, "PASS", "FINISHED"),
                               ("z2b", 2, "PASS", "FINISHED")]
    assert batch["counts"]["pass"] == 3 and batch["counts"]["sites"] == 3
    # Each Site is its own Job on its own PPU; nothing is shared but the Image.
    assert len(gateways["z2"].posts) == 2 and len(gateways["z2b"].posts) == 1
    assert {alias: len(gateway.time_sync_calls) for alias, gateway in gateways.items()} == {
        "z2": 1, "z2b": 1}
    assert set(batch["time_sync"]) == {"z2", "z2b"}
    keys = [a["job_key"] for u in batch["units"] for a in u["attempts"]]
    assert keys == [{"batch_id": batch["batch_id"], "ppu_alias": "z2", "site_id": 2, "cycle": 1,
                     "attempt": 1},
                    {"batch_id": batch["batch_id"], "ppu_alias": "z2", "site_id": 3, "cycle": 1,
                     "attempt": 1},
                    {"batch_id": batch["batch_id"], "ppu_alias": "z2b", "site_id": 2, "cycle": 1,
                     "attempt": 1}]


def test_shared_command_rejects_one_site_before_worker_queue(tmp_path):
    batches, workflow, gateways, _ = rig(tmp_path)
    gateway = gateways["z2"]
    gateway.reject_sites.add(3)
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert units_of(batch) == [("z2", 2, "PASS", "FINISHED"),
                               ("z2", 3, "FAIL", "FINISHED")]
    assert len(gateway.jobs) == len(gateway.posts) == 1
    assert list(gateway.jobs.values())[0].posts[0]["site_id"] == 2
    assert batch["units"][1]["attempts"][0]["reason"] == "JOB_SUBMISSION_REJECTED_BY_PPU"


def test_job_id_admission_window_rejection_is_blocked_not_resent(tmp_path):
    batches, workflow, gateways, _ = rig(tmp_path)
    gateway = gateways["z2"]
    gateway.reject_sites.add(3)
    gateway.reject_error = {"error_code": "E1001", "error_type": "INVALID_ARGUMENT",
                            "message": "job_id is outside the PPU admission window: FUTURE",
                            "recoverable": True, "context": {"job_id_admission": "FUTURE"}}
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert units_of(batch)[1][2] == "BLOCKED"
    assert batch["units"][1]["attempts"][0]["reason"] == "PPU_JOB_ID_ADMISSION_WINDOW"
    assert len(gateway.posts) == 1  # one submission, never resent


@pytest.mark.parametrize("context, reason", [
    ({"receipt_storage_timeout": True}, "PPU_STORAGE_NOT_ANSWERING"),
    ({"operation_state": "DEPLOYMENT"}, "PPU_BUSY_NOT_STARTED"),
    (None, "PPU_BUSY_NOT_STARTED"),
])
@pytest.mark.parametrize("not_enqueued", [True, False])
def test_a_job_that_a_busy_ppu_did_not_start_is_no_fail(tmp_path, context, reason, not_enqueued):
    """#1918: FAIL would count an IC that nobody touched as a bad one."""
    batches, workflow, gateways, _ = rig(tmp_path)
    gateway = gateways["z2"]
    gateway.reject_sites.add(3)
    gateway.reject_error = {"error_code": "E4010", "error_type": "PPU_BUSY", "message": "busy",
                            "recoverable": True, "context": context}
    relay = gateway.relay

    def answer(method, path, **kwargs):
        status, headers, raw = relay(method, path, **kwargs)
        if method == "POST" and path == "/api/jobs" and not not_enqueued:
            body = json.loads(raw)
            for row in body["admissions"]:
                if not row["accepted"]:
                    row["not_enqueued"] = False
            raw = json.dumps(body).encode()
        return status, headers, raw

    gateway.relay = answer
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3)], retry_limit=2))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    peer, refused = batch["units"]
    assert peer["outcome"] == "PASS" and batch["counts"]["fail"] == 0
    assert (refused["outcome"], refused["attempts"][0]["reason"]) == (
        ("BLOCKED", reason) if not_enqueued
        else ("OUTCOME_UNKNOWN", "JOB_REJECTION_UNTRUSTED_DO_NOT_RESUBMIT"))
    assert len(refused["attempts"]) == len(gateway.posts) == 1  # not sent again


def test_contradictory_admission_is_unknown_without_harming_peer(tmp_path):
    batches, workflow, gateways, _ = rig(tmp_path)
    gateway = gateways["z2"]
    relay = gateway.relay
    commands = []

    def reject_one(method, path, **kwargs):
        status, headers, raw = relay(method, path, **kwargs)
        if method == "POST" and path == "/api/jobs":
            command = json.loads(kwargs["body"])
            commands.append(command)
            response = json.loads(raw)
            for admission in response["admissions"]:
                if admission["site_id"] == 3:
                    admission.update(accepted=False, job=None)
            return status, headers, json.dumps(response).encode()
        return status, headers, raw

    gateway.relay = reject_one
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert len(commands) == 1 and len(commands[0]["jobs"]) == 2
    assert units_of(batch) == [("z2", 2, "PASS", "FINISHED"),
                               ("z2", 3, "OUTCOME_UNKNOWN", "FINISHED")]
    assert len(gateway.jobs) == 2


@pytest.mark.parametrize("fault", [
    "wrong_site", "boolean_site", "wrong_job", "duplicate", "extra",
    "missing", "invalid_accepted", "invalid_state", "contradictory_rejection",
    "invalid_schema", "missing_ok", "ok_false", "non_dict_envelope",
])
def test_untrusted_admission_keeps_job_unknown_and_never_resubmits(tmp_path, fault):
    batches, workflow, gateways, _ = rig(tmp_path, sites=(2,))
    gateway = gateways["z2"]
    relay = gateway.relay

    def tamper(method, path, **kwargs):
        status, headers, raw = relay(method, path, **kwargs)
        if method != "POST" or path != "/api/jobs":
            return status, headers, raw
        response = json.loads(raw)
        rows = response["admissions"]
        if fault == "wrong_site":
            rows[0]["site_id"] = 99
        elif fault == "boolean_site":
            rows[0]["site_id"] = True
        elif fault == "wrong_job":
            rows[0]["job_id"] = "alien-job"
        elif fault == "duplicate":
            rows.append(dict(rows[0]))
        elif fault == "extra":
            rows.append({"site_id": 99, "job_id": "alien-job", "accepted": False})
        elif fault == "missing":
            rows.clear()
        elif fault == "invalid_accepted":
            rows[0]["accepted"] = "true"
        elif fault == "invalid_state":
            rows[0]["job"]["state"] = "untrusted"
        elif fault == "contradictory_rejection":
            rows[0]["accepted"] = False
        elif fault == "missing_ok":
            response.pop("ok", None)
        elif fault == "ok_false":
            response["ok"] = False
        elif fault == "non_dict_envelope":
            return status, headers, json.dumps([response]).encode()
        else:
            response["admissions"] = {"site_id": 2}
        return status, headers, json.dumps(response).encode()

    gateway.relay = tamper
    started = batches.start_batch(with_start(workflow, [one("z2", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "OUTCOME_UNKNOWN"
    assert len(gateway.jobs) == len(gateway.posts) == 1
    again = batches.start_batch(with_start(workflow, [one("z2", 2)]))["batch"]
    assert again["outcome"] == "BLOCKED" and len(gateway.posts) == 1


@pytest.mark.parametrize("fault, partial", [
    ("http_400", True), ("http_500", True), ("http_500", False), ("response_loss", True),
    ("response_loss", False), ("timeout", False)])
def test_post_admission_response_fault_never_resends_a_possible_job(tmp_path, fault, partial):
    """An unusable answer leaves every Job UNKNOWN. With no answer at all
    (#1918) the Jobs the PPU holds are found; one it does not show stays UNKNOWN."""
    found = fault in ("response_loss", "timeout") and not partial
    batches, workflow, gateways, _ = rig(tmp_path)
    gateway = gateways["z2"]
    if partial:
        gateway.reject_sites.add(3)
    relay = gateway.relay

    def fail_after_admission(method, path, **kwargs):
        result = relay(method, path, **kwargs)
        if method == "POST" and path == "/api/jobs":
            if fault == "timeout":
                raise TimeoutError("response timed out after admission")
            if fault == "response_loss":
                raise ConnectionError("response lost after admission")
            return int(fault[-3:]), result[1], json.dumps({"ok": False,
                "error": {"message": "after partial admission"}}).encode()
        return result

    gateway.relay = fail_after_admission
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == ("PASS" if found else "OUTCOME_UNKNOWN")
    assert len(gateway.jobs) == len(gateway.posts) == (1 if partial else 2)
    if found:
        return
    sent = len(gateway.posts)
    gateway.relay = relay
    # A Site whose own result is unknown waits for the operator.
    again = batches.start_batch(with_start(workflow, [one("z2", 3)]))["batch"]
    assert again["outcome"] == "BLOCKED" and len(gateway.posts) == sent
    # #1956 D2: Site 2 waits too, unless its own Job was found (only 3 is unknown).
    again = batches.start_batch(with_start(workflow, [one("z2", 2)]))["batch"]
    known = fault == "response_loss"
    assert again["outcome"] == ("PASS" if known else "BLOCKED")
    assert len(gateway.posts) == sent + known


@pytest.mark.parametrize("fail_persist", [False, True])
def test_grouped_intents_persist_once_before_any_network_send(tmp_path, fail_persist):
    batches, workflow, gateways, _ = rig(tmp_path)
    gateway = gateways["z2"]
    dispatch = workflow._dispatch_job_command
    log = workflow.production_log
    persist = log.append
    relay = gateway.relay
    state = {"inside": False, "writes": 0, "before_send": None, "old_bytes": None}

    def tracked_dispatch(entries):
        state["inside"] = True
        try:
            return dispatch(entries)
        finally:
            state["inside"] = False

    def tracked_persist(events, **kwargs):
        if state["inside"] and kwargs.get("barrier"):
            # The grouped RUN.INTENT lines: the one durable write (B1).
            state["intents"] = {item["event"] for item in events}
            state["writes"] += 1
            if fail_persist and state["writes"] == 1:
                state["old_bytes"] = log_snapshot(tmp_path)
                raise OSError("fault before the durable intent append")
        return persist(events, **kwargs)

    def tracked_relay(method, path, **kwargs):
        if method == "POST" and path == "/api/jobs":
            state["before_send"] = state["writes"]
            journal = stored_journal((tmp_path / "runs.json"))
            ids = {job["job_id"] for job in json.loads(kwargs["body"])["jobs"]}
            assert ids <= {run["job"]["job_id"] for run in journal["runs"]
                           if run["job_submission_count"] == 1}
        return relay(method, path, **kwargs)

    workflow._dispatch_job_command = tracked_dispatch
    log.append = tracked_persist
    gateway.relay = tracked_relay
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    if fail_persist:
        assert not gateway.posts and state["before_send"] is None
        # The refused write appended nothing: the durable working set is intact.
        assert state["old_bytes"] == log_snapshot(tmp_path) or all(
            b" RUN.INTENT " not in data for data in log_snapshot(tmp_path).values())
        assert workflow._journal_failure == "RUN_JOURNAL_OSError"
        assert batch["outcome"] != "PASS"
    else:
        assert state["before_send"] == 1
        assert state["writes"] == 1  # one durable intent group; RUN.SUBMITTED follows unsynced
        assert state["intents"] == {"RUN.INTENT"}
        assert batch["outcome"] == "PASS"


def test_repeat_100_keeps_one_pre_start_sync(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, sites=(2,))
    started = batches.start_batch(with_start(
        workflow, [one("z2", 2)], repeat=100, replace_ic_before_next_cycle=False))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "PASS"
    assert batch["cycles"]["settled"] == 100
    assert len(gateways["z2"].posts) == 100
    assert len(gateways["z2"].time_sync_calls) == 1
    assert batch["time_sync"]["z2"]["status"] == "SYNCED"


def test_retry_keeps_one_pre_start_sync(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, sites=(2,),
                                          job_final=["failed", "success"])
    started = batches.start_batch(with_start(
        workflow, [one("z2", 2)], retry_limit=1))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "PASS"
    assert len(gateways["z2"].posts) == 2
    assert len(gateways["z2"].time_sync_calls) == 1


def test_pre_start_sync_warning_does_not_change_programming_outcome(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, sites=(2,))
    def unavailable(alias, owner_id, ppu_id):
        return {"ppu_id": ppu_id, "status": "UNAVAILABLE", "warning_code": "NO_SERVICE",
                "adjustment_performed": False, "elapsed_ms": 1.0}
    workflow.pre_start_time_sync = unavailable
    started = batches.start_batch(with_start(workflow, [one("z2", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "PASS"
    assert batch["time_sync"]["z2"]["status"] == "UNAVAILABLE"
    assert len(gateways["z2"].posts) == 1


def test_time_sync_transport_timeout_is_warning_and_job_still_runs(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, sites=(2,))
    gateway = gateways["z2"]
    original = gateway.relay
    def relay(method, path, **kwargs):
        if path == "/api/pre-start-time-sync":
            raise PPUTransportError("timed out") from TimeoutError("timed out")
        return original(method, path, **kwargs)
    gateway.relay = relay
    started = batches.start_batch(with_start(workflow, [one("z2", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["time_sync"]["z2"]["status"] == "TIMEOUT"
    assert batch["outcome"] == "PASS"
    assert len(gateway.posts) == 1


def test_a_failing_ppu_does_not_stop_an_unrelated_one(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2", "z2b"),
                                    per_alias={"z2": {"job_final": "failed"}})
    started = batches.start_batch(with_start(workflow, [one("z2", 2), one("z2b", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "FAIL"
    assert units_of(batch) == [("z2", 2, "FAIL", "FINISHED"), ("z2b", 2, "PASS", "FINISHED")]
    assert len(gateways["z2b"].posts) == 1  # the unrelated PPU still ran


def test_an_unknown_outcome_latches_its_own_ppu_only(tmp_path):
    batches, workflow, gateways, _c = rig(
        tmp_path, aliases=("z2", "z2b"), per_alias={"z2": {"post_raises": True}})
    import threading
    unknown = threading.Event()
    original_start = workflow.start
    def start(alias, body, **kwargs):
        result = original_start(alias, body, **kwargs)
        if alias == 'z2':
            unknown.set()
        return result
    workflow.start = start
    defer_admission(batches, workflow, lambda a, site: a == 'z2' and site == 3, unknown)
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3), one("z2b", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    # Safety outranks the PASS next to it.
    assert batch["outcome"] == "OUTCOME_UNKNOWN"
    assert units_of(batch) == [
        ("z2", 2, "OUTCOME_UNKNOWN", "FINISHED"),
        ("z2", 3, "BLOCKED", "BLOCKED"),  # observed unknown before admission
        ("z2b", 2, "PASS", "FINISHED"),      # the other PPU continued
    ]
    assert "OUTCOME_UNKNOWN" in batch["units"][1]["reason"]
    # The lost submission was attempted exactly once and never repeated.
    assert len(gateways["z2"].posts) == 1 and len(gateways["z2b"].posts) == 1
    assert workflow._unknown_latched("z2") is not None
    assert workflow._unknown_latched("z2b") is None


def test_a_blocked_ppu_leaves_the_rest_of_the_batch_running(tmp_path):
    batches, workflow, gateways, coordinators = rig(tmp_path, aliases=("z2", "z2b"))
    original = coordinators["z2"].assets

    def recovery_required(alias):
        return {**original(alias), "state": "RECOVERY_REQUIRED"}

    coordinators["z2"].assets = recovery_required
    started = batches.start_batch(with_start(workflow, [one("z2", 2), one("z2b", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    # Some Targets ran and one never could: that is PARTIAL, not FAIL.
    assert batch["outcome"] == "PARTIAL"
    assert units_of(batch) == [("z2", 2, "BLOCKED", "BLOCKED"), ("z2b", 2, "PASS", "FINISHED")]
    assert batch["units"][0]["reason"] == "ADMISSION_PPU_RECOVERY_REQUIRED"
    assert gateways["z2"].posts == [] and len(gateways["z2b"].posts) == 1


def test_a_blocked_target_spends_no_retry_budget_and_misses_no_threshold(tmp_path):
    batches, workflow, _g, coordinators = rig(tmp_path, aliases=("z2", "z2b"),
                                        per_alias={"z2b": {"job_final": "failed"}})
    original = coordinators["z2"].assets
    coordinators["z2"].assets = lambda alias: {**original(alias), "state": "RECOVERY_REQUIRED"}
    started = batches.start_batch(with_start(workflow, 
        [one("z2", 2), one("z2b", 2)], retry_limit=0,
        stop_policy={"kind": "failed_sites", "threshold": 2}))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    # One BLOCKED and one FAIL: the threshold of 2 definite failures is NOT met.
    assert [u["outcome"] for u in batch["units"]] == ["BLOCKED", "FAIL"]
    assert batch["units"][0]["attempts"] == []
    assert batch["outcome"] == "FAIL"


def test_a_batch_whose_targets_are_all_blocked_is_still_admitted(tmp_path):
    batches, workflow, gateways, coordinators = rig(tmp_path, aliases=("z2", "z2b"))
    for alias in ("z2", "z2b"):
        original = coordinators[alias].assets
        coordinators[alias].assets = (
            lambda _a, original=original: {**original(_a), "state": "RECOVERY_REQUIRED"})
    start_id = workflow.issue_batch_start({"kind": "batch"})["start"]["start_id"]
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3), one("z2b", 2)], start_id=start_id))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    # A Batch nobody can run is still a Batch: admitted, journalled and
    # reconcilable, with every Target carrying its own reason.
    assert batch["outcome"] == "BLOCKED" and batch["execution_status"] == "COMPLETED"
    assert [u["outcome"] for u in batch["units"]] == ["BLOCKED"] * 3
    assert all(u["reason"] == "ADMISSION_PPU_RECOVERY_REQUIRED" for u in batch["units"])
    assert all(u["failure_domain"] == "TARGET_NOT_READY" for u in batch["units"])
    assert all(u["attempts"] == [] for u in batch["units"])
    assert gateways["z2"].posts == [] and gateways["z2b"].posts == []
    # The start was consumed by the admission; replaying it is a 409, and the
    # Batch is findable by read-only reconciliation.
    with pytest.raises(ProgrammingError) as caught:
        batches.start_batch(with_start(workflow, [one("z2", 2)], start_id=start_id))
    assert caught.value.code == "programming_start_not_startable"
    reconciled = batches.reconcile_start(start_id)["reconciliation"]
    assert reconciled["state"] == "TERMINAL_CONFIRMED"
    assert reconciled["batch"]["batch_id"] == batch["batch_id"]


def test_an_invalid_specification_is_refused_even_when_no_ppu_is_ready(tmp_path):
    batches, workflow, gateways, coordinators = rig(tmp_path, aliases=("z2",))
    original = coordinators["z2"].assets
    coordinators["z2"].assets = lambda _a: {**original(_a), "state": "RECOVERY_REQUIRED"}
    # Every PPU is unready, but the request itself is illegal. An unusable
    # specification must never be mistaken for a legitimately BLOCKED Batch.
    with pytest.raises(ProgrammingError) as caught:
        batches.start_batch({**with_start(workflow, [one("z2", 2)]),
                             "operations": ["erase", "verify"]})
    assert caught.value.code == "operations_invalid"
    assert batches._batches == {} and gateways["z2"].posts == []


def test_an_unknown_target_refuses_the_whole_batch(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2",))
    with pytest.raises(ProgrammingError) as caught:
        batches.start_batch(with_start(workflow, [one("z2", 2), one("absent", 2)]))
    assert caught.value.code == "ppu_not_found"
    assert batches._batches == {} and gateways["z2"].posts == []


def test_the_stop_policy_counts_sites_across_ppus(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2", "z2b"), job_final="failed")
    import threading
    threshold = threading.Event()
    persist = batches._emit_locked
    def record(events, **kwargs):
        written = persist(events, **kwargs)
        if sum(u.get('outcome') == 'FAIL' for b in batches._batches.values() for u in b['units']) >= 2:
            threshold.set()
        return written
    batches._emit_locked = record
    defer_admission(batches, workflow, lambda a, site: a == 'z2b', threshold)
    started = batches.start_batch(with_start(workflow, 
        [one("z2", 2, 3), one("z2b", 2)], retry_limit=0,
        stop_policy={"kind": "failed_sites", "threshold": 2}))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert [u["outcome"] for u in batch["units"]] == ["FAIL", "FAIL", None]
    assert batch["units"][2]["reason"] == "STOP_POLICY_FAILED_SITES_THRESHOLD_REACHED"
    assert len(gateways["z2"].posts) == 2 and gateways["z2b"].posts == []


# ------------------------------------------------------------- resource reuse

def test_the_bundle_is_built_once_for_every_site_behind_one_route(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2", "z2b"))
    before = workflow._bundle_builds
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3), one("z2b", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "PASS"
    # One Route and one Image: built once, reused for all three Sites.
    assert workflow._bundle_builds == before + 1
    # Reuse is of the computation only - every Site still got its own plan,
    # Job Binding and Job.
    bindings = [a["job_binding_sha256"] for u in batch["units"] for a in u["attempts"]]
    plans = [a["plan_id"] for u in batch["units"] for a in u["attempts"]]
    assert len(set(plans)) == 3
    assert len(set(bindings)) == 2  # Site 2 on two PPUs shares nothing but its Site


# -------------------------------------------- the compatibility entry is gone

def test_the_alias_scoped_entry_no_longer_exists(tmp_path):
    batches, _w, _g, _c = rig(tmp_path, aliases=("z2",), sites=(2,))
    # PR-C retires the alias-scoped door (ADR 5.8). There is one entry into
    # the engine now, so there is no second place for semantics to drift to.
    for gone in ("start", "status", "request_stop"):
        assert not hasattr(batches, gone), gone


def test_a_single_target_batch_keeps_its_single_site_projection(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2",), sites=(2,))
    started = batches.start_batch(with_start(workflow, [one("z2", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "PASS"
    assert batch["targets"] == [{"ppu_alias": "z2", "site_ids": [2]}]
    # Derived from the one record, never stored or judged separately.
    assert batch["ppu_alias"] == "z2" and batch["site_id"] == 2
    assert len(batch["attempts"]) == 1 and len(gateways["z2"].posts) == 1


def test_a_multi_target_batch_is_read_by_its_own_id_and_names_no_single_ppu(tmp_path):
    batches, workflow, _g, _c = rig(tmp_path, aliases=("z2", "z2b"))
    started = batches.start_batch(with_start(workflow, [one("z2", 2), one("z2b", 2)]))
    batch_id = started["batch"]["batch_id"]
    batch = batches.status_batch(batch_id)["batch"]
    assert batch["batch_id"] == batch_id
    # A Batch over several PPUs belongs to none of them, so the projection a
    # single-Site Batch carries is absent rather than guessed.
    assert "ppu_alias" not in batch and "site_id" not in batch
    assert [u["ppu_alias"] for u in batch["units"]] == ["z2", "z2b"]


# --------------------------------------------------- journal and crash recovery

@pytest.mark.parametrize("name", [
    "bundle-programming-runs.json", "programming-batches.json", "programming-batches.json.v2",
    "programming-batches.json.v2.cycles", "programming-history",
    "programming-batches.json.pre-production-log",
])
def test_legacy_controller_state_is_never_read_and_refuses_start_up(tmp_path, name):
    """Only the production log is read. Legacy state is neither migrated,
    rewritten nor deleted; starting beside it would show an empty production
    state, so both the workflow and the Batch coordinator refuse."""
    state = tmp_path / "state"
    state.mkdir()
    legacy = state / name
    if name.endswith((".cycles", "history")):
        legacy.mkdir()
        (legacy / "a.jsonl").write_text('{"type": "cycle"}\n', encoding="utf-8")
        before = {p.name: p.read_bytes() for p in legacy.iterdir()}
    else:
        legacy.write_text('{"schema": "plasma.manager.programming-batch-journal.v1", '
                          '"batches": []}', encoding="utf-8")
        before = legacy.read_bytes()
    with pytest.raises(RuntimeError, match="PRODUCTION_LOG_LEGACY_STATE"):
        BundleProgrammingWorkflow(coordinator=SimpleNamespace(), registry=SimpleNamespace(),
                                  gateway_client_factory=None, gate=None, request_timeout_s=1.0,
                                  journal_path=state / "bundle-programming-runs.json")
    _b, workflow, _g, _c = rig(tmp_path, aliases=("z2",), sites=(2,))
    with pytest.raises(RuntimeError, match="PRODUCTION_LOG_LEGACY_STATE"):
        ProgrammingBatchCoordinator(workflow, journal_path=state / "programming-batches.json")
    after = ({p.name: p.read_bytes() for p in legacy.iterdir()} if legacy.is_dir()
             else legacy.read_bytes())
    assert after == before
    assert not (state / "production-log").exists()


def test_a_restart_judges_every_site_and_resubmits_nothing(tmp_path):
    held = []
    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2", "z2b"),
                                          spawn_batch=held.append)
    workflow.spawn = held.append
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3), one("z2b", 2)]))
    batch_job = held.pop()

    class Died(BaseException):
        pass

    batches.sleep = lambda _s: (_ for _ in ()).throw(Died())
    with pytest.raises(Died):
        batch_job()

    reloaded = ProgrammingBatchCoordinator(workflow, journal_path=tmp_path / "batches.json")
    batch = reloaded.status_batch(started["batch"]["batch_id"])["batch"]
    # Site 2 of z2 was in flight: not provably unsent, so never BLOCKED.
    # All independent lanes crossed Start before the dispatcher was cut.
    assert [u["outcome"] for u in batch["units"]] == [
        "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN"]
    assert batch["units"][0]["reason"] == "MANAGER_RESTARTED_DURING_ATTEMPT"
    assert batch["units"][1]["reason"] == "MANAGER_RESTARTED_DURING_ATTEMPT"
    assert batch["outcome"] == "OUTCOME_UNKNOWN"
    assert gateways["z2b"].posts == []  # nothing was submitted for the other PPU


def test_a_stop_mid_batch_leaves_the_running_site_alone_and_queues_nothing(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2", "z2b"))
    import threading
    stopped = threading.Event()
    defer_admission(batches, workflow, lambda a, site: (a, site) != ('z2', 2), stopped)
    original = gateways["z2"].relay
    seen = {}

    def relay(method, path, **kw):
        # The operator presses stop while the first Site's Job is running.
        if method == "GET" and path == "/api/status" and gateways["z2"].posts and not seen:
            batch_id = next(iter(batches._batches))
            seen["view"] = batches.request_stop_batch(batch_id, {"stop": "STOP_QUEUING"})
            stopped.set()
        return original(method, path, **kw)

    gateways["z2"].relay = relay
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3), one("z2b", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert seen["view"]["batch"]["stop_requested"] is True
    assert seen["view"]["batch"]["outcome"] is None  # the running attempt is not cut
    # The running Site finished for real; every Site after it queued nothing.
    assert units_of(batch) == [("z2", 2, "PASS", "FINISHED"),
                               ("z2", 3, None, "SKIPPED"),
                               ("z2b", 2, None, "SKIPPED")]
    assert all(u["reason"] == "STOP_REQUESTED_NOTHING_SUBMITTED" for u in batch["units"][1:])
    assert batch["execution_status"] == "STOPPED" and batch["outcome"] == "PARTIAL"
    assert len(gateways["z2"].posts) == 1 and gateways["z2b"].posts == []
    assert workflow._active_run("z2") is None


# ---------------------------------------------------------- failure domains

def break_assets(coordinators, alias, state=None, raises=None):
    """Make one PPU's Active Set read refuse, or fail outright."""
    original = coordinators[alias].assets

    def assets(_alias):
        if raises is not None:
            raise raises
        return {**original(_alias), "state": state}

    coordinators[alias].assets = assets


def break_gateway(gateways, alias, exc):
    """Make one PPU's Gateway unreachable, as a network fault would."""
    original = gateways[alias].relay

    def relay(method, path, **kw):
        if method == "GET" and path == "/api/status":
            raise exc
        return original(method, path, **kw)

    gateways[alias].relay = relay


@pytest.mark.parametrize("fault, domain, reason_fragment", [
    ("busy", "TARGET_NOT_READY", "PPU_BUSY"),  # lease held by another owner
    ("recovery", "TARGET_NOT_READY", "PPU_RECOVERY_REQUIRED"),
    ("timeout", "TARGET_STATE_UNAVAILABLE", "PPU_STATE_UNREADABLE_TimeoutError"),
    ("unreachable", "TARGET_STATE_UNAVAILABLE", "PPU_STATE_UNREADABLE_ConnectionError"),
    ("platform_unreadable", "TARGET_STATE_UNAVAILABLE", "PPU_STATE_UNREADABLE_BootstrapManagerError"),
])
def test_one_broken_ppu_is_isolated_and_the_healthy_one_still_runs(
        tmp_path, fault, domain, reason_fragment):
    batches, workflow, gateways, coordinators = rig(tmp_path, aliases=("z2", "z2b"))
    if fault == "busy":
        gateways["z2"].busy = True
    elif fault == "recovery":
        break_assets(coordinators, "z2", state="RECOVERY_REQUIRED")
    elif fault == "timeout":
        break_gateway(gateways, "z2", TimeoutError("ppu timed out"))
    elif fault == "unreachable":
        break_gateway(gateways, "z2", ConnectionError("runtime unreachable"))
    else:
        from plasma_manager.bootstrap import BootstrapManagerError
        break_assets(coordinators, "z2", raises=BootstrapManagerError("remote asset response untrusted"))
    started = batches.start_batch(with_start(workflow, [one("z2", 2), one("z2b", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    broken, healthy = batch["units"]
    # Nothing was submitted for the broken PPU, so the doubt stays local to it.
    assert broken["outcome"] == "BLOCKED" and broken["attempts"] == []
    assert broken["failure_domain"] == domain
    assert reason_fragment in broken["reason"]
    assert healthy["outcome"] == "PASS"
    assert gateways["z2"].posts == [] and len(gateways["z2b"].posts) == 1
    # A single PPU's fault is never promoted to a shared control failure.
    assert batch["failure_domain"] is None
    assert batch["outcome"] == "PARTIAL"


def test_a_ppu_that_goes_quiet_after_submitting_is_unknown_not_blocked(tmp_path):
    batches, workflow, gateways, _c = rig(
        tmp_path, aliases=("z2", "z2b"), per_alias={"z2": {"post_raises": True}})
    started = batches.start_batch(with_start(workflow, [one("z2", 2), one("z2b", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    lost, healthy = batch["units"]
    # A Job may have reached it. That is never reduced to BLOCKED, and it is
    # never resent.
    assert lost["outcome"] == "OUTCOME_UNKNOWN"
    assert lost["failure_domain"] == "TARGET_TRANSACTION_UNKNOWN"
    assert len(gateways["z2"].posts) == 1
    assert healthy["outcome"] == "PASS"
    assert workflow._unknown_latched("z2") is not None
    assert workflow._unknown_latched("z2b") is None


SHARED_GATES = [
    ("authority", lambda alias: ("SHARED_CONTROL_FAILURE", "AUTHORITY_CONTROL_UNUSABLE")),
    ("policy", lambda alias: ("SHARED_CONTROL_FAILURE", "MANAGER_CONTROL_PLANE_UNAVAILABLE")),
]


@pytest.mark.parametrize("label, gate", SHARED_GATES, ids=[s[0] for s in SHARED_GATES])
def test_a_shared_control_failure_stops_the_whole_batch_at_admission(tmp_path, label, gate):
    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2", "z2b"), shared_control_gate=lambda: gate("manager-shared"))
    with pytest.raises(ProgrammingError) as caught:
        batches.start_batch(with_start(workflow, [one("z2", 2), one("z2b", 2)]))
    # Not one PPU's problem: nothing is admitted and nothing is submitted.
    assert caught.value.code == "manager_shared_control_failure"
    assert caught.value.status == 503
    assert batches._batches == {}
    assert gateways["z2"].posts == [] and gateways["z2b"].posts == []


def test_a_shared_control_failure_mid_batch_submits_nothing_further(tmp_path):
    import threading
    first_done = threading.Event()
    seen = {"n": 0}

    def gate(alias):
        # Two admission checks and the first Site's execution check pass;
        # the shared control then fails before the second PPU is operated.
        seen["n"] += 1
        if alias == 'z2b':
            assert first_done.wait(10)
            return 'SHARED_CONTROL_FAILURE', 'SCHEDULER_STATE_CORRUPT'
        return None

    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2", "z2b"), platform_gate=gate)
    original_status = workflow.run_status
    def status(*args, **kwargs):
        result = original_status(*args, **kwargs)
        if result['run']['outcome'] is not None:
            first_done.set()
        return result
    workflow.run_status = status
    # Synchronous test workflow can complete inside Start before status polling.
    original_start = workflow.start
    def start(*args, **kwargs):
        result = original_start(*args, **kwargs)
        first_done.set()
        return result
    workflow.start = start
    started = batches.start_batch(with_start(workflow, [one("z2", 2), one("z2b", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["failure_domain"] == "SHARED_CONTROL_FAILURE"
    done, stopped = batch["units"]
    assert done["outcome"] == "PASS"                      # evidence already earned is kept
    assert stopped["outcome"] is None                     # never guessed into a failure
    assert stopped["status"] == "SKIPPED"
    assert stopped["reason"].startswith("SHARED_CONTROL_FAILURE_")
    assert len(gateways["z2"].posts) == 1 and gateways["z2b"].posts == []
    assert batch["outcome"] == "PARTIAL"


def test_a_gate_that_cannot_be_executed_is_shared_not_local(tmp_path):
    def gate(alias):
        raise RuntimeError("fleet poller is not configured")

    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2", "z2b"), shared_control_gate=lambda: gate("manager-shared"))
    with pytest.raises(ProgrammingError) as caught:
        batches.start_batch(with_start(workflow, [one("z2", 2), one("z2b", 2)]))
    # "I could not tell" is never read as "only this PPU is affected".
    assert caught.value.code == "manager_shared_control_failure"
    assert "GATE_NOT_EXECUTABLE_RuntimeError" in caught.value.message
    assert gateways["z2"].posts == [] and gateways["z2b"].posts == []


def test_a_journal_that_cannot_be_written_stops_submission_and_says_so(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2", "z2b"))
    import threading
    failed = threading.Event()
    log = batches.production_log
    original = log.append
    readiness = workflow.target_block

    def held_peer(alias, site, **kwargs):
        if alias == "z2b":
            assert failed.wait(10)
        return readiness(alias, site, **kwargs)

    def persist(events, **kwargs):
        # Fail z2's first Batch write after its attempt started. The peer
        # cannot race ahead and acquire its own attempt before this failure.
        if failed.is_set() or any(item["event"] == "ATTEMPT.STARTED"
                                  and " PPU z2 " in item["summary"] + " " for item in events):
            failed.set()
            raise OSError("journal device is full")
        return original(events, **kwargs)

    workflow.target_block = held_peer
    log.append = persist
    started = batches.start_batch(with_start(workflow, [one("z2", 2), one("z2b", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["failure_domain"] == "SHARED_CONTROL_FAILURE"
    # The Batch does not claim a state it could not store.
    assert batch["journal_persisted"] is False
    assert gateways["z2b"].posts == []          # nothing further was submitted
    assert batch["units"][1]["outcome"] is None


def test_a_shared_failure_starts_no_new_job_and_no_retry(tmp_path):
    def gate(alias):
        return ("SHARED_CONTROL_FAILURE", "AUTHORITY_CONTROL_UNUSABLE")

    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2", "z2b"),
                                    platform_gate=gate, job_final="failed")
    batch = batches.start_batch(with_start(workflow, [one("z2", 2), one("z2b", 2)], retry_limit=3))['batch']
    assert batch['failure_domain'] == 'SHARED_CONTROL_FAILURE'
    assert gateways["z2"].posts == [] and gateways["z2b"].posts == []


# ------------------------------------------ admission reads each Site itself

def busy_site(gateway, site):
    """Report ONE Site of this PPU as busy; every other Site stays idle."""
    original = gateway.relay

    def relay(method, path, **kw):
        status, headers, payload = original(method, path, **kw)
        if method == "GET" and path == "/api/status":
            data = json.loads(payload)
            next(row for row in data["sites"] if row["site_id"] == site).update(
                state="busy", current_job_id=f"job-site-{site}")
            payload = json.dumps(data).encode()
        return status, headers, payload

    gateway.relay = relay


def test_a_busy_site_blocks_itself_and_not_the_other_sites_of_its_ppu(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2",), sites=(2, 3))
    busy_site(gateways["z2"], 2)
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    units = {unit["site_id"]: unit for unit in batch["units"]}
    # The Target gate judges ONE Site. Site 2 being busy is not evidence
    # about Site 3, and reporting Site 3 as BLOCKED would report a Site that
    # was never read.
    assert units[2]["outcome"] == "BLOCKED"
    assert units[2]["reason"] == "ADMISSION_SITE_NOT_READY_OR_BUSY"
    assert units[2]["failure_domain"] == "TARGET_NOT_READY"
    assert units[2]["attempts"] == []
    assert units[3]["outcome"] == "PASS"
    assert batch["outcome"] == "PARTIAL"
    assert len(gateways["z2"].posts) == 1
    assert gateways["z2"].posts[0]["site_id"] == 3


def test_the_platform_gate_is_asked_once_per_ppu_and_covers_its_sites(tmp_path):
    asked = []

    def gate(alias):
        asked.append(alias)
        return ("TARGET_NOT_READY", "PPU_PLATFORM_STATE_INVALID")

    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2", "z2b"),
                                          sites=(2, 3), platform_gate=gate)
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3), one("z2b", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    # The Platform gate judges the PPU, so one verdict covers every Site of
    # that PPU and the Batch does not read the same Platform state N times.
    assert sorted(asked) == ["z2", "z2b"]
    assert [u["outcome"] for u in batch["units"]] == ["BLOCKED"] * 3
    assert all(u["reason"] == "ADMISSION_PPU_PLATFORM_STATE_INVALID" for u in batch["units"])
    assert gateways["z2"].posts == [] and gateways["z2b"].posts == []


@pytest.mark.parametrize("repeat", [1, 2])
def test_first_cycle_shares_fresh_platform_proof_per_ppu(tmp_path, repeat):
    from types import SimpleNamespace
    holder = {}
    checked = []

    def gate(alias, *, evidence=None, platform=None):
        if evidence is not None and platform is None:
            checked.append(alias)
            evidence.update(platform=holder[alias].status(alias), platform_at=time.monotonic())
        return None

    batches, workflow, gateways, coordinators = rig(
        tmp_path, aliases=("z2", "z2b"), sites=(2, 3),
        platform_gate=gate, platform_gate_evidence=gate)
    holder.update(coordinators)
    workflow.coordinator.credentials = SimpleNamespace(
        ppu_class=lambda _alias: "unknown",
        public_state=lambda _alias: {"device_id": None, "controller_generation": None,
                                     "controller_id": None})
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3), one("z2b", 2, 3)],
                                             repeat=repeat, replace_ic_before_next_cycle=False))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "PASS", (batch["counts"], [u["reason"] for u in batch["units"]])
    # First Cycle: one proof per PPU. Each later Site Cycle rechecks the
    # Platform, but its immediately following Plan must not repeat that read.
    expected = 1 + 2 * (repeat - 1)
    assert sorted(checked) == ["z2"] * expected + ["z2b"] * expected
    assert all(coord.calls.count("status") == expected for coord in coordinators.values())
    assert all(len(gateway.posts) == 2 * repeat for gateway in gateways.values())


def test_batch_keeps_authentication_unavailable_failure_domain(tmp_path):
    batches, workflow, gateways, coordinators = rig(tmp_path, sites=(2,))
    coordinators["z2"].authentication = "UNAVAILABLE"
    started = batches.start_batch(with_start(workflow, [one("z2", 2)]))
    unit = batches.status_batch(started["batch"]["batch_id"])["batch"]["units"][0]
    assert unit["outcome"] == "BLOCKED"
    assert unit["reason"] == "bootstrap_authentication_unavailable"
    assert unit["failure_domain"] == "TARGET_STATE_UNAVAILABLE"
    assert gateways["z2"].posts == []


def test_shared_platform_proof_still_rechecks_operation_state(tmp_path):
    # DPS-01: a deployment admitted by the PPU after the shared proof was read
    # still blocks every unit of that PPU on its own re-evaluation.
    holder = {}

    def gate(alias, *, evidence=None, platform=None):
        if holder.get("deploying"):
            return ("TARGET_NOT_READY", "PPU_PLATFORM_MAINTENANCE_ACTIVE")
        if evidence is not None:
            evidence["platform"] = holder["coordinator"].status(alias)
            holder["deploying"] = True
        return None

    batches, workflow, gateways, coordinators = rig(
        tmp_path, sites=(2, 3), platform_gate=gate, platform_gate_evidence=gate)
    holder.update(coordinator=coordinators["z2"])
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3)]))
    units = batches.status_batch(started["batch"]["batch_id"])["batch"]["units"]
    assert all(u["outcome"] == "BLOCKED" and
               u["reason"].endswith("PPU_PLATFORM_MAINTENANCE_ACTIVE") for u in units)
    assert gateways["z2"].posts == []


# ------------------------------------------------------- the start is required

def test_the_canonical_resource_requires_a_manager_issued_start(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2",), sites=(2,))
    with pytest.raises(ProgrammingError) as caught:
        batches.start_batch(body([one("z2", 2)]))
    # The start_id is the sole idempotency token: a Batch without one could
    # not be reconciled after a lost answer, so it is not a Batch.
    assert caught.value.code == "invalid_request" and caught.value.status == 400
    assert "start_id" in caught.value.message
    assert batches._batches == {} and gateways["z2"].posts == []
    # With one, the same request is admitted.
    admitted = batches.start_batch(with_start(workflow, [one("z2", 2)]))["batch"]
    assert admitted["outcome"] == "PASS" and admitted["start_id"] is not None


def test_a_start_is_issued_under_no_ppu_and_admits_any_target_set(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2", "z2b"))
    issued = workflow.issue_batch_start({"kind": "batch"})["start"]
    # Manager-owned: the token names no PPU, so no Target Set ordering and no
    # choice of Targets can make a legal start illegal.
    assert issued["ppu_alias"] is None
    started = batches.start_batch(
        with_start(workflow, [one("z2b", 2), one("z2", 2)], start_id=issued["start_id"]))
    assert started["batch"]["start_id"] == issued["start_id"]
    assert [u["ppu_alias"] for u in started["batch"]["units"]] == ["z2b", "z2"]
    assert len(gateways["z2"].posts) == 1 and len(gateways["z2b"].posts) == 1


def test_a_consumed_or_unknown_start_is_refused(tmp_path):
    batches, workflow, gateways, _c = rig(tmp_path, aliases=("z2",), sites=(2,))
    start_id = workflow.issue_batch_start({"kind": "batch"})["start"]["start_id"]
    batches.start_batch(with_start(workflow, [one("z2", 2)], start_id=start_id))
    for token in (start_id, "f" * 32):
        with pytest.raises(ProgrammingError) as caught:
            batches.start_batch(with_start(workflow, [one("z2", 2)], start_id=token))
        assert caught.value.code == "programming_start_not_startable"
        assert caught.value.status == 409
    assert len(gateways["z2"].posts) == 1


@pytest.mark.parametrize("outcome,stop", [("PASS", False), ("FAIL", False),
    ("PARTIAL", False), ("OUTCOME_UNKNOWN", False), ("BLOCKED", True)])
def test_terminal_batch_time_freezes_for_all_verdicts(tmp_path, monkeypatch, outcome, stop):
    from datetime import datetime, timezone
    import plasma_manager.programming_batch as module
    held = []
    batches, workflow, gateways, _ = rig(tmp_path, spawn_batch=held.append)
    started = batches.start_batch(with_start(workflow, [one("z2", 2)]))["batch"]
    record = batches._batches[started["batch_id"]]
    start = "2026-11-16T12:00:00+00:00"
    end = "2026-11-16T12:00:16+00:00"

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(end)

    monkeypatch.setattr(module, "datetime", Clock)
    record.update(started_at=start, stop_requested=stop)
    # Exercise finalization for the aggregate verdict, without remote Jobs.
    verdicts = ["PASS", "BLOCKED"] if outcome == "PARTIAL" else [outcome]
    record["units"] = [dict(record["units"][0], site_id=i + 1, outcome=v)
                       for i, v in enumerate(verdicts)]
    batches._finish(record, None)
    assert record["outcome"] == outcome
    for _ in range(2):
        view = batches.status_batch(record["batch_id"])["batch"]
        assert (view["started_at"], view["finished_at"]) == (start, end)
    restored = ProgrammingBatchCoordinator(workflow, journal_path=tmp_path / "batches.json")
    assert restored.status_batch(record["batch_id"])["batch"]["finished_at"] == end
    assert not gateways["z2"].posts


def test_batch_acceptance_reconciliation_and_recovery_keep_timing(tmp_path):
    held = []
    batches, workflow, gateways, _ = rig(tmp_path, spawn_batch=held.append)
    request = with_start(workflow, [one("z2", 2)])
    accepted = batches.start_batch(request)["batch"]
    assert accepted["started_at"] is not None
    assert accepted["finished_at"] is None
    reconciled = batches.reconcile_start(request["start_id"])["reconciliation"]["batch"]
    assert reconciled["started_at"] == accepted["started_at"]
    assert reconciled["finished_at"] is None
    path = tmp_path / "batches.json"
    restored = ProgrammingBatchCoordinator(workflow, journal_path=path)
    terminal = restored.status_batch(accepted["batch_id"])["batch"]
    assert terminal["started_at"] == accepted["started_at"]
    assert terminal["finished_at"] >= accepted["started_at"]
    assert not gateways["z2"].posts


# --- U1: Resources made Active before the Batch Reservation ------------------------

ACTIVATION_STEPS = ["B1_UPLOAD", "B2_ADMIT", "B3_SUBMIT", "B3_ACTIVATE"]


def test_a_batch_activates_missing_resources_once_before_its_reservation(tmp_path):
    batches, workflow, gateways, coordinators = rig(tmp_path, aliases=("z2", "z2b"))
    coord = coordinators["z2"]
    coord.active_sha = None   # EMPTY Active Set: the Route's Resources are not Active
    acquired_after_b3 = []
    events = []
    sync_tokens = []
    relay = gateways["z2"].relay

    def observe(method, path, **kwargs):
        if method == "POST":
            if path == "/api/resource-reservations":
                action = json.loads(kwargs["body"])["action"]
                if action == "acquire":
                    acquired_after_b3.append("B3" in coord.calls)
                    events.append("reserve")
            elif path == "/api/pre-start-time-sync":
                events.append("sync")
                sync_tokens.append((json.loads(kwargs["body"])["token"],
                                    gateways["z2"].resource_reservation["token"]))
            elif path == "/api/jobs":
                events.append("job")
        return relay(method, path, **kwargs)

    gateways["z2"].relay = observe
    started = batches.start_batch(with_start(
        workflow, [one("z2", 2, 3), one("z2b", 2)],
        repeat=2, replace_ic_before_next_cycle=False))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "PASS", batch
    # One activation for the whole Batch (2 Sites x 2 Cycles), never an FPGA load.
    assert coord.calls.count("B2") == 1 and coord.calls.count("B3") == 1
    assert coord.b3_body["fpga_load"] is False and coord.b3_body["mode"] == "activate"
    activation = batch["resource_activation"]
    assert list(activation) == ["z2"]
    assert activation["z2"]["result"] == "PASS" and activation["z2"]["fpga_load"] is False
    assert [s["step"] for s in activation["z2"]["steps"]] == ACTIVATION_STEPS + ["FPGA_RESOLVE"]
    # The Reservation is acquired only after B3 and every Job reuses the Resources.
    assert acquired_after_b3 == [True]
    assert events[:3] == ["reserve", "sync", "job"]
    assert len(sync_tokens) == 1 and sync_tokens[0][0] == sync_tokens[0][1]
    assert len(gateways["z2"].posts) == 4 and len(gateways["z2b"].posts) == 2
    assert all(run.plan["activation_required"] is False for run in workflow._runs.values())
    assert gateways["z2"].reservation_calls[0] == "acquire"
    assert gateways["z2"].reservation_calls[-1] == "release"


def test_already_active_resources_are_reused_without_activation(tmp_path):
    batches, workflow, gateways, coordinators = rig(tmp_path)
    started = batches.start_batch(with_start(workflow, [one("z2", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "PASS"
    assert "resource_activation" not in batch
    assert not {"B1_create", "B2", "B3"} & set(coordinators["z2"].calls)


@pytest.mark.parametrize("b3, reason, domain", [
    ({"b3_raises": True}, "B3_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT",
     "TARGET_TRANSACTION_UNKNOWN"),
    ({"status_raises_after_b3": True}, "B3_STATE_UNKNOWN_DO_NOT_RESUBMIT",
     "TARGET_TRANSACTION_UNKNOWN"),
    ({"b3_final": "failed"}, "B3_FAILED", "TARGET_NOT_READY"),
    ({"b3_raises": BootstrapRequestRefused("B3", "B3_B2_ADMISSION_EXPIRED")},
     "B3_SUBMISSION_REFUSED", "TARGET_NOT_READY"),
])
def test_a_failed_or_unknown_activation_blocks_its_ppu_and_touches_no_dut(
        tmp_path, b3, reason, domain):
    batches, workflow, gateways, coordinators = rig(tmp_path, aliases=("z2", "z2b"))
    coord = coordinators["z2"]
    coord.active_sha = None
    for key, value in b3.items():
        setattr(coord, key, value)
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3), one("z2b", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    # The healthy PPU still ran; the activating PPU submitted no Job and
    # holds no Reservation, and B3 was sent exactly once (never resubmitted).
    assert batch["outcome"] == "PARTIAL"
    assert units_of(batch) == [("z2", 2, "BLOCKED", "BLOCKED"), ("z2", 3, "BLOCKED", "BLOCKED"),
                               ("z2b", 2, "PASS", "FINISHED")]
    assert {u["reason"] for u in batch["units"][:2]} == {f"ADMISSION_{reason}"}
    assert {u["failure_domain"] for u in batch["units"][:2]} == {domain}
    assert gateways["z2"].posts == [] and gateways["z2"].reservation_calls == []
    assert coord.calls.count("B3") == 1
    activation = batch["resource_activation"]["z2"]
    assert activation["result"] == "BLOCKED" and activation["reason"] == reason


def test_activation_needs_a_released_ppu(tmp_path):
    batches, workflow, gateways, coordinators = rig(tmp_path, busy=True)
    coordinators["z2"].active_sha = None
    started = batches.start_batch(with_start(workflow, [one("z2", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert units_of(batch) == [("z2", 2, "BLOCKED", "BLOCKED")]
    assert batch["units"][0]["reason"] == "ADMISSION_PPU_BUSY"
    assert "B1_create" not in coordinators["z2"].calls and gateways["z2"].posts == []


def test_a_plan_inside_a_batch_never_activates(tmp_path):
    from plasma_manager.programming import BatchPreparation
    _b, workflow, _g, coordinators = rig(tmp_path)
    coordinators["z2"].active_sha = None
    request = {k: v for k, v in body([one("z2", 2)]).items() if k != "targets"}
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan("z2", {**request, "site_id": 2}, preparation=BatchPreparation())
    assert caught.value.code == "batch_resource_not_active"
    assert "B1_create" not in coordinators["z2"].calls


def test_resources_still_not_active_after_activation_submit_nothing(tmp_path):
    batches, workflow, gateways, coordinators = rig(tmp_path)
    coordinators["z2"].active_sha = None
    gateways["z2"].resource_for = lambda _active: "d" * 64   # B3 did not yield the Route's Resources
    started = batches.start_batch(with_start(workflow, [one("z2", 2)]))
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert units_of(batch) == [("z2", 2, "BLOCKED", "BLOCKED")]
    assert batch["units"][0]["reason"] == "ADMISSION_RESOURCE_RESERVATION_REQUIRES_ACTIVE_SET"
    assert coordinators["z2"].calls.count("B3") == 1
    assert gateways["z2"].posts == [] and gateways["z2"].reservation_calls == []


def test_a_bundle_source_batch_activates_the_users_exact_archive(tmp_path):
    from .test_bundle_programming_workflow import user_bundle
    batches, workflow, gateways, coordinators = rig(tmp_path)
    coord = coordinators["z2"]
    coord.active_sha = None
    built = user_bundle()
    request = {k: v for k, v in body([one("z2", 2)]).items()
               if k not in ("image_base64", "image_filename")}
    request["bundle_base64"] = base64.b64encode(built.archive).decode()
    request["start_id"] = workflow.issue_batch_start({"kind": "batch"})["start"]["start_id"]
    started = batches.start_batch(request)
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "PASS" and batch["source"] == "bundle", batch
    # B1 carried the user's own bytes and B3 activated exactly that identity.
    assert bytes(coord.uploaded) == built.archive and coord.active_sha == built.archive_sha256
    assert coord.b3_body["fpga_load"] is False
    [post] = gateways["z2"].posts
    assert base64.b64decode(post["asset_base64"]) == image()
    assert not {"bundle_base64", "asset_set_sha256"} & set(post)


def test_read_memory_is_a_one_site_batch_attempt(tmp_path):
    batches, workflow, gateways, coordinators = rig(tmp_path)
    request = {"icpn": ICPN, "targets": [one("z2", 2)], "operation": "read",
               "address": 0x08000010, "length": 777,
               "start_id": workflow.issue_batch_start({"kind": "batch"})["start"]["start_id"]}
    started = batches.start_batch(request)
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "PASS", batch
    assert batch["operation"] == "read" and batch["operations"] is None
    assert batch["source"] == "range" and batch["counts"]["attempts"] == 1
    [post] = gateways["z2"].posts
    assert post["operation"] == "read" and "operations" not in post
    assert "asset_base64" not in post and "image_asset" not in post
    run = batch["current_run"]
    assert run["plan"]["operation"] == "read" and run["receipt"]["read_output"]["bytes"] == 777
    data, meta = workflow.read_output("z2", run["run_id"])
    assert len(data) == 777 and meta["sha256"] == run["receipt"]["read_output"]["sha256"]
    assert not {"B1_create", "B2", "B3"} & set(coordinators["z2"].calls)
    # A lost answer reconciles as a READ Batch, never as a programming one.
    view = batches.reconcile_start(request["start_id"])["reconciliation"]
    assert view["kind"] == "batch" and view["state"] == "TERMINAL_CONFIRMED"
    assert view["identity"]["operation"] == "read" and view["identity"]["operations"] is None


def test_a_read_batch_never_activates(tmp_path):
    batches, workflow, gateways, coordinators = rig(tmp_path)
    coordinators["z2"].active_sha = None
    request = {"icpn": ICPN, "targets": [one("z2", 2)], "operation": "read",
               "address": 0x08000010, "length": 64,
               "start_id": workflow.issue_batch_start({"kind": "batch"})["start"]["start_id"]}
    batch = batches.status_batch(batches.start_batch(request)["batch"]["batch_id"])["batch"]
    assert units_of(batch) == [("z2", 2, "BLOCKED", "BLOCKED")]
    assert batch["units"][0]["reason"] == "ADMISSION_RESOURCE_ACTIVATION_REQUIRES_IMAGE"
    assert "B1_create" not in coordinators["z2"].calls and gateways["z2"].posts == []


def test_running_job_waits_for_shared_post_admission_sample_without_http(tmp_path):
    from plasma_manager.fleet import FleetAggregator
    from plasma_manager.config import ManagerConfig
    batches, workflow, gateways, _ = rig(tmp_path)
    observer = FleetAggregator(ManagerConfig())
    endpoint = "http://shared-ppu"
    observer.observe_status(endpoint, lambda: {"sites": [], "terminal_evidence": []})
    workflow.status_observer = observer
    reads = []
    job = {"job_id": "accepted-job", "state": "success"}
    def publish(_endpoint, version, _timeout_s):
        assert version == 1
        reads.append(1)
        observer.observe_status(endpoint, lambda: {"terminal_evidence": [job]})
    observer.wait_status = publish
    workflow._update = lambda run, **changes: run.__dict__.update(changes)
    def forbidden(*args, **kwargs):
        raise AssertionError("Job consumer issued HTTP")
    client = SimpleNamespace(endpoint=endpoint, relay=forbidden)
    run = SimpleNamespace(site=2, plan={"job_timeout_s": 180})
    assert workflow._poll_job(run, client, "accepted-job") == job
    assert reads == [1]
    assert run.job["job_id"] == "accepted-job"


def test_inflight_pre_admission_status_is_not_job_evidence(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from plasma_manager.config import ManagerConfig
    from plasma_manager.fleet import FleetAggregator

    _, workflow, _, _ = rig(tmp_path)
    observer = FleetAggregator(ManagerConfig())
    endpoint = "http://shared-ppu"
    stale = {"sites": [{"site_id": 2, "latest_job": None}], "terminal_evidence": []}
    observer.observe_status(endpoint, lambda: stale)
    started, release = Event(), Event()
    fresh_job = {"job_id": "accepted-job", "state": "success"}
    fresh_reads, requests = [], []

    def in_flight_read():
        started.set()
        assert release.wait(5), "lane did not reach the observation barrier"
        return stale

    def latest_status(endpoint, *, after):
        # _poll_job has captured its admission cutoff before releasing the read.
        release.set()
        return observer.latest_status(endpoint, after=after)

    def next_periodic_read(_endpoint, _version, _timeout_s):
        fresh_reads.append(1)
        observer.observe_status(endpoint, lambda: {"terminal_evidence": [fresh_job]})

    def unavailable_receipt(*args, **kwargs):
        requests.append((args, kwargs))
        raise PPUTransportError("terminal Job receipt is unavailable")

    workflow.status_observer = SimpleNamespace(
        latest_status=latest_status, wait_status=next_periodic_read)
    client = SimpleNamespace(endpoint=endpoint, relay=unavailable_receipt)
    with ThreadPoolExecutor(max_workers=1) as pool:
        read = pool.submit(observer.observe_status, endpoint, in_flight_read)
        try:
            assert started.wait(5)
            assert workflow._poll_job(SimpleNamespace(site=2, plan={"job_timeout_s": 180}), client, "accepted-job") == fresh_job
        finally:
            release.set()
            assert read.result(timeout=5) == stale
    assert fresh_reads == [1]
    assert requests == []


def test_a_new_observation_ends_the_job_wait_early(tmp_path):
    import time
    from threading import Timer

    from plasma_manager.config import ManagerConfig
    from plasma_manager.fleet import FleetAggregator

    _, workflow, _, _ = rig(tmp_path)
    observer = FleetAggregator(ManagerConfig())
    endpoint, job_id = "http://shared-ppu", "accepted-job"
    running = {"terminal_evidence": [], "sites": [
        {"site_id": 2, "latest_job": {"job_id": job_id, "state": "running"}}]}
    done = {"terminal_evidence": [{"job_id": job_id, "state": "success"}]}
    observer.observe_status(endpoint, lambda: running)
    workflow.status_observer = observer
    workflow.job_poll_interval_s = 30.0
    checks = []
    latest = observer.latest_status
    observer.latest_status = lambda *a, **kw: checks.append(1) or latest(*a, **kw)

    def forbidden(*args, **kwargs):
        raise AssertionError("Job lane issued HTTP")

    timers = [Timer(0.05, observer.observe_status, (endpoint, lambda: running)),
              Timer(0.15, observer.observe_status, (endpoint, lambda: done))]
    for timer in timers:
        timer.start()
    started = time.monotonic()
    try:
        assert workflow._poll_job(SimpleNamespace(site=2, plan={"job_timeout_s": 180}), SimpleNamespace(
            endpoint=endpoint, relay=forbidden), job_id)["state"] == "success"
        assert time.monotonic() - started < 10
    finally:
        for timer in timers:
            timer.join()
    assert len(checks) == 3  # pre-admission, running, terminal: no spurious check


@pytest.mark.parametrize("fault", ["one_failure", "lost"])
def test_a_job_waits_out_one_failed_status_read_but_a_lost_ppu_ends_unknown(tmp_path, fault):
    import time
    from threading import Event, Thread

    from plasma_manager.config import ManagerConfig
    from plasma_manager.fleet import FleetAggregator

    _, workflow, _, _ = rig(tmp_path)
    observer = FleetAggregator(ManagerConfig(poll_interval_s=0.2, request_timeout_s=0.2))
    max_age = 0.2 + 0.2 * 4
    endpoint, job_id = "http://shared-ppu", "accepted-job"
    running = {"terminal_evidence": [], "sites": [
        {"site_id": 2, "latest_job": {"job_id": job_id, "state": "running"}}]}
    done = {"terminal_evidence": [{"job_id": job_id, "state": "success"}]}
    observer.observe_status(endpoint, lambda: running)
    workflow.status_observer = observer
    workflow.job_poll_interval_s = 0.05
    last_success, stop = [], Event()

    def forbidden(*args, **kwargs):
        raise AssertionError("Job lane issued HTTP")

    def failed_read():
        raise PPUTransportError("lost observation")

    def producer():
        stop.wait(0.05)
        last_success.append(time.monotonic())
        observer.observe_status(endpoint, lambda: running)
        for _ in range(30 if fault == "lost" else 1):
            if stop.wait(0.1):
                return
            with pytest.raises(PPUTransportError):
                observer.observe_status(endpoint, failed_read)
        stop.wait(0.1)
        observer.observe_status(endpoint, lambda: done)

    thread = Thread(target=producer)
    thread.start()
    try:
        poll = lambda: workflow._poll_job(  # noqa: E731
            SimpleNamespace(site=2, plan={"job_timeout_s": 180}), SimpleNamespace(endpoint=endpoint, relay=forbidden), job_id)
        if fault == "lost":
            with pytest.raises(Exception, match="JOB_STATUS_UNKNOWN_DO_NOT_RESUBMIT"):
                poll()
            # Repeated failures neither shorten nor extend the existing age limit.
            assert max_age <= time.monotonic() - last_success[0] < max_age + 2
        else:
            assert poll()["state"] == "success"
    finally:
        stop.set()
        thread.join()


def test_eight_job_lanes_consume_one_periodic_ppu_producer(tmp_path):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from plasma_manager.config import ManagerConfig
    from plasma_manager.fleet import FleetAggregator
    from plasma_manager.poller import FleetPoller
    _, workflow, _, _ = rig(tmp_path)
    observer = FleetAggregator(ManagerConfig(poll_interval_s=0.02))
    endpoint = "http://periodic-ppu"
    jobs = [{"job_id": f"job-{site}", "state": "success"} for site in range(1, 9)]
    calls = []
    def read():
        calls.append(threading.current_thread().name)
        return {"terminal_evidence": jobs}
    source = SimpleNamespace(fleet_snapshot=lambda: {
        "ppus": [], "status": observer.observe_status(endpoint, read)})
    poller = FleetPoller(source, 0.02)
    observer.observe_status(endpoint, lambda: {"terminal_evidence": []})
    workflow.status_observer = observer
    workflow.sleep = time.sleep
    workflow.job_poll_interval_s = 0.005
    workflow._update = lambda run, **changes: run.__dict__.update(changes)
    ready = threading.Barrier(9)
    def forbidden(*args, **kwargs):
        raise AssertionError("Job lane issued HTTP")
    client = SimpleNamespace(endpoint=endpoint, relay=forbidden)
    def consume(site):
        ready.wait(2)
        return workflow._poll_job(SimpleNamespace(site=site, plan={"job_timeout_s": 180}), client, f"job-{site}")
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(consume, site) for site in range(1, 9)]
        ready.wait(2)
        poller.start(prime_cache=False)
        try:
            assert [future.result(timeout=2) for future in futures] == jobs
        finally:
            poller.stop(timeout_s=2)
    assert calls
    assert set(calls) == {"plasma-manager-fleet-poller"}


# --- ADR-0004: Job-driven FPGA resolution before the Batch Reservation -----------

SWITCH_SHA = "5" * 64


def fpga_switch(coord, **extra):
    coord.fpga_plan = {"decision": "switch", "code": "FPGA_SWITCH_REQUIRED",
                       "asset_set_sha256": SWITCH_SHA, "image_id": "z2-swd-opp-v1"}
    for key, value in extra.items():
        setattr(coord, key, value)


def test_a_compatible_loaded_image_is_reused_without_an_execute(tmp_path):
    batches, workflow, gateways, coordinators = rig(tmp_path)
    batch = batches.status_batch(batches.start_batch(
        with_start(workflow, [one("z2", 2, 3)]))["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "PASS", batch
    [plan] = coordinators["z2"].fpga_calls
    assert plan == {"kind": "fpga-resolve",
                    "requirement": {"site_ids": [2, 3], "operations": FULL}}
    assert "resource_activation" not in batch


def test_a_read_batch_resolves_the_fpga_for_its_read_operation(tmp_path):
    batches, workflow, gateways, coordinators = rig(tmp_path)
    request = {"icpn": ICPN, "targets": [one("z2", 2)], "operation": "read",
               "address": 0x08000010, "length": 64,
               "start_id": workflow.issue_batch_start({"kind": "batch"})["start"]["start_id"]}
    batch = batches.status_batch(batches.start_batch(request)["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "PASS", batch
    assert coordinators["z2"].fpga_calls[0]["requirement"] == {"site_ids": [2],
                                                               "operations": ["read"]}


def test_a_required_switch_runs_exactly_once_and_then_reserves(tmp_path):
    batches, workflow, gateways, coordinators = rig(tmp_path)
    coord = coordinators["z2"]
    fpga_switch(coord)
    batch = batches.status_batch(batches.start_batch(
        with_start(workflow, [one("z2", 2, 3)]))["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "PASS", batch
    plan, execute = coord.fpga_calls
    assert plan["requirement"]["site_ids"] == [2, 3]
    assert execute == {"kind": "fpga-resolve", "plan_transaction_id": "d" * 32,
                       "asset_set_sha256": SWITCH_SHA}
    activation = batch["resource_activation"]["z2"]
    assert activation["fpga_load"] is True and activation["result"] == "PASS"
    assert [(s["step"], s["result"]) for s in activation["steps"]] == [
        ("FPGA_RESOLVE", "PLANNED"), ("FPGA_SWITCH_SUBMIT", "QUEUED"),
        ("FPGA_RESOLVE", "PASS")]
    assert gateways["z2"].reservation_calls[0] == "acquire"
    assert len(gateways["z2"].posts) == 2


@pytest.mark.parametrize("scenario", ["matched", "different_plan", "changed_after_switch"])
def test_custom_archive_binding_survives_switch_and_reservation(tmp_path, scenario, monkeypatch):
    from .test_bundle_programming_workflow import EXTRA_RESOURCES, custom_fpga_bundle

    batches, workflow, gateways, coordinators = rig(tmp_path)
    coord, gw = coordinators["z2"], gateways["z2"]
    route = bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json")
    raw = image()
    requested, _, _ = custom_fpga_bundle(route, raw)
    other, _, _ = custom_fpga_bundle(route, bytes([raw[0] ^ 1]) + raw[1:])
    assert requested.resource_set_sha256 == other.resource_set_sha256
    assert requested.archive_sha256 != other.archive_sha256

    coord.active_sha = requested.archive_sha256
    monkeypatch.setitem(EXTRA_RESOURCES, requested.resource_set_sha256, requested.resource_set)
    gw.resource_for = lambda _active: requested.resource_set_sha256
    fpga_switch(coord)
    coord.fpga_plan["asset_set_sha256"] = (other.archive_sha256 if scenario == "different_plan"
                                          else requested.archive_sha256)
    if scenario == "changed_after_switch":
        original = coord.start_deployment

        def switch_then_observe_other_active(alias, payload):
            answer = original(alias, payload)
            if "plan_transaction_id" in payload:
                coord.active_sha = other.archive_sha256
            return answer

        coord.start_deployment = switch_then_observe_other_active
    request = with_start(workflow, [one("z2", 2, 3)])
    request.pop("image_base64")
    request.pop("image_filename")
    request["bundle_base64"] = base64.b64encode(requested.archive).decode()
    started = batches.start_batch(request)
    batch = batches.status_batch(started["batch"]["batch_id"])["batch"]

    if scenario == "matched":
        assert batch["outcome"] == "PASS", [(u["status"], u.get("reason")) for u in batch["units"]]
        assert gw.reservation_calls[0] == "acquire" and len(gw.posts) == 2
    else:
        assert all(u["outcome"] == "BLOCKED" for u in batch["units"]), batch
        assert all("FPGA_RESOLUTION_CHANGED" in u["reason"] for u in batch["units"]), batch
        assert not gw.reservation_calls and not gw.posts
    assert len(coord.fpga_calls) == (1 if scenario == "different_plan" else 2)


def test_controller_refuses_an_fpga_plan_for_a_different_active_set(tmp_path):
    _, workflow, gateways, coordinators = rig(tmp_path)
    coord = coordinators["z2"]
    fpga_switch(coord)
    with pytest.raises(_StepFailure) as blocked:
        workflow.resolve_batch_fpga("z2", [2], FULL, step=lambda *_args, **_details: None,
                                    expected_asset_set_sha256="f" * 64)
    assert blocked.value.reason == "FPGA_RESOLUTION_CHANGED"
    assert len(coord.fpga_calls) == 1
    assert not gateways["z2"].posts



def test_a_refused_fpga_resolution_blocks_only_its_ppu(tmp_path):
    batches, workflow, gateways, coordinators = rig(tmp_path, aliases=("z2", "z2b"))
    coord = coordinators["z2"]
    coord.fpga_plan = {"decision": "refuse", "code": "FPGA_NO_QUALIFIED_IMAGE",
                       "asset_set_sha256": None, "image_id": None}
    batch = batches.status_batch(batches.start_batch(
        with_start(workflow, [one("z2", 2), one("z2b", 2)]))["batch"]["batch_id"])["batch"]
    assert units_of(batch) == [("z2", 2, "BLOCKED", "BLOCKED"), ("z2b", 2, "PASS", "FINISHED")]
    assert batch["units"][0]["reason"] == "ADMISSION_FPGA_NO_QUALIFIED_IMAGE"
    assert len(coord.fpga_calls) == 1   # plan only, no execute
    assert gateways["z2"].reservation_calls == [] and gateways["z2"].posts == []
    activation = batch["resource_activation"]["z2"]
    assert activation["result"] == "BLOCKED" and activation["fpga_load"] is False
    assert activation["reason"] == "FPGA_NO_QUALIFIED_IMAGE"


@pytest.mark.parametrize("fault, reason, domain", [
    ({"fpga_switch_raises": True}, "FPGA_SWITCH_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT",
     "TARGET_TRANSACTION_UNKNOWN"),
    ({"fpga_switch_final": "recovery_required"}, "FPGA_SWITCH_STATE_RECOVERY_REQUIRED",
     "TARGET_TRANSACTION_UNKNOWN"),
    ({"fpga_switch_final": "failed"}, "FPGA_SWITCH_FAILED", "TARGET_NOT_READY"),
    ({"fpga_switch_raises": BootstrapRequestRefused("FPGA", "FPGA_RESOLVE_PLAN_EXPIRED")},
     "FPGA_SWITCH_SUBMISSION_REFUSED", "TARGET_NOT_READY"),
])
def test_a_failed_or_unknown_fpga_switch_is_never_resubmitted(tmp_path, fault, reason, domain):
    batches, workflow, gateways, coordinators = rig(tmp_path, aliases=("z2", "z2b"))
    coord = coordinators["z2"]
    fpga_switch(coord, **fault)
    batch = batches.status_batch(batches.start_batch(
        with_start(workflow, [one("z2", 2), one("z2b", 2)]))["batch"]["batch_id"])["batch"]
    assert units_of(batch) == [("z2", 2, "BLOCKED", "BLOCKED"), ("z2b", 2, "PASS", "FINISHED")]
    assert batch["units"][0]["reason"] == f"ADMISSION_{reason}"
    assert batch["units"][0]["failure_domain"] == domain
    executes = [call for call in coord.fpga_calls if "plan_transaction_id" in call]
    assert len(executes) == 1
    assert gateways["z2"].reservation_calls == [] and gateways["z2"].posts == []
    assert batch["resource_activation"]["z2"]["reason"] == reason


def test_an_fpga_switch_needs_a_released_ppu(tmp_path):
    batches, workflow, gateways, coordinators = rig(tmp_path, busy=True)
    fpga_switch(coordinators["z2"])
    batch = batches.status_batch(batches.start_batch(
        with_start(workflow, [one("z2", 2)]))["batch"]["batch_id"])["batch"]
    assert units_of(batch) == [("z2", 2, "BLOCKED", "BLOCKED")]
    assert batch["units"][0]["reason"] == "ADMISSION_PPU_BUSY"
    assert len(coordinators["z2"].fpga_calls) == 1   # plan only, never an execute
    assert gateways["z2"].posts == []


def test_a_mock_batch_never_resolves_an_fpga(tmp_path):
    from plasma_manager.bootstrap import PPU_CLASS_MOCK
    batches, workflow, gateways, coordinators = rig(tmp_path)
    workflow.ppu_class = lambda _alias: PPU_CLASS_MOCK
    workflow.routes_for = lambda *, mock: workflow.routes()
    batch = batches.status_batch(batches.start_batch(
        with_start(workflow, [one("z2", 2)]))["batch"]["batch_id"])["batch"]
    assert batch["ppu_class"] == PPU_CLASS_MOCK and batch["outcome"] == "PASS", batch
    assert "fpga_calls" not in vars(coordinators["z2"])


def test_a_change_repeats_no_field_the_log_already_holds(tmp_path):
    """UEL-01 AC07: SITE.ENDED does not repeat the settled Cycle (its own
    ``cycle_last`` field) and a Batch event repeats no unchanged field
    (BATCH.TIME_SYNC once carried the whole Resource Activation); the folded
    state is still the whole state."""
    from .event_log_fixture import lines
    batches, workflow, _gateways, _ = rig(tmp_path, sites=(2, 3))
    started = batches.start_batch(with_start(workflow, [one("z2", 2, 3)]))
    log = lines(tmp_path / "runs.json")
    settled = [item["data"]["set"] for item in log if item["event"] == "CYCLE.SETTLED"]
    ended = [item["data"]["set"] for item in log if item["event"] == "SITE.ENDED"]
    assert len(settled) == len(ended) == 2
    assert all(change["cycle_last"]["receipt"]["job_id"] for change in settled)
    assert all("last" not in change["cycle"] for change in settled)
    assert all("cycle_last" not in change for change in ended)
    held: dict = {}
    for item in log:
        data = item["data"]
        if data.get("entity") != "batch":
            continue
        for field, value in (data.get("set") or {}).items():
            assert field == "updated_at" or held.get(field, object()) != value, field
        held.update(data.get("new") or {}, **(data.get("set") or {}))
    folded = stored_journal(tmp_path / "batches.json")["batches"][0]
    live = batches._batches[started["batch"]["batch_id"]]
    assert {k: v for k, v in folded.items() if k not in ("units", "updated_at")} == {
        k: v for k, v in live.items() if k not in ("units", "updated_at")}
    assert [unit["cycle"]["last"] for unit in folded["units"]] == [
        unit["cycle"]["last"] for unit in live["units"]]
