"""Host-only: machine credentials of the Manager programming API (AF-01).

The real ASGI entry, ``BundleProgrammingWorkflow`` and
``ProgrammingBatchCoordinator``; only the PPU is a fake. Nothing here is a
device result.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
import yaml
from fastapi.testclient import TestClient

from plasma_manager import asgi, machine_auth, production_log, programming
from plasma_manager.bootstrap_server import BootstrapManagerRequest
from plasma_manager.config import ManagerConfig, ManagerConfigError, load_manager_config
from plasma_manager.machine_auth import MachineCredentials
from plasma_manager.programming import VOID_TOKEN
from plasma_manager.programming_batch import ProgrammingBatchCoordinator
from plasma_manager.server import PlasmaManagerHandler, PlasmaManagerHTTPServer

from .event_log_fixture import lines
from .test_bundle_programming_workflow import ALIAS, image, make, ops_body
from .test_programming_start_reconciliation import batch_rig

STARTS, BATCHES = "/api/programming/starts", "/api/programming/batches"
ORDERS = "/api/programming/work-orders"
SCOPE = {"sites": {ALIAS: [2]}, "actions": ["observe", "stop", "submit"],
         "operations": ["erase", "program", "verify"]}


class Rig:
    def __init__(self, tmp_path, **kw):
        self.path = tmp_path
        self.batches, self.workflow, self.gateway = batch_rig(tmp_path, **kw)
        self.store = MachineCredentials(tmp_path / "registry.json")
        self.fleet = {"ok": True, "ppus": []}
        rig = self

        class RequestType(BootstrapManagerRequest):
            machine_credentials = self.store

            def _batches(self):
                return rig.batches

            def _programming(self):
                return rig.workflow

            def _poller(self):
                return SimpleNamespace(snapshot=lambda: rig.fleet)

            def _classified_fleet(self, snapshot):
                return snapshot

        self.client = TestClient(asgi.create_app(RequestType), client=("127.0.0.1", 1))

    def issue(self, name, days=1, **scope):
        file = self.path / f"{name}-{len(list(self.path.glob('*.token')))}.token"
        self.store.issue(name, days, file, {**SCOPE, **scope})
        return bearer(file)

    def start(self, headers=None):
        reply = self.client.post(STARTS, json={"kind": "batch"}, headers=headers)
        assert reply.status_code == 200, reply.text
        return reply.json()["start"]["start_id"]

    def submit(self, headers=None, start_id=None, **changes):
        body = {key: value for key, value in ops_body(["erase", "program", "verify"]).items() if key != "site_id"}
        return self.client.post(BATCHES, headers=headers, json={
            **body, "targets": [{"ppu_alias": ALIAS, "site_ids": [2]}],
            "start_id": start_id or self.start(headers), **changes})


def bearer(file: Path) -> dict[str, str]:
    return {"Authorization": "Bearer " + file.read_text().strip()}


def code(reply):
    return reply.status_code, reply.json()["error"]["code"]


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


# ----------------------------------------------------------------- authentication

def test_a_machine_programs_reads_and_finds_its_own_batch(rig):
    a = rig.issue("mes-a")
    start = rig.start(a)
    reply = rig.submit(a, start)
    assert reply.status_code == 202, reply.text
    batch = rig.client.get(f"{BATCHES}/{reply.json()['batch']['batch_id']}", headers=a).json()["batch"]
    assert (batch["outcome"], batch["submitted_by"]) == ("PASS", "machine:mes-a")
    rig.workflow.flush_log()
    kept = [production_log.kept_data(line["event"], line["data"]) for line in lines(rig.path)]
    assert [k["batch"]["submitted_by"] for k in kept if "batch" in k] == ["machine:mes-a"]
    assert {k["record"]["submitted_by"] for k in kept if "record" in k} == {"machine:mes-a"}
    view = rig.client.get(f"{STARTS}/{start}", headers=a).json()["reconciliation"]
    assert (view["state"], view["outcome"]) == ("TERMINAL_CONFIRMED", "PASS")
    assert len(rig.gateway.posts) == 1
    assert code(rig.submit(a, start)) == (409, "programming_start_not_startable")  # replay
    assert len(rig.gateway.posts) == 1


@pytest.mark.parametrize("value", [
    "", "Bearer", "Bearer x", "Basic dTpw", "Bearer plasma_mc_mes-a", "Bearer plasma_mc_mes-a.short",
    "Bearer plasma_mc_nobody." + "A" * 43, "Bearer plasma_mc_mes-a." + "A" * 43,
    "bearer {good}", " {good}x", "{good} ", "{good}, {good}", "{raw}"])
def test_an_invalid_credential_is_refused_and_never_becomes_the_owner(rig, value):
    good = rig.issue("mes-a")["Authorization"]
    value = value.format(good=good, raw=good.removeprefix("Bearer "))
    app = rig.client.app
    # Straight to ASGI: an HTTP client would trim the value.
    for method, path in (("POST", STARTS), ("GET", "/api/fleet"), ("GET", "/api/registry"),
                         ("GET", "/api/health/live"), ("POST", "/api/mock-fleet/start")):
        assert raw(app, method, path, [value]) == 401
    assert rig.workflow._starts == {}


def raw(app, method, path, authorization):
    """The status of one request with these exact header values."""
    import asyncio
    sent = []

    async def receive():
        return {"type": "http.request", "body": b'{"kind": "batch"}', "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
             "path": path, "raw_path": path.encode(), "query_string": b"", "scheme": "http",
             "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 1), "root_path": "",
             "headers": [(b"content-length", b"17")] + [
                 (b"authorization", value.encode()) for value in authorization]}
    asyncio.run(app(scope, receive, send))
    return sent[0]["status"]


def test_two_authorization_headers_are_refused(rig):
    good = rig.issue("mes-a")["Authorization"]
    assert raw(rig.client.app, "POST", STARTS, [good]) == 200
    assert raw(rig.client.app, "POST", STARTS, [good, good]) == 401


def test_expiry_revocation_and_renewal_apply_to_the_next_request(rig, monkeypatch):
    a = rig.issue("mes-a")
    start = rig.start(a)
    now = machine_auth.time.time()
    with monkeypatch.context() as patch:
        patch.setattr(machine_auth.time, "time", lambda: now + 86400 + 1)
        assert code(rig.submit(a, start)) == (401, "machine_credential_refused")
    rig.store.issue("mes-a", 1, rig.path / "renewed")
    renewed = bearer(rig.path / "renewed")
    assert code(rig.client.get("/api/programming/history", headers=a))[0] == 401
    # Same identity, new secret: it still owns its start.
    assert rig.client.get(f"{STARTS}/{start}", headers=renewed).json()[
        "reconciliation"]["state"] == "ACCEPTANCE_PENDING"
    rig.store.revoke("mes-a")
    assert code(rig.submit(renewed, start)) == (401, "machine_credential_refused")
    for scope in (None, SCOPE):  # a revoked ID is never used again
        with pytest.raises(ValueError):
            rig.store.issue("mes-a", 1, rig.path / "again", scope)
    assert rig.gateway.posts == []


def test_revocation_does_not_touch_an_accepted_batch(tmp_path):
    held = []
    rig = Rig(tmp_path, spawn_batch=held.append)
    batch_id = rig.submit(rig.issue("mes-a")).json()["batch"]["batch_id"]
    rig.store.revoke("mes-a")
    held.pop()()
    batch = rig.client.get(f"{BATCHES}/{batch_id}").json()["batch"]
    assert (batch["outcome"], batch["stop_requested"]) == ("PASS", False)


@pytest.mark.parametrize("damage", [
    lambda path: path.write_text("{"), lambda path: path.unlink(),
    lambda path: path.write_text(path.read_text().replace("submit", "admin")),
    lambda path: path.write_text(path.read_text().replace(".v1", ".v2")),
    pytest.param(lambda path: path.chmod(0o644), marks=pytest.mark.skipif(os.name == "nt", reason="DACL")),
])
def test_a_damaged_file_refuses_machines_and_leaves_the_owner(rig, damage):
    a = rig.issue("mes-a")
    rig.start(a)
    damage(rig.store.path)
    assert code(rig.client.post(STARTS, json={"kind": "batch"}, headers=a))[0] == 401
    rig.start()


def test_without_a_state_directory_no_machine_is_let_in(rig):
    a = rig.issue("mes-a")
    rig.store.path = None
    assert code(rig.client.get("/api/fleet", headers=a))[0] == 401


# ------------------------------------------------------------------ authorization

@pytest.mark.parametrize("changes", [
    {"targets": [{"ppu_alias": ALIAS, "site_ids": [3]}]},
    {"targets": [{"ppu_alias": ALIAS, "site_ids": [2, 3]}]},
    {"targets": [{"ppu_alias": "other-ppu", "site_ids": [2]}]},
    {"targets": [{"ppu_alias": ALIAS, "site_ids": [2]}, {"ppu_alias": "other-ppu", "site_ids": [2]}]},
])
def test_one_target_out_of_scope_refuses_the_whole_batch(rig, changes):
    a = rig.issue("mes-a")
    start = rig.start(a)
    assert code(rig.submit(a, start, **changes)) == (403, "machine_scope_denied")
    assert rig.gateway.posts == [] and rig.batches._batches == {}
    assert rig.submit(a, start).status_code == 202  # the start was not used


def test_an_operation_out_of_scope_is_refused(rig):
    a = rig.issue("mes-a", operations=["verify"])
    start = rig.start(a)
    assert code(rig.submit(a, start)) == (403, "machine_scope_denied")
    read = {"icpn": ops_body(["erase", "program", "verify"])["icpn"], "operation": "read", "address": 0x08000000, "length": 1024,
            "targets": [{"ppu_alias": ALIAS, "site_ids": [2]}], "start_id": start}
    assert code(rig.client.post(BATCHES, json=read, headers=a)) == (403, "machine_scope_denied")
    for bad in ("verify", None, [None], {"verify": 1}):
        assert code(rig.submit(a, start, operations=bad)) == (403, "machine_scope_denied")
    assert rig.gateway.posts == []


def test_each_action_is_needed(rig):
    batch_id = rig.submit(rig.issue("mes-a")).json()["batch"]["batch_id"]
    needs = {"observe": [("GET", "/api/programming/history?date=2026-12-27"), ("GET", f"{BATCHES}/{batch_id}"),
                         ("GET", f"{BATCHES}/{batch_id}/cycles"), ("GET", "/api/fleet")],
             "submit": [("POST", STARTS), ("POST", BATCHES), ("POST", f"{STARTS}/{'a' * 32}/void")],
             "stop": [("POST", f"{BATCHES}/{batch_id}/stop")]}
    for action in needs:
        only = rig.issue(f"only-{action}", actions=[action])
        for other, routes in needs.items():
            for method, path in routes:
                reply = rig.client.request(method, path, headers=only, json={} if method == "POST" else None)
                denied = reply.status_code == 403 and code(reply)[1] == "machine_action_denied"
                assert denied is (other != action), (action, method, path, reply.text)


def test_a_machine_reaches_nothing_but_the_listed_routes(rig, monkeypatch):
    """Every documented route and every other family, refused before its handler."""
    everything = rig.issue("all", operations=list(machine_auth.OPERATIONS))
    allowed = {("GET", "/api/fleet"), ("GET", "/api/devices/search"), ("GET", "/api/programming/history"),
               ("POST", BATCHES), ("GET", BATCHES + "/{batch_id}"), ("GET", BATCHES + "/{batch_id}/cycles"),
               ("POST", BATCHES + "/{batch_id}/stop"), ("POST", STARTS), ("GET", STARTS + "/{start_id}"),
               ("POST", STARTS + "/{start_id}/void"), ("GET", ORDERS), ("POST", ORDERS),
               ("GET", ORDERS + "/{work_order_id}"), ("POST", ORDERS + "/{work_order_id}/close"),
               ("POST", ORDERS + "/{work_order_id}/handler-events")}
    documented = {(method, path) for path, method, _ in asgi._DOCUMENTED_ROUTES + asgi._PROGRAMMING_ROUTES}
    assert allowed <= documented
    boot = f"/api/registry/{ALIAS}/bootstrap"
    others = {(method, path) for method in ("GET", "POST", "PUT", "PATCH", "DELETE") for path in (
        "/api/registry", f"/api/registry/{ALIAS}", f"/api/registry/{ALIAS}/network-commissioning",
        boot, boot + "/recovery", boot + "/uploads", boot + "/programming/routes",
        boot + f"/programming/runs/{'a' * 32}", boot + f"/programming/runs/{'a' * 32}/output",
        boot + f"/programming/runs/{'a' * 32}/acknowledge", f"/api/ppus/{ALIAS}/gateway/api/status",
        "/api/catalog/management/local", "/api/ppus", "/unknown", STARTS + "/", BATCHES + "//",
        "/api/programming/%62atches", "/api/fleet/",
        ORDERS + "/", ORDERS + "/WO-1/", ORDERS + "/WO-1/close/", ORDERS + "/WO-1/site-cleared", ORDERS + "/a%2Fb")}
    reached = []
    for name in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        monkeypatch.setattr(BootstrapManagerRequest, "do_" + name,
                            lambda self: (reached.append(self.path), self._json(200, {"ok": True})))
    for method, path in sorted((documented - allowed) | others):
        reply = rig.client.request(method, re.sub(r"\{\w+\}", "a" * 32, path), headers=everything)
        assert code(reply) == (403, "machine_action_denied"), (method, path)
    assert reached == []


def test_a_ppu_authorization_still_reaches_the_ppu_routes_only(rig, monkeypatch):
    seen = []
    monkeypatch.setattr(BootstrapManagerRequest, "do_GET", lambda self: (
        seen.append((self.path, self.caller)), self._json(200, {"ok": True})))
    for path in (f"/api/ppus/{ALIAS}/gateway/api/status", f"/api/registry/{ALIAS}/network-commissioning"):
        assert rig.client.get(path, headers={"Authorization": "Bearer ppu"}).status_code == 200
        assert code(rig.client.get(path, headers={"Authorization": "Bearer plasma_mc_x.y"}))[0] == 401
    assert [caller for _, caller in seen] == [None, None]


def test_no_machine_continue_or_unknown_acknowledgement_and_no_forged_actor(rig):
    a = rig.issue("mes-a")
    batch_id = rig.submit(a).json()["batch"]["batch_id"]
    body = {"ppu_alias": ALIAS, "site_id": 2, "continue_seq": 1}
    assert code(rig.client.post(f"{BATCHES}/{batch_id}/continue", json=body, headers=a)) == (
        403, "machine_action_denied")
    # Nor can a local caller write a machine's name into the record.
    assert code(rig.client.post(f"{BATCHES}/{batch_id}/continue",
                                json={**body, "actor": "machine:mes-a"})) == (400, "invalid_request")
    for field in ("actor", "submitted_by"):
        assert code(rig.submit(a, **{field: "machine:mes-b"})) == (400, "invalid_request")


# ---------------------------------------------------------------------- isolation

def test_another_client_cannot_see_use_stop_or_void(tmp_path):
    held = []
    rig = Rig(tmp_path, spawn_batch=held.append)
    a, b = rig.issue("mes-a"), rig.issue("mes-b")
    start, owner_start = rig.start(a), rig.start()
    unknown = rig.client.get(f"{STARTS}/{'0' * 32}", headers=b).json()["reconciliation"]
    for foreign in (start, owner_start):
        assert code(rig.submit(b, foreign)) == (409, "programming_start_not_startable")
        assert code(rig.client.post(f"{STARTS}/{foreign}/void", json={"void": VOID_TOKEN}, headers=b)) == (
            404, "programming_start_not_found")
        # Exactly the answer for an ID that was never recorded.
        view = rig.client.get(f"{STARTS}/{foreign}", headers=b).json()["reconciliation"]
        assert view == {**unknown, "start_id": foreign} and view["state"] == "OUTCOME_UNKNOWN"
    batch_id = rig.submit(a, start).json()["batch"]["batch_id"]
    missing = code(rig.client.get(f"{BATCHES}/{'0' * 32}", headers=b))
    for method, path in (("GET", ""), ("GET", "?view=observation"), ("GET", "/cycles"), ("POST", "/stop")):
        reply = rig.client.request(method, f"{BATCHES}/{batch_id}{path}", headers=b,
                                   json={"stop": "STOP_QUEUING"} if method == "POST" else None)
        assert code(reply) == missing == (404, "programming_batch_not_found")
    assert rig.batches._batches[batch_id]["stop_requested"] is False
    assert "batch" in rig.client.get(f"{BATCHES}/{batch_id}").json()  # the Owner sees it
    held.pop()()
    day = rig.batches._batches[batch_id]["finished_at"][:10]
    history = lambda headers=None: rig.client.get(  # noqa: E731
        f"/api/programming/history?date={day}", headers=headers).json()
    assert [r["batch_id"] for r in history(a)["records"]] == [batch_id]
    assert (history(b)["records"], history(b)["total"]) == ([], 0)
    assert len(history()["records"]) == 1


def test_history_outlives_the_batch_document_and_a_restart(rig):
    a, b = rig.issue("mes-a"), rig.issue("mes-b")
    start = rig.start(a)
    batch_id = rig.submit(a, start).json()["batch"]["batch_id"]
    rig.workflow.flush_log()
    rig.workflow.production_log.close()
    again, _c, _g = make(rig.path, coordinator=rig.workflow.coordinator, gateway=rig.gateway)
    rig.workflow = again
    rig.batches = ProgrammingBatchCoordinator(again, journal_path=rig.path / "batches.json",
                                              spawn=lambda target: target())
    for headers, seen in ((a, 1), (None, 1), (b, 0)):
        cycles = rig.client.get(f"{BATCHES}/{batch_id}/cycles", headers=headers)
        assert (len(cycles.json()["records"]) if seen else cycles.status_code) == (1 if seen else 404)
        state = rig.client.get(f"{STARTS}/{start}", headers=headers).json()["reconciliation"]["state"]
        assert state == ("TERMINAL_CONFIRMED" if seen else "OUTCOME_UNKNOWN")
    assert len(rig.gateway.posts) == 1


def test_owner_records_and_log_lines_carry_no_new_field(rig):
    assert rig.submit().json()["batch"].get("submitted_by") is None
    assert "submitted_by" not in json.dumps(lines(rig.path))


# ----------------------------------------------------------------- start capacity

def test_no_client_can_push_out_or_starve_another(rig):
    first = rig.start()
    machines = [rig.issue(f"m{i}") for i in range(4)]
    mine = [rig.start(machines[0]) for _ in range(programming.MAX_PENDING_STARTS_PER_MACHINE)]
    assert code(rig.client.post(STARTS, json={"kind": "batch"}, headers=machines[0])) == (
        429, "programming_start_capacity")  # its own limit; there is room for others
    for headers in machines[1:3]:
        for _ in range(programming.MAX_PENDING_STARTS_PER_MACHINE):
            rig.start(headers)
    for headers in machines:  # the limit of all machines together
        assert code(rig.client.post(STARTS, json={"kind": "batch"}, headers=headers)) == (
            429, "programming_start_capacity")
    for _ in range(3):
        rig.start()
    assert code(rig.client.post(STARTS, json={"kind": "batch"})) == (429, "programming_start_capacity")
    assert len(rig.workflow._pending_batch_starts) == programming.MAX_PENDING_BATCH_STARTS
    assert rig.submit(None, first).status_code == 202          # the oldest one still works
    assert rig.submit(machines[0], mine[0]).status_code == 202
    rig.client.post(f"{STARTS}/{mine[1]}/void", json={"void": VOID_TOKEN}, headers=machines[0])
    rig.start(machines[0])


def test_an_expired_start_gives_its_place_back(rig):
    clock = [1000.0]
    rig.workflow.monotonic = lambda: clock[0]
    for _ in range(programming.MAX_PENDING_BATCH_STARTS):
        rig.start()
    clock[0] += programming.PLAN_TTL_S + 1
    rig.start()


def test_capacity_holds_under_concurrent_requests(rig):
    machines = [rig.issue(f"m{i}") for i in range(4)] + [None]
    barrier = threading.Barrier(20)

    def ask(i):
        barrier.wait()
        return rig.client.post(STARTS, json={"kind": "batch"}, headers=machines[i % 5]).status_code

    with ThreadPoolExecutor(20) as pool:
        answers = list(pool.map(ask, range(20)))
    assert set(answers) <= {200, 429} and answers.count(200) == len(rig.workflow._pending_batch_starts) <= 16
    owners = [rig.workflow._starts[key].get("submitted_by") for key in rig.workflow._pending_batch_starts]
    assert owners.count(None) == 4 and max(owners.count(o) for o in owners) <= 4


def test_voided_starts_never_push_out_a_usable_or_settled_one(rig):
    a = rig.issue("mes-a")
    pending, used = rig.start(), rig.start()
    assert rig.submit(None, used).status_code == 202
    for _ in range(programming.MAX_STARTS_RETAINED + 5):
        rig.workflow.void_start(rig.start(a), {"void": VOID_TOKEN})
    assert len(rig.workflow._starts) <= programming.MAX_STARTS_RETAINED
    assert {pending, used} <= set(rig.workflow._starts)
    states = [rig.client.get(f"{STARTS}/{s}").json()["reconciliation"]["state"] for s in (pending, used)]
    assert states == ["ACCEPTANCE_PENDING", "TERMINAL_CONFIRMED"]


def test_settled_starts_never_push_out_a_usable_one(rig, monkeypatch):
    monkeypatch.setattr(programming, "MAX_STARTS_RETAINED", 3)
    a = rig.issue("mes-a")
    pending = rig.start(a)
    for _ in range(4):
        assert rig.submit().status_code == 202
    assert pending in rig.workflow._starts and len(rig.workflow._starts) == 3
    assert rig.submit(a, pending).status_code == 202  # still known as this machine's


# ------------------------------------------------------------------- other rules

def test_a_browser_cannot_write_directly(rig):
    for origin in ("https://evil.example", "null", "http://127.0.0.1:18190"):
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            assert code(rig.client.request(method, STARTS, headers={"Origin": origin})) == (
                403, "browser_write_refused")
    assert rig.workflow._starts == {}
    assert rig.client.get("/api/health/live", headers={"Origin": "null"}).status_code == 200


def test_the_fleet_shows_only_the_scope(rig):
    fleet = {"ok": True, "observed_at": "t", "summary": {"configured_ppus": 2}, "facilities": ["f"], "ppus": [
        {"alias": alias, "endpoint": "http://10.0.0.1:18080", "execution_ready": True,
         "errors": ["http://10.0.0.1:18080 failed"], "ppu": {"ppu_id": "p", "execution": {"owner_id": "x"}},
         "sites": [{"site_id": n, "state": "idle", "enabled": True, "current_job_id": "j"} for n in (1, 2)]}
        for alias in (ALIAS, "other-ppu")]}
    rig.fleet = fleet
    seen = rig.client.get("/api/fleet", headers=rig.issue("mes-a")).json()
    assert [(p["alias"], [s["site_id"] for s in p["sites"]]) for p in seen["ppus"]] == [(ALIAS, [2])]
    assert seen["degraded"] is True and seen["ppus"][0]["errors"] == ["PPU_NOT_READY"]
    assert not {"10.0.0.1", "other-ppu", "owner_id", "current_job_id"} & set(
        re.findall(r"10\.0\.0\.1|other-ppu|owner_id|current_job_id", json.dumps(seen)))
    assert rig.client.get("/api/fleet").json() == fleet


# ------------------------------------------------------------------ loopback only

@pytest.mark.parametrize("host", ["0.0.0.0", "::", "*", "192.168.2.10", "10.0.0.1", "169.254.1.1", "fe80::1",
                                  "2001:db8::1", "::ffff:0.0.0.0", "manager.example", "127.0.0.1.example",
                                  "127.1", "0", "localhost.localdomain", " ", None, 2130706433])
def test_no_other_bind_address_is_accepted(tmp_path, host):
    path = tmp_path / "manager.yaml"
    path.write_text(yaml.safe_dump({"manager": {"host": host}}))
    with pytest.raises(ManagerConfigError):
        load_manager_config(path)
    with pytest.raises(ManagerConfigError):  # nor when built in code
        ManagerConfig(host=host)
    with pytest.raises(ManagerConfigError):  # the service never opens a port
        asgi.main(["--config", str(path)])


@pytest.mark.parametrize("host, bound", [
    ("127.0.0.1", "127.0.0.1"), ("localhost", "127.0.0.1"), ("::1", "::1"), ("127.0.0.2", "127.0.0.2")])
def test_each_loopback_bind_still_works(tmp_path, host, bound):
    path = tmp_path / "manager.yaml"
    path.write_text(yaml.safe_dump({"manager": {"host": host}}))
    assert load_manager_config(path).host == bound


def test_the_test_only_socket_adapter_binds_to_loopback_only():
    with pytest.raises(ValueError, match="loopback only"):
        PlasmaManagerHTTPServer(("0.0.0.0", 0), PlasmaManagerHandler)


@pytest.mark.parametrize("peer", [("192.168.2.99", 5), ("10.0.0.1", 5), ("0.0.0.0", 5), ("fe80::1", 5),
                                  ("2001:db8::1", 5), ("testclient", 5), ("localhost", 5), ("", 0), None])
def test_a_caller_on_another_host_is_never_the_owner(rig, peer):
    machine = rig.issue("mes-a")
    reached = []
    for name in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        setattr(rig.client.app.state.request_type, "do_" + name, lambda self: reached.append(self.path))
    remote = TestClient(rig.client.app, client=peer)
    claims = {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1", "Forwarded": "for=127.0.0.1",
              "Host": "127.0.0.1:18180"}
    routes = [("GET", path) for path in ("/", "/docs", "/openapi.json", "/api/events", "/api/health/live",
                                         "/api/fleet", "/api/registry", "/unknown")] + [
        ("POST", STARTS), ("POST", BATCHES), ("POST", "/api/mock-fleet/start"), ("PATCH", f"/api/registry/{ALIAS}"),
        ("DELETE", f"/api/registry/{ALIAS}"), ("POST", f"/api/ppus/{ALIAS}/gateway/api/jobs")]
    for headers in (claims, {**claims, **machine}, {**claims, "Authorization": "Bearer x"}):
        for method, path in routes:
            assert code(remote.request(method, path, headers=headers)) == (403, "loopback_required"), path
    assert reached == [] and rig.workflow._starts == {}


def own_address():
    """This host's address towards the network; nothing is sent."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
            return probe.getsockname()[0]
        except OSError:
            return "127.0.0.1"


@pytest.mark.skipif(own_address().startswith("127."), reason="this host has only loopback")
def test_even_a_wrongly_bound_server_refuses_the_network(rig):
    """Real sockets: the application on a wildcard bind, past the configuration."""
    server = uvicorn.Server(uvicorn.Config(rig.client.app, host="0.0.0.0", port=0, lifespan="off",
                                           proxy_headers=False, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        while not server.started:
            assert thread.is_alive()
            time.sleep(.01)
        port = server.servers[0].sockets[0].getsockname()[1]

        def post(host):
            connection = http.client.HTTPConnection(host, port, timeout=10)
            connection.request("POST", STARTS, body='{"kind": "batch"}')
            return connection.getresponse().status

        assert post(own_address()) == 403 and rig.workflow._starts == {}
        assert post("127.0.0.1") == 200
    finally:
        server.should_exit = True
        thread.join(10)


# ------------------------------------------------------------------ administration

def test_administration_and_no_secret_outside_the_token_file(rig, capfd):
    config = rig.path / "manager.yaml"
    config.write_text(yaml.safe_dump({"manager": {"registry_state_path": str(rig.path / "registry.json")}}))
    run = lambda *args: machine_auth.main(["--config", str(config), *args])  # noqa: E731
    file = rig.path / "cli"
    issue = ("issue", "cell-1", "--site", f"{ALIAS}:2", "--action", "submit", "--action", "observe",
             "--operation", "erase", "--operation", "program", "--operation", "verify", "--token-file")
    assert run(*issue, str(file)) == 0
    if os.name != "nt":
        assert file.stat().st_mode & 0o777 == rig.store.path.stat().st_mode & 0o777 == 0o600
    a = bearer(file)
    assert rig.submit(a).status_code == 202
    assert run(*issue, str(rig.path / "x")) == 1             # the ID is taken
    assert run("renew", "cell-1", "--token-file", str(file)) == 1  # never overwrites a file
    assert run("renew", "cell-1", "--days", "366", "--token-file", str(rig.path / "x")) == 1
    assert run("renew", "nobody", "--token-file", str(rig.path / "x")) == 1
    assert run("revoke", "nobody") == 1
    assert rig.submit(a).status_code == 202                  # none of these changed it
    assert run("revoke", "cell-1") == 0 and run("list") == 0
    assert code(rig.client.get("/api/fleet", headers=a))[0] == 401
    rig.workflow.flush_log()
    secret = a["Authorization"].split(".")[1]
    out, err = capfd.readouterr()
    assert "REVOKED" in out and secret not in out + err
    for path in rig.path.rglob("*"):
        if path.is_file() and path != file:
            assert secret.encode() not in path.read_bytes(), path


@pytest.mark.skipif(os.name == "nt", reason="POSIX lock")
def test_two_administrators_cannot_lose_a_revocation(rig):
    rig.issue("mes-a")
    with rig.store._edit():
        with pytest.raises(OSError):
            rig.store.revoke("mes-a")
