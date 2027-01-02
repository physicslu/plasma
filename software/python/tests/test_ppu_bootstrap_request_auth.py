"""LOM-P2A-1: PPU Bootstrap mutual request authentication (Host-only).

Real Bootstrap HTTP service on 127.0.0.1 and the real Manager
``BootstrapHttpClient``; no SSH, Z2, FPGA, DUT or external network. Proves the
paired credential never crosses the wire, a spoofed endpoint cannot obtain or
fake the proof, and replayed/tampered/wrong-device/legacy-Bearer requests fail
closed before any side effect.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import re
import sys
import threading
import time
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from plasma_manager import bootstrap_request_auth as manager_auth
from plasma_manager.bootstrap import (
    MANAGED_BOOTSTRAP_PATH_PREFIX,
    MANAGED_BOOTSTRAP_TRANSPORT,
    MANAGED_BOOTSTRAP_TRANSPORT_ENV,
    BootstrapCredentialError,
    BootstrapCredentialStore,
    ControllerReplacedError,
    BootstrapHttpClient,
    BootstrapManagerError,
)
from plasma_manager.config import PPURegistryEntry
from plasma_manager.registry import PPURegistryStore
from plasma_manager.verified_bootstrap import VerifiedManagerBootstrapCoordinator

from .ppu_controller_fixture import clear_controller, seed_controller
from .ppu_control_plane_fixture import control_plane_or_script, staged_control_plane
from . import ppu_operation_state

ROOT = Path(__file__).resolve().parents[3]


def _load(name: str, file_name: str):
    spec = importlib.util.spec_from_file_location(name, control_plane_or_script(file_name))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


auth = _load("ppu_request_auth_p2a1", "ppu_bootstrap_request_auth.py")
bootstrap = _load("ppu_request_auth_p2a1_base", "ppu-bootstrap.py")
service = _load("ppu_request_auth_p2a1_service", "ppu-bootstrap-service.py")
TOKEN = "t" * 40
WRONG = "w" * 40
DEVICE = "ppu-device-0123456789abcdef01234567"
OTHER_DEVICE = "ppu-device-fedcba9876543210"
NONCE = "1" * 32
CNONCE = "2" * 32


# --- protocol / cross-implementation ----------------------------------------

def test_manager_and_ppu_produce_byte_identical_request_proofs():
    for method, path, body in (("GET", "/v1/status", None),
                               ("POST", "/v1/uploads", b'{"size":1}'),
                               ("POST", "/v1/deployments", b"{}")):
        ppu_header, ppu_ctx = auth.sign_request(credential=TOKEN, method=method, path=path,
                                                body=body, device_id=DEVICE, nonce=NONCE,
                                                cnonce=CNONCE)
        mgr_header, mgr_ctx = manager_auth.sign_request(credential=TOKEN, method=method,
                                                        path=path, body=body, device_id=DEVICE,
                                                        nonce=NONCE, cnonce=CNONCE)
        assert ppu_header == mgr_header
        assert ppu_ctx.mac == mgr_ctx.mac
        assert TOKEN not in ppu_header
        assert ppu_header.startswith("PLASMA-PPU-HMAC-V1 device_id=" + DEVICE)
    assert manager_auth.SCHEMA == auth.SCHEMA
    assert manager_auth.RESPONSE_HEADER == auth.RESPONSE_HEADER
    assert manager_auth.CHALLENGE_PATH == auth.CHALLENGE_PATH


def test_ppu_response_proof_is_bound_to_request_status_body_and_credential():
    _header, ppu_ctx = auth.sign_request(credential=TOKEN, method="POST", path="/v1/uploads",
                                         body=b"{}", device_id=DEVICE, nonce=NONCE, cnonce=CNONCE)
    _header, mgr_ctx = manager_auth.sign_request(credential=TOKEN, method="POST",
                                                 path="/v1/uploads", body=b"{}",
                                                 device_id=DEVICE, nonce=NONCE, cnonce=CNONCE)
    proof = auth.sign_response(credential=TOKEN, context=ppu_ctx, status=201, body=b'{"ok":true}')
    manager_auth.verify_response(credential=TOKEN, context=mgr_ctx, status=201,
                                 body=b'{"ok":true}', header=proof)
    _h, other_ctx = manager_auth.sign_request(credential=TOKEN, method="POST",
                                              path="/v1/uploads", body=b"{}", device_id=DEVICE,
                                              nonce="3" * 32, cnonce=CNONCE)
    for kwargs in ({"status": 200}, {"body": b'{"ok":false}'}, {"credential": WRONG},
                   {"context": other_ctx}, {"header": None}, {"header": "v1 mac=" + "0" * 64},
                   {"header": proof.upper()}):
        values = {"credential": TOKEN, "context": mgr_ctx, "status": 201,
                  "body": b'{"ok":true}', "header": proof, **kwargs}
        with pytest.raises(manager_auth.BootstrapRequestAuthError):
            manager_auth.verify_response(**values)


def test_nonces_are_single_use_expiring_and_bounded():
    now = [100.0]
    registry = auth.NonceRegistry(ttl_s=60, capacity=3, clock=lambda: now[0])
    first = registry.issue()
    assert registry.consume(first) is True
    assert registry.consume(first) is False  # replay
    expired = registry.issue()
    now[0] += 60
    assert registry.consume(expired) is False
    issued = [registry.issue() for _ in range(4)]
    assert registry.consume(issued[0]) is False  # evicted, never authenticates
    assert all(registry.consume(nonce) for nonce in issued[1:])


@pytest.mark.parametrize("header", [
    None, "", "Bearer " + TOKEN,
    "PLASMA-PPU-HMAC-V1 device_id=%s,nonce=%s,cnonce=%s,mac=%s" % (DEVICE, NONCE, CNONCE, "0" * 63),
    "PLASMA-PPU-HMAC-V1 device_id=%s,nonce=%s,cnonce=%s,mac=%s " % (DEVICE, NONCE, CNONCE, "0" * 64),
])
def test_malformed_or_legacy_headers_are_rejected_before_body(header):
    registry = auth.NonceRegistry()
    with pytest.raises(auth.RequestAuthError):
        auth.admit_request_header(header=header, device_id=DEVICE, nonces=registry)


def test_wrong_device_consumes_nonce_and_rejects():
    registry = auth.NonceRegistry()
    nonce = registry.issue()
    header, _ctx = auth.sign_request(credential=TOKEN, method="GET", path="/v1/status",
                                     body=None, device_id=OTHER_DEVICE, nonce=nonce)
    with pytest.raises(auth.RequestAuthError, match="not for this device"):
        auth.admit_request_header(header=header, device_id=DEVICE, nonces=registry)
    assert registry.consume(nonce) is False


# --- real Bootstrap service ---------------------------------------------------

@pytest.fixture
def ppu(tmp_path: Path):
    machine_id = tmp_path / "machine-id"
    machine_id.write_text("0123456789abcdef0123456789abcdef\n", encoding="utf-8")
    paths = service.ServicePaths(
        product_root=tmp_path / "product", state_root=tmp_path / "state",
        machine_id_path=machine_id,
        bootstrap_script=staged_control_plane() / "ppu-bootstrap.py",
        kit_tool=staged_control_plane() / "ppu-bootstrap-kit.py",
    )
    seed_controller(paths.state_root, TOKEN)
    ppu_operation_state.publish(paths)
    server = service.BootstrapHTTPServer(("127.0.0.1", 0), paths=paths, base_module=bootstrap)
    ppu_operation_state.idle(server)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, paths
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _http(port: int, method: str, path: str, *, body: bytes | None = None,
          headers: dict[str, str] | None = None):
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body=body, headers={
            "Accept": "application/json", "Content-Type": "application/json", **(headers or {})})
        response = connection.getresponse()
        return response.status, response.read(), dict(response.getheaders())
    finally:
        connection.close()


def _challenge(port: int) -> dict:
    status, raw, _headers = _http(port, "GET", "/v1/auth/challenge")
    assert status == 200
    return json.loads(raw)


UPLOAD = json.dumps({"size": 4, "sha256": "0" * 64}).encode()


def _signed(port: int, method: str, path: str, body: bytes | None, *, credential=TOKEN,
            device_id=None, send_path=None, send_body=None):
    challenge = _challenge(port)
    header, context = auth.sign_request(credential=credential, method=method, path=path,
                                        body=body, device_id=device_id or challenge["device_id"],
                                        nonce=challenge["nonce"])
    status, raw, headers = _http(port, method, send_path or path,
                                 body=send_body if send_body is not None else body,
                                 headers={"Authorization": header})
    return status, raw, headers, header, context


def _uploads(paths) -> list[Path]:
    # One upload = one record (+ its .part payload).
    return sorted(paths.uploads_root.glob("*.part")) if paths.uploads_root.exists() else []


def test_challenge_names_this_device_and_status_reports_scheme(ppu):
    server, _paths = ppu
    challenge = _challenge(server.server_port)
    assert challenge["schema"] == auth.SCHEMA and challenge["expires_in_s"] == 60
    assert challenge["device_id"] == server.device_id()
    assert _challenge(server.server_port)["nonce"] != challenge["nonce"]
    status, raw, headers = _http(server.server_port, "GET", "/v1/status")
    assert status == 200
    assert json.loads(raw)["security"]["request_authentication"] == auth.SCHEMA
    assert auth.RESPONSE_HEADER not in headers  # anonymous read carries no proof


def test_platform_inventory_is_served_only_on_a_maced_status_read(ppu):
    """DEP-B: an anonymous status never carries a Platform Inventory a client
    could mistake for this paired device's own observation."""
    server, _paths = ppu
    status, raw, _headers = _http(server.server_port, "GET", "/v1/status")
    assert status == 200 and json.loads(raw)["inventory"] is None
    status, raw, headers, _header, context = _signed(server.server_port, "GET", "/v1/status", None)
    assert status == 200, raw
    auth.verify_response(credential=TOKEN, context=context, status=status, body=raw,
                         header=headers.get(auth.RESPONSE_HEADER))
    inventory = json.loads(raw)["inventory"]
    assert inventory["schema"] == "plasma.ppu.platform-inventory.v1"
    by_id = {item["id"]: item for item in inventory["components"]}
    # A factory PPU without Runtime: nothing is claimed installed or qualified.
    assert by_id["runtime-release"]["installed"] is False
    assert all(item["qualification"] == "NOT_VERIFIED" for item in inventory["components"])
    assert inventory["hardware"]["sites"]["physically_installed"] == "UNKNOWN"


def test_platform_inventory_is_deferred_while_a_platform_transaction_runs(ppu, monkeypatch):
    """POLL-1: no full Inventory while the deployment thread is alive; the
    existing UNAVAILABLE shape instead, and the full one once it ends."""
    server, _paths = ppu
    calls = []
    real = service._platform_inventory
    monkeypatch.setattr(service, "_platform_inventory",
                        lambda *a, **k: calls.append(1) or real(*a, **k))
    release = threading.Event()
    server.deployment_thread = threading.Thread(target=release.wait, daemon=True)
    server.deployment_thread.start()
    try:
        status, raw, _headers = _http(server.server_port, "GET", "/v1/status")
        assert status == 200 and json.loads(raw)["inventory"] is None  # anonymous unchanged
        status, raw, headers, _header, context = _signed(server.server_port, "GET", "/v1/status", None)
        assert status == 200, raw
        auth.verify_response(credential=TOKEN, context=context, status=status, body=raw,
                             header=headers.get(auth.RESPONSE_HEADER))
        payload = json.loads(raw)
        assert payload["inventory"] == {"schema": "plasma.ppu.platform-inventory.v1",
                                        "state": "UNAVAILABLE",
                                        "detail": "DEFERRED_PLATFORM_TRANSACTION_IN_FLIGHT"}
        assert "deployment" in payload and "security" in payload
        assert calls == []
    finally:
        release.set()
        server.deployment_thread.join(5)
    status, raw, _headers, _header, _context = _signed(server.server_port, "GET", "/v1/status", None)
    assert status == 200 and "components" in json.loads(raw)["inventory"]
    assert calls == [1]


def test_the_inventory_is_there_as_soon_as_a_transaction_shows_its_end(ppu, monkeypatch):
    """The terminal record comes before the end of the worker thread (#2052): a Batch
    that starts then must not find its Programmer unreported."""
    server, _paths = ppu
    monkeypatch.setattr(service, "_deployment_api_record", lambda *_a: {
        "transaction_id": "a" * 32, "state": "succeeded"})
    server.deployment_thread = threading.Thread(target=lambda: time.sleep(.5), daemon=True)
    server.deployment_thread.start()
    status, raw, *_rest = _signed(server.server_port, "GET", "/v1/status", None)
    assert status == 200 and "components" in json.loads(raw)["inventory"]


@pytest.mark.parametrize("state,served", [("BOOTING", False), ("DEPLOYMENT", False), ("RECOVERY", True)])
def test_platform_inventory_is_deferred_while_uploading_or_booting(ppu, monkeypatch, state, served):
    """POLL-01: progress reads never hash content; IDLE and RECOVERY still show it."""
    server, paths = ppu
    server.monitor_stop.set()
    calls = []
    real = service._platform_inventory
    monkeypatch.setattr(service, "_platform_inventory",
                        lambda *a, **k: calls.append(1) or real(*a, **k))
    if state == "DEPLOYMENT":                              # an open upload, nothing deploying
        assert _signed(server.server_port, "POST", "/v1/uploads", UPLOAD)[0] == 201
    else:
        ppu_operation_state.publish(paths, state)
    for _ in range(3):
        status, raw, *_rest = _signed(server.server_port, "GET", "/v1/status", None)
        payload = json.loads(raw)
        assert status == 200 and payload["operation"]["operation_state"] == state
        assert ("components" in payload["inventory"]) is served
        if not served:
            assert payload["inventory"]["detail"] == "DEFERRED_PLATFORM_TRANSACTION_IN_FLIGHT"
    assert len(calls) == (3 if served else 0)


def test_status_reports_explicit_interface_contract_versions(ppu):
    """D01-1: contract versions a Manager can check; existing keys unchanged."""
    server, _paths = ppu
    for status, raw, *_rest in (_http(server.server_port, "GET", "/v1/status"),
                                _signed(server.server_port, "GET", "/v1/status", None)):
        assert status == 200, raw
        capabilities = json.loads(raw)["capabilities"]
        assert capabilities["contracts"] == {
            "bootstrap_api": 1, "job_fpga_resolution": 1, "runtime_deploy_authorization": 1,
            "upload_reuse": 1,
        }
        assert all(type(v) is int for v in capabilities["contracts"].values())
        assert {"runtime_deployment", "identity_update", "fpga_update",
                "bundle_v3_b3_install"} <= set(capabilities)
    assert service.INTERFACE_CONTRACTS["bootstrap_api"] == int(service.API_VERSION)


def test_access_log_line_carries_handler_duration(ppu, capsys):
    """OBS-T: the existing bootstrap-http line, plus duration_ms."""
    server, _paths = ppu
    capsys.readouterr()
    status, _raw, _headers = _http(server.server_port, "GET", "/v1/health")
    assert status == 200
    lines = [line for line in capsys.readouterr().err.splitlines()
             if line.startswith("bootstrap-http ") and "/v1/health" in line]
    assert len(lines) == 1
    assert re.search(r'"GET /v1/health HTTP/1\.[01]" 200 - duration_ms=\d+\.\d$', lines[0]), lines[0]


def _recorded_runtime(product: Path) -> None:
    """A Runtime whose Update left a Python repair pending (the T08 state)."""
    release = product / "releases" / "0.2.1-test"
    release.mkdir(parents=True)
    (product / "current").symlink_to(release)
    python = product / "python" / "3.12.13"
    (python / "bin").mkdir(parents=True)
    (python / "bin" / "python3").write_text("")
    (product / "python" / ".3.12.13.staging").mkdir()
    install = product / "install"
    install.mkdir()
    (install / "last-install.json").write_text(json.dumps({
        "result": "PASS", "release_id": release.name, "release_root": str(release),
        "release_tree": {"action": "reused"}}))
    (install / "python-runtime.json").write_text(json.dumps({
        "python_version": "3.12.13", "python_path": str(python / "bin" / "python3"),
        "tree_sha256sums": "a" * 64, "integrity": "REPAIR_DEFERRED",
        "tree": {"action": "repair_deferred", "damage": "SHA256SUMS missing"}}))


def test_a_hanging_fpga_plan_never_holds_up_status_or_other_work(ppu, monkeypatch):
    """#2096 R1 on the real server: status is served while a plan hangs inside
    its time and after it, and the next change of the PPU is accepted."""
    import time
    from types import SimpleNamespace
    server, _paths = ppu
    hangs, release, outcome = threading.Event(), threading.Event(), []

    def hang(requirement, *, target):
        hangs.set()
        release.wait(60)

    def status_s():
        started = time.monotonic()
        assert _signed(server.server_port, "GET", "/v1/status", None)[0] == 200
        return time.monotonic() - started
    status_s()                                             # loads the engine
    real = service._read_only_coordinator
    monkeypatch.setattr(service, "_read_only_coordinator", lambda paths: SimpleNamespace(
        plan_job_fpga=hang, platform_inventory=real(paths).platform_inventory))
    monkeypatch.setattr(service, "_control_plane_digest", lambda paths: "a" * 64)
    monkeypatch.setattr(service, "_trusted_package_target",
                        lambda paths: {"platform": "p", "board": "b", "fpga_part": "f"})
    monkeypatch.setattr(service, "_fpga_resolve_request", lambda paths, request: request["requirement"])
    monkeypatch.setattr(service, "FPGA_PLAN_TIMEOUT_S", 2)
    server.control_plane_digest = "a" * 64

    def plan():
        try:
            server.plan_job_fpga({"kind": "fpga-resolve",
                                  "requirement": {"site_ids": [1], "operations": ["verify"]}})
        except service.BootstrapServiceError as exc:
            outcome.append(str(exc))
    asking = threading.Thread(target=plan)
    asking.start()
    try:
        assert hangs.wait(5)
        assert max(status_s() for _ in range(3)) < 1.5 and asking.is_alive()
        asking.join(10)
        assert outcome == ["FPGA_RESOLVE_PLAN_TIMEOUT"] and server.fpga_plan_thread.is_alive()
        assert max(status_s() for _ in range(3)) < 1.5
        assert _signed(server.server_port, "POST", "/v1/uploads", UPLOAD)[0] == 201
    finally:
        release.set()
    server.fpga_plan_thread.join(10)
    assert not server.fpga_plan_thread.is_alive()


def test_status_never_walks_trees_and_is_not_held_by_upload_or_deployment(ppu, monkeypatch):
    """T08 regression: MACed status, uploads and a running deployment on one
    PPU. Status reads stay cheap, never re-hash a Runtime/CPython tree, report
    the pending repair, and are never serialized behind the mutation lock;
    the mutation itself still waits for the lock."""
    import time
    from concurrent.futures import ThreadPoolExecutor

    server, paths = ppu
    _recorded_runtime(paths.product_root)
    assert _signed(server.server_port, "GET", "/v1/status", None)[0] == 200   # loads the engine
    engine = service._SCRIPT_CACHE["plasma_ppu_inventory_engine"][1]
    installer = service._SCRIPT_CACHE["plasma_ppu_inventory_installer"][1]
    walks = []

    def refuse(*args, **_kwargs):
        walks.append(args[0] if args else None)
        raise AssertionError("status walked or re-hashed a tree")
    monkeypatch.setattr(engine, "_verified_tree", refuse)
    monkeypatch.setattr(engine, "_tree_fingerprint", refuse)
    monkeypatch.setattr(installer, "_verify_internal_hashes", refuse)

    def status_read():
        started = time.monotonic()
        status, raw, *_rest = _signed(server.server_port, "GET", "/v1/status", None)
        return status, json.loads(raw), time.monotonic() - started

    deployment_holds = threading.Event()
    released = threading.Event()

    def deployment():      # a running deployment's mutation section
        with server.mutation_lock:
            deployment_holds.set()
            released.wait(10)

    holder = threading.Thread(target=deployment)
    holder.start()
    assert deployment_holds.wait(5)
    with ThreadPoolExecutor(max_workers=9) as pool:
        upload = pool.submit(_signed, server.server_port, "POST", "/v1/uploads", UPLOAD)
        reads = [pool.submit(status_read) for _ in range(8)]
        results = [read.result(timeout=10) for read in reads]
        assert not upload.done()          # the mutation waits for the deployment
        released.set()
        assert upload.result(timeout=10)[0] == 201
    holder.join(5)
    assert walks == []
    for status, payload, elapsed in results:
        assert status == 200 and elapsed < 2.0
        python = {i["id"]: i for i in payload["inventory"]["components"]}["plasma-python"]
        assert python["integrity"] == "FAILED"
        assert python["trees"]["repair"] == "pending"
        assert python["verification"]["live_rehash"] == "NOT_RUN"


def test_authenticated_upload_succeeds_with_response_proof(ppu):
    server, paths = ppu
    status, raw, headers, _header, context = _signed(server.server_port, "POST", "/v1/uploads", UPLOAD)
    assert status == 201, raw
    auth.verify_response(credential=TOKEN, context=context, status=status, body=raw,
                         header=headers.get(auth.RESPONSE_HEADER))
    assert len(_uploads(paths)) == 1


def test_replayed_request_is_rejected_without_second_side_effect(ppu):
    server, paths = ppu
    status, _raw, _headers, header, _context = _signed(server.server_port, "POST", "/v1/uploads", UPLOAD)
    assert status == 201
    replay, raw, headers = _http(server.server_port, "POST", "/v1/uploads", body=UPLOAD,
                                 headers={"Authorization": header})
    assert replay == 401 and json.loads(raw)["error"] == "unauthorized"
    assert auth.RESPONSE_HEADER not in headers
    assert len(_uploads(paths)) == 1


@pytest.mark.parametrize("variant", ["legacy_bearer", "anonymous", "wrong_credential",
                                     "wrong_device", "tampered_body", "other_path"])
def test_unauthenticated_mutations_fail_closed_before_side_effects(ppu, variant):
    server, paths = ppu
    port = server.server_port
    if variant == "legacy_bearer":
        status, raw, headers = _http(port, "POST", "/v1/uploads", body=UPLOAD,
                                     headers={"Authorization": "Bearer " + TOKEN})
    elif variant == "anonymous":
        status, raw, headers = _http(port, "POST", "/v1/uploads", body=UPLOAD)
    elif variant == "wrong_credential":
        status, raw, headers, *_ = _signed(port, "POST", "/v1/uploads", UPLOAD, credential=WRONG)
    elif variant == "wrong_device":
        status, raw, headers, *_ = _signed(port, "POST", "/v1/uploads", UPLOAD, device_id=OTHER_DEVICE)
    elif variant == "tampered_body":
        status, raw, headers, *_ = _signed(
            port, "POST", "/v1/uploads", UPLOAD,
            send_body=json.dumps({"size": 5, "sha256": "0" * 64}).encode())
    else:
        status, raw, headers, *_ = _signed(port, "POST", "/v1/uploads", UPLOAD,
                                           send_path="/v1/deployments")
    # P2A-1 contract plus the non-secret current generation (LOM-P2A-2 §5.5).
    assert status == 401 and json.loads(raw) == {
        "ok": False, "error": "unauthorized", "code": "CONTROLLER_UNAUTHENTICATED",
        "controller_generation": 1}
    assert auth.RESPONSE_HEADER not in headers
    assert _uploads(paths) == []
    assert not paths.deployment_record.exists()


def test_unprovisioned_device_refuses_mutation(ppu):
    server, paths = ppu
    clear_controller(paths.state_root)
    status, raw, _headers, *_ = _signed(server.server_port, "POST", "/v1/uploads", UPLOAD)
    assert status == 503 and json.loads(raw)["error"] == "CONTROLLER_NOT_ENROLLED"
    assert _uploads(paths) == []


# --- real Manager client against the real service ----------------------------

def _manager(tmp_path: Path, port: int, *, endpoint_port: int | None = None, timeout_s: float = 3.0):
    registry = PPURegistryStore(
        (PPURegistryEntry(endpoint="http://127.0.0.1:18080", alias="z2"),),
        tmp_path / "registry.json",
    )
    store = BootstrapCredentialStore(tmp_path / "bootstrap-credentials.json")

    def factory(_endpoint: str, timeout_s: float):
        return BootstrapHttpClient(f"http://127.0.0.1:{endpoint_port or port}", timeout_s)

    return store, VerifiedManagerBootstrapCoordinator(registry, store, timeout_s, client_factory=factory)


def test_enrolled_manager_writes_with_mutual_proof(ppu, tmp_path: Path):
    server, paths = ppu
    store, coordinator = _manager(tmp_path, server.server_port)
    store.set("z2", server.device_id(), TOKEN, generation=1)       # enrollment result
    status = coordinator.status("z2")
    assert status["pairing"]["device_authenticated"] is True
    assert status["pairing"]["device_match"] is True
    assert status["pairing"]["controller_generation"] == 1
    code, payload = coordinator.create_upload("z2", {"size": 4, "sha256": "0" * 64})
    assert code == 201 and payload["upload"]["upload_id"]
    assert len(_uploads(paths)) == 1


@pytest.mark.parametrize("advertised", [True, False])
def test_bootstrap_upload_and_runtime_authorization(ppu, tmp_path, monkeypatch, advertised):
    # Real authenticated HTTP handler and owner verifier, no installation.
    server, paths = ppu
    if not advertised:
        monkeypatch.delitem(service.INTERFACE_CONTRACTS, "runtime_deploy_authorization")
    store, coordinator = _manager(tmp_path, server.server_port)
    store.set("z2", server.device_id(), TOKEN, generation=1)
    data = b"test"
    digest = hashlib.sha256(data).hexdigest()
    code, response = coordinator.create_upload("z2", {"size": len(data), "sha256": digest})
    assert code == 201
    upload_id = response["upload"]["upload_id"]
    code, _ = coordinator.append_chunk("z2", upload_id, {
        "offset": 0, "data_base64": base64.b64encode(data).decode(), "sha256": digest,
    })
    assert code == 200
    assert coordinator.commit_upload("z2", upload_id)[0] == 200

    launches = []

    def capture(owner, request, selected_upload, force):
        launches.append((request, selected_upload, force))
        return {"transaction_id": "a" * 32, "state": "queued", "upload_id": selected_upload}
    monkeypatch.setattr(server, "_start_runtime_deployment_locked", capture)
    # A MACed request without the separate owner proof cannot launch deployment.
    code, raw, *_ = _signed(server.server_port, "POST", "/v1/deployments", json.dumps({
        "kind": "ppu-runtime", "upload_id": upload_id, "gateway_host": "127.0.0.1",
    }).encode())
    assert code == 409 and "OWNER_AUTHORIZATION_REQUIRED" in json.loads(raw)["message"]
    assert not launches and not paths.deployment_record.exists()
    code, response = coordinator.start_deployment("z2", {
        "upload_id": upload_id, "archive_sha256": digest,
    })
    assert code == 202 and len(launches) == 1
    receipt = response["deployment"]["owner_authorization"]
    assert receipt["status"] == "OWNER_AUTHORIZED"
    assert receipt["action"] == "runtime.deploy"
    assert receipt["subject_sha256"] == digest
    assert receipt["transaction_id"] == upload_id


def test_status_timeout_is_unavailable_not_a_credential_rejection(ppu, tmp_path: Path, monkeypatch):
    """A MACed status that cannot be read in time is not proof of a bad
    credential: maintenance stays closed, but re-pairing is never implied."""
    server, _paths = ppu
    store, coordinator = _manager(tmp_path, server.server_port, timeout_s=0.5)
    store.set("z2", server.device_id(), TOKEN, generation=1)
    assert coordinator.status("z2")["pairing"]["authentication"] == "PROVEN"
    release = threading.Event()
    monkeypatch.setattr(service, "_platform_inventory", lambda *_a, **_k: release.wait(5) and None)
    try:
        pairing = coordinator.status("z2")["pairing"]
    finally:
        release.set()
    assert pairing["authentication"] == "UNAVAILABLE"
    assert pairing["device_authenticated"] is False and pairing["device_match"] is False
    assert "controller_replaced" not in pairing
    assert store.record_for("z2").token == TOKEN          # credential kept, not revoked


def test_refused_credential_is_reported_as_rejected(ppu, tmp_path: Path):
    server, _paths = ppu
    store, coordinator = _manager(tmp_path, server.server_port)
    store.set("z2", server.device_id(), WRONG, generation=1)
    pairing = coordinator.status("z2")["pairing"]
    assert pairing["authentication"] == "REJECTED" and pairing["device_authenticated"] is False


def test_takeover_by_another_controller_stops_the_manager_without_retry(ppu, tmp_path: Path):
    server, paths = ppu
    store, coordinator = _manager(tmp_path, server.server_port)
    store.set("z2", server.device_id(), TOKEN, generation=1)
    seed_controller(paths.state_root, "r" * 40)     # takeover by another controller (gen 2)
    pairing = coordinator.status("z2")["pairing"]
    assert pairing["device_authenticated"] is False and pairing["controller_replaced"] is True
    assert pairing["authentication"] == "REJECTED"
    with pytest.raises(ControllerReplacedError, match="another Control Station"):
        coordinator.create_upload("z2", {"size": 4, "sha256": "0" * 64})
    assert _uploads(paths) == []


class _SpoofHandler(BaseHTTPRequestHandler):
    """Impersonates a PPU: copies the real device identity, records requests."""

    seen: list[str] = []
    device_id = DEVICE

    def log_message(self, *_args):
        return

    def _reply(self, status: int, payload: dict, extra: dict[str, str] | None = None):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        self.seen.append(self.path + " " + str(self.headers.get("Authorization")))
        if self.path == "/v1/auth/challenge":
            self._reply(200, {"ok": True, "schema": auth.SCHEMA, "device_id": self.device_id,
                              "nonce": "9" * 32, "expires_in_s": 60, "controller_generation": 1})
            return
        self._reply(200, {"bootstrap": {"state": "bootstrap_ready"},
                          "identity": {"device_id": self.device_id}, "runtime": {}},
                    {auth.RESPONSE_HEADER: "v1 mac=" + "0" * 64})


def test_spoofed_endpoint_cannot_learn_or_fake_the_credential(ppu, tmp_path: Path):
    server, _paths = ppu
    _SpoofHandler.seen = []
    _SpoofHandler.device_id = server.device_id()
    spoof = ThreadingHTTPServer(("127.0.0.1", 0), _SpoofHandler)
    thread = threading.Thread(target=spoof.serve_forever, daemon=True)
    thread.start()
    try:
        store, coordinator = _manager(tmp_path, server.server_port,
                                      endpoint_port=spoof.server_address[1])
        store.set("z2", server.device_id(), TOKEN, generation=1)
        with pytest.raises(BootstrapManagerError, match="not authenticated by the paired device"):
            coordinator.create_upload("z2", {"size": 4, "sha256": "0" * 64})
        assert _SpoofHandler.seen and all(TOKEN not in line for line in _SpoofHandler.seen)
        assert any("PLASMA-PPU-HMAC-V1" in line for line in _SpoofHandler.seen)
    finally:
        spoof.shutdown()
        spoof.server_close()
        thread.join(timeout=2)


def test_managed_prefix_signs_the_ppu_local_path(ppu, tmp_path: Path, monkeypatch):
    """The managed ingress strips /__plasma/bootstrap; the MAC covers /v1/..."""
    server, paths = ppu
    monkeypatch.setenv(MANAGED_BOOTSTRAP_TRANSPORT_ENV, MANAGED_BOOTSTRAP_TRANSPORT)
    forwarded: list[str] = []

    class StrippingIngress:
        def relay(self, method, path, *, headers, body, timeout_s, max_response_bytes,
                  extra_response_headers=frozenset()):
            assert path.startswith(MANAGED_BOOTSTRAP_PATH_PREFIX + "/v1/")
            local = path[len(MANAGED_BOOTSTRAP_PATH_PREFIX):]
            forwarded.append(local)
            status, raw, response_headers = _http(server.server_port, method, local,
                                                  body=body, headers=headers)
            keep = {key: value for key, value in response_headers.items()
                    if key.lower() == "content-type" or key.lower() in extra_response_headers}
            return status, keep, raw

    client = BootstrapHttpClient("https://ppu-managed.example", 3.0)
    client.client = StrippingIngress()  # type: ignore[assignment]
    status, payload = client.create_upload(TOKEN, server.device_id(),
                                           {"size": 4, "sha256": "0" * 64})
    assert status == 201 and payload["ok"] is True
    assert forwarded == ["/v1/auth/challenge", "/v1/uploads"]
    assert len(_uploads(paths)) == 1


def test_manager_rejects_challenge_for_a_different_device(ppu, tmp_path: Path):
    server, _paths = ppu
    client = BootstrapHttpClient(f"http://127.0.0.1:{server.server_port}", 3.0)
    with pytest.raises(BootstrapCredentialError, match="different PPU device_id"):
        client.status(TOKEN, OTHER_DEVICE)


def test_manager_rejects_unproven_success(ppu, tmp_path: Path):
    server, _paths = ppu

    class DroppingRelay:
        """A relay that strips the PPU proof (e.g. a tampering middlebox)."""
        def relay(self, method, path, *, headers, body, timeout_s, max_response_bytes,
                  extra_response_headers=frozenset()):
            status, raw, response_headers = _http(server.server_port, method, path,
                                                  body=body, headers=headers)
            return status, {"Content-Type": response_headers["Content-Type"]}, raw

    client = BootstrapHttpClient(f"http://127.0.0.1:{server.server_port}", 3.0)
    client.client = DroppingRelay()  # type: ignore[assignment]
    with pytest.raises(BootstrapManagerError, match="not authenticated by the paired device"):
        client.status(TOKEN, server.device_id())


def _identity_only_requests(coordinator):
    """Every Manager request that needs the paired identity but no status content."""
    digest, tx = "0" * 64, "a" * 32
    bundle = {"kind": "bundle", "upload_id": tx, "archive_sha256": digest}
    return {
        "commit": lambda: coordinator.commit_upload("z2", tx),
        "b2": lambda: coordinator.start_deployment("z2", bundle),
        "b3": lambda: coordinator.start_deployment("z2", {
            **bundle, "admission_transaction_id": tx, "mode": "activate", "fpga_load": False}),
        "fpga_plan": lambda: coordinator.start_deployment("z2", {
            "kind": "fpga-resolve", "requirement": {"site_ids": [1], "operations": ["program"]}}),
        "fpga_execute": lambda: coordinator.start_deployment("z2", {
            "kind": "fpga-resolve", "plan_transaction_id": tx, "asset_set_sha256": digest}),
    }


@pytest.mark.parametrize("case", ["wrong_credential", "taken_over", "generation_backwards", "other_device"])
@pytest.mark.parametrize("request_name", ["commit", "b2", "b3", "fpga_plan", "fpga_execute"])
def test_identity_only_requests_refuse_every_wrong_identity_before_any_effect(
        ppu, tmp_path, monkeypatch, case, request_name):
    """BSW-01 P2: without the status read, the request's own proof still decides."""
    server, paths = ppu
    store, coordinator = _manager(tmp_path, server.server_port)
    store.set("z2", OTHER_DEVICE if case == "other_device" else server.device_id(),
              WRONG if case == "wrong_credential" else TOKEN,
              generation=2 if case == "generation_backwards" else 1)
    if case == "taken_over":
        seed_controller(paths.state_root, "r" * 40)
    seen, exchange = [], BootstrapHttpClient._exchange
    monkeypatch.setattr(BootstrapHttpClient, "_exchange", lambda self, method, path, **kwargs: (
        seen.append((method, path)) or exchange(self, method, path, **kwargs)))
    def state():                                           # the restart fence's lock file is no effect
        return {str(path): path.read_bytes() for path in paths.state_root.rglob("*")
                if path.is_file() and path.suffix != ".lock"}
    before = state()
    with pytest.raises(ControllerReplacedError if case == "taken_over" else BootstrapCredentialError):
        _identity_only_requests(coordinator)[request_name]()
    posts = [path for method, path in seen if method == "POST"]
    # Only a wrong credential on the right device and generation reaches the
    # PPU, which rejects it; every other mismatch stops at the challenge.
    assert len(posts) == (1 if case == "wrong_credential" else 0)
    assert ("GET", "/v1/status") not in seen
    assert service._deployment_api_record(paths) is None
    assert state() == before
