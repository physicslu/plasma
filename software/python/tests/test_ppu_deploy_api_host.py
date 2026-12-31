"""Host-only SWPC Bootstrap HTTPS client with real existing upload validators.

All transport calls are replaced by FakeBootstrapTransport; no network, SSH,
Linux privilege, FPGA or DUT activity is possible in this suite.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from .bootstrap_request_auth_fixture import AuthenticatedFakePPU
from .ppu_control_plane_fixture import control_plane_or_script

REPO = Path(__file__).resolve().parents[3]


def load(name: str, file_name: str):
    spec = importlib.util.spec_from_file_location(name, control_plane_or_script(file_name))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


client = load("ppu_deploy_api_host", "ppu_deploy_api.py")
server = load("ppu_bootstrap_api_host", "ppu-bootstrap-service.py")
TOKEN = "a" * 48
DEVICE = "ppu-device-" + "0" * 24
owner = load("ppu_deploy_api_host_owner", "ppu_owner_authorization.py")


class FakeBootstrapTransport:
    def __init__(self, tmp_path: Path):
        self.paths = server.ServicePaths(state_root=tmp_path / "bootstrap")
        self.calls: list[tuple[str, str, object]] = []
        self.upload_id: str | None = None
        self.transaction_id = "e" * 32
        self.state = "queued"
        self.expected_evidence: dict | None = None
        self.override: dict[str, object] = {}

    def __call__(self, method: str, path: str, raw: bytes | None, headers):
        assert method in ("POST", "GET")
        body = json.loads(raw) if raw is not None else None
        self.calls.append((method, path, body))
        if path in self.override:
            return self.override[path]
        if method == "POST" and path == "/v1/uploads":
            item = server.create_upload(self.paths, size=body["size"], sha256=body["sha256"])
            self.upload_id = item["upload_id"]
            return 201, json.dumps({"ok": True, "upload": item}).encode()
        if method == "POST" and path.endswith("/chunks"):
            receipt = server.append_chunk(
                self.paths, self.upload_id,
                offset=body["offset"],
                data_base64=body["data_base64"],
                sha256=body["sha256"],
            )
            return 200, json.dumps({"ok": True, "upload": receipt}).encode()
        if method == "POST" and path.endswith("/commit"):
            receipt = server.commit_upload(self.paths, self.upload_id)
            return 200, json.dumps({"ok": True, "upload": receipt}).encode()
        if method == "POST" and path == "/v1/deployments":
            # The service verifies and removes the owner authorization first.
            request = server._deployment_request(
                {key: value for key, value in body.items() if key != "authorization"})
            assert request["upload_id"] == self.upload_id
            receipt = {
                "transaction_id": self.transaction_id,
                "state": self.state,
                "upload_id": self.upload_id,
                "result": None,
            }
            return 202, json.dumps({"ok": True, "deployment": receipt}).encode()
        if method == "GET" and path == "/v1/deployment":
            return 200, json.dumps({"ok": True, "deployment": {
                "transaction_id": self.transaction_id,
                "state": self.state,
                "result": self.expected_evidence,
            }}).encode()
        if method == "GET" and path == "/v1/status":
            return 200, json.dumps({"ok": True, "runtime": {"state": "runtime_active"},
                                    "identity": {"device_id": DEVICE},
                                    "capabilities": {"contracts": server.INTERFACE_CONTRACTS}}).encode()
        raise AssertionError(f"Unexpected fake request: {method} {path}")


def make(tmp_path: Path):
    fake = FakeBootstrapTransport(tmp_path)
    return client.BootstrapAPIClient(
        "https://ppu.example.test:18081", TOKEN,
        transport=AuthenticatedFakePPU(fake, credential=TOKEN, device_id=DEVICE)), fake


def test_chunked_https_upload_integrates_with_existing_bootstrap_validators(tmp_path: Path):
    api, fake = make(tmp_path)
    artifact = b"full-size-runtime-archive" * 50_000  # > 1 MiB and crosses chunk boundary
    upload_id = api.upload(artifact)
    assert upload_id == fake.upload_id
    assert [(method, path) for method, path, _ in fake.calls[:2]] == [
        ("GET", "/v1/status"), ("POST", "/v1/uploads"),
    ]
    assert len([x for x in fake.calls if x[1].endswith("/chunks")]) == 2
    assert fake.calls[-1][1] == f"/v1/uploads/{upload_id}/commit"
    stored = fake.paths.uploads_root / f"{upload_id}.bin"
    # Bootstrap's real _upload_paths uses canonical object names; inspect receipt.
    committed = server._upload_paths(fake.paths, upload_id)
    assert committed.committed.read_bytes() == artifact
    assert hashlib.sha256(committed.committed.read_bytes()).hexdigest() == hashlib.sha256(artifact).hexdigest()
    assert committed.meta.is_file()


@pytest.mark.parametrize("contracts", [
    None, {}, {"bootstrap_api": 2, "job_fpga_resolution": 1},
    {"bootstrap_api": True, "job_fpga_resolution": 1},
    *({"bootstrap_api": 1, "job_fpga_resolution": 1, "runtime_deploy_authorization": version}
      for version in (None, True, 2, "1")),
])
def test_direct_upload_refuses_incompatible_contract_before_post(tmp_path: Path, contracts):
    api, fake = make(tmp_path)
    fake.override["/v1/status"] = (200, json.dumps({
        "ok": True, "identity": {"device_id": DEVICE},
        "capabilities": {"contracts": contracts},
    }).encode())
    with pytest.raises(client.DeploymentAPIError, match="PPU_INTERFACE_CONTRACT_INCOMPATIBLE"):
        api.upload(b"runtime-kit")
    assert fake.calls == [("GET", "/v1/status", None)]
    assert not fake.paths.uploads_root.exists()


@pytest.mark.parametrize("advertised", [True, False])
def test_ps_runtime_submission_and_status_without_ssh(tmp_path: Path, monkeypatch, advertised):
    if not advertised:
        monkeypatch.delitem(server.INTERFACE_CONTRACTS, "runtime_deploy_authorization")
    api, fake = make(tmp_path)
    uploaded = api.upload(b"host-only-synthetic-runtime")
    digest = hashlib.sha256(b"host-only-synthetic-runtime").hexdigest()
    with pytest.raises(client.DeploymentAPIError, match="API_OWNER_ARCHIVE_SHA256_REQUIRED"):
        api.submit(kind="ppu-runtime", upload_id=uploaded, gateway_host="10.20.30.40",
                   ppu_id="z2-01", facility_id="lab", display_name="PPU Z2")
    start = api.submit(
        kind="ppu-runtime", upload_id=uploaded,
        gateway_host="10.20.30.40", ppu_id="z2-01",
        facility_id="lab", display_name="PPU Z2", archive_sha256=digest,
    )
    # #1817 P1: the release replaces the Root code closure too, so it carries
    # the paired owner's runtime.deploy operation over the exact bytes.
    posted = [body for method, url, body in fake.calls if url.endswith("/v1/deployments")][-1]
    assert posted["authorization"]["action"] == "runtime.deploy"
    assert posted["authorization"]["subject_sha256"] == digest
    assert posted["authorization"]["transaction_id"] == uploaded
    owner.verify(posted["authorization"], credential=TOKEN, action="runtime.deploy",
                 device_id=DEVICE, subject_sha256=digest, transaction_id=uploaded)
    assert start.transaction_id == fake.transaction_id
    assert start.state == "queued"
    assert api.deployment_state(start.transaction_id)["state"] == "queued"
    fake.state = "running"
    assert api.deployment_state(start.transaction_id)["state"] == "running"
    fake.state = "succeeded"
    fake.expected_evidence = {"result": "PASS"}
    assert api.deployment_state(start.transaction_id)["state"] == "succeeded"
    assert api.status()["runtime"]["state"] == "runtime_active"
    assert not any("ssh" in url for _, url, _ in fake.calls)


@pytest.mark.parametrize("kind", ["engineering-module", "fpga-image", "root-shell"])
def test_unqualified_deployment_denied_before_any_network(kind: str, tmp_path: Path):
    api, fake = make(tmp_path)
    with pytest.raises(client.DeploymentAPIError, match="NOT_QUALIFIED|DENIED"):
        api.submit(
            kind=kind, module="wordport", upload_id="a"*32,
            gateway_host="10.20.30.40", ppu_id="ppu-01",
            facility_id="lab", display_name="PPU",
        )
    assert fake.calls == []


@pytest.mark.parametrize("url", [
    "http://ppu.example.test:18081",
    "http://127.0.0.1:18081",
    "https://user:password@ppu.example.test",
    "https://ppu.example.test/prefix",
    "https://ppu.example.test?redirect=x",
    "https://ppu.example.test#fragment",
    "ftp://ppu.example.test",
    "https://ppu.example.test:0",
    "",
])
def test_client_requires_https_without_embedded_credentials(url: str):
    with pytest.raises(client.DeploymentAPIError, match="HTTPS|PORT"):
        client.BootstrapAPIClient(url, TOKEN, transport=lambda *_: (200, b'{"ok":true}'))


@pytest.mark.parametrize("bad", ["", "a", "bad\nvalue", "\x00" * 48])
def test_client_rejects_bad_credentials(bad: str):
    with pytest.raises(client.DeploymentAPIError, match="BOOTSTRAP_CREDENTIAL_NOT_PROVISIONED"):
        client.BootstrapAPIClient("https://ppu.example.test", bad, transport=lambda *_: (200, b'{"ok":true}'))


def test_malformed_progress_is_unknown_not_success(tmp_path: Path):
    api, fake = make(tmp_path)
    payload = b"demo"
    upload_id = "a"*32
    fake.override["/v1/uploads"] = (201, json.dumps({
        "ok": True, "upload": {"upload_id": upload_id},
    }).encode())
    fake.override[f"/v1/uploads/{upload_id}/chunks"] = (
        200, json.dumps({"ok": True, "upload": {
            "upload_id": upload_id, "received_bytes": 1,
        }}).encode()
    )
    with pytest.raises(client.DeploymentOutcomeUnknown, match="PROGRESS_UNKNOWN"):
        api.upload(payload)
    assert len([method for method, _, _ in fake.calls if method == "POST"]) == 2


def test_missing_committed_digest_is_unknown(tmp_path: Path):
    api, fake = make(tmp_path)
    upload_id = "a"*32
    fake.override["/v1/uploads"] = (201, json.dumps({
        "ok": True, "upload": {"upload_id": upload_id},
    }).encode())
    fake.override[f"/v1/uploads/{upload_id}/chunks"] = (
        200, json.dumps({"ok": True, "upload": {
            "upload_id": upload_id, "received_bytes": 4,
        }}).encode()
    )
    fake.override[f"/v1/uploads/{upload_id}/commit"] = (
        200, json.dumps({"ok": True, "upload": {
            "upload_id": upload_id, "state": "committed", "sha256": "f"*64,
        }}).encode()
    )
    with pytest.raises(client.DeploymentOutcomeUnknown, match="COMMIT_UNKNOWN"):
        api.upload(b"demo")


@pytest.mark.parametrize("state", ["succeeded", "recovery_required", "failed"])
def test_terminal_state_requires_real_positive_receipt(tmp_path: Path, state: str):
    api, fake = make(tmp_path)
    fake.state = state
    if state == "succeeded":
        with pytest.raises(client.DeploymentOutcomeUnknown, match="SUCCESS_EVIDENCE"):
            api.deployment_state(fake.transaction_id)
        fake.expected_evidence = {"result": "PASS"}
    assert api.deployment_state(fake.transaction_id)["state"] == state


def test_unknown_transaction_mismatch_is_never_auto_retried(tmp_path: Path):
    api, fake = make(tmp_path)
    with pytest.raises(client.DeploymentOutcomeUnknown, match="STATE_UNKNOWN"):
        api.deployment_state("f"*32)
    assert len(fake.calls) == 1


def test_oversize_response_and_error_codes_fail_closed(tmp_path: Path):
    api, fake = make(tmp_path)
    fake.override["/v1/status"] = (200, b"x" * (2*1024*1024 + 1))
    with pytest.raises(client.DeploymentAPIError, match="SIZE"):
        api.status()
    fake.override["/v1/status"] = (409, b'{"ok":false,"message":"do not leak"}')
    with pytest.raises(client.DeploymentAPIError, match="API_HTTP_REJECTED:409") as exc:
        api.status()
    assert "do not leak" not in str(exc.value)


def test_transport_uncertain_does_not_retry_or_resubmit(tmp_path: Path):
    calls = []
    def broken(method, path, payload, headers):
        calls.append(path)
        if path == "/v1/status":  # device identity for the owner authorization
            return 200, json.dumps({"ok": True, "identity": {"device_id": DEVICE}}).encode()
        raise TimeoutError("simulated outage after Z2 possibly accepted the request")
    api = client.BootstrapAPIClient(
        "https://ppu.example.test", TOKEN,
        transport=AuthenticatedFakePPU(broken, credential=TOKEN, device_id=DEVICE))
    with pytest.raises(client.DeploymentOutcomeUnknown):
        api.submit(
            kind="ppu-runtime", upload_id="a"*32,
            gateway_host="10.20.30.40", ppu_id="ppu-01",
            facility_id="lab", display_name="PPU", archive_sha256="b" * 64,
        )
    # The device identity read for the owner authorization is not a resubmit.
    assert calls == ["/v1/status", "/v1/deployments"]


def test_no_production_ssh_cutover_or_hidden_root_calls():
    code = (REPO / "scripts" / "ppu_deploy_api.py").read_text()
    import ast
    tree = ast.parse(code)
    imports = {
        alias.name for node in ast.walk(tree)
        if isinstance(node, ast.Import) for alias in node.names
    } | {
        node.module for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    }
    assert "subprocess" not in imports and "os" not in imports
    assert "password_ssh_z2" not in code
    assert "sudo " not in code and "os.geteuid" not in code
    server_source = (REPO / "ps/bootstrap/ppu-bootstrap-service.py").read_text()
    assert "ENGINEERING_INSTALL_NOT_QUALIFIED" in server_source





def _admitted_bundle_record(upload_id, tx, *, actions=None, sha="a" * 64,
                            with_fpga=True):
    return {
        "transaction_id": tx, "upload_id": upload_id, "state": "admitted",
        "result": {
            "result": "PASS", "stage": "package_admission_only",
            "owner_authorized": True,
            "fpga_static_qualification": "STATIC_QUALIFIED" if with_fpga else "NOT_APPLICABLE",
            "fpga_loaded": False, "identity_readback": "NOT_RUN",
            "install_qualified": False,
            "plan": {
                "kind": "bundle", "bundle_schema": "plasma.ppu.bundle.v3",
                "purpose": "programming", "archive_sha256": sha,
                "files": [], "execution_permitted": False,
                "owner_authorization": {
                    "status": "OWNER_AUTHORIZED",
                    "method": "paired-console-operation-hmac-sha256",
                    "action": "bundle.admit", "subject_sha256": sha,
                    "transaction_id": upload_id,
                },
                "requested_actions": ["install", "verify"] if actions is None else actions,
                "packages": [{
                    "id": "custom-swd", "kind": "fpga-image" if with_fpga else "python",
                    "version": "1.0.0", "requires": [], "files": ["fpga/swd.bin"],
                }],
            },
        },
    }


def _queued_b3_record(upload_id, b2_transaction_id, sha, *, mode, fpga_load):
    action = ("bundle.activate-fpga-load" if fpga_load else
              "bundle.activate" if mode == "activate" else "bundle.install")
    return {
        "transaction_id": "d" * 32, "upload_id": upload_id,
        "state": "queued", "result": None, "mode": mode, "fpga_load": fpga_load,
        "owner_authorization": {
            "status": "OWNER_AUTHORIZED", "action": action,
            "subject_sha256": sha, "transaction_id": b2_transaction_id,
        },
    }


def test_console_generic_bundle_b2_then_explicit_b3_no_implicit_execution(tmp_path):
    api, fake = make(tmp_path)
    uploaded = "a" * 32
    b2_tx = "e" * 32
    b3_tx = "d" * 32
    admitted = client.DeploymentSubmission(uploaded, b2_tx, "admitted", "a" * 64)
    fake.override["/v1/deployment"] = (
        200, json.dumps({"ok": True, "deployment":
                         _admitted_bundle_record(uploaded, b2_tx)}).encode())
    fake.override["/v1/deployments"] = (
        202, json.dumps({"ok": True, "deployment": _queued_b3_record(
            uploaded, b2_tx, "a" * 64, mode="activate", fpga_load=True,
        )}).encode())
    submission = api.install_bundle(admitted, mode="activate", fpga_load=True)
    assert submission.upload_id == uploaded
    assert submission.transaction_id == b3_tx
    assert submission.state == "queued"
    assert fake.calls[-3][1] == "/v1/deployment"
    method, path, body = fake.calls[-1]
    assert (method, path) == ("POST", "/v1/deployments")
    assert set(body) == {"kind", "upload_id", "mode", "fpga_load", "authorization"}
    assert body["mode"] == "activate"
    assert body["fpga_load"] is True
    # Bound to the device, the operator's exact SHA and the CURRENT B2 tx.
    owner.verify(body["authorization"], credential=TOKEN, action="bundle.activate-fpga-load",
                 device_id=DEVICE, subject_sha256="a" * 64, transaction_id=b2_tx)


@pytest.mark.parametrize("change", [
    lambda r: r.__setitem__("mode", "stage_only"),
    lambda r: r.__setitem__("fpga_load", True),
    lambda r: r["owner_authorization"].__setitem__("action", "bundle.install"),
    lambda r: r["owner_authorization"].__setitem__("subject_sha256", "f" * 64),
    lambda r: r["owner_authorization"].__setitem__("transaction_id", "f" * 32),
])
def test_console_rejects_b3_receipt_with_different_mode_or_authority(tmp_path, change):
    api, fake = make(tmp_path)
    uploaded, b2_tx = "a" * 32, "e" * 32
    admitted = client.DeploymentSubmission(uploaded, b2_tx, "admitted", "a" * 64)
    fake.override["/v1/deployment"] = (
        200, json.dumps({"ok": True, "deployment":
                         _admitted_bundle_record(uploaded, b2_tx, with_fpga=False)}).encode())
    queued = _queued_b3_record(uploaded, b2_tx, "a" * 64,
                               mode="activate", fpga_load=False)
    change(queued)
    fake.override["/v1/deployments"] = (
        202, json.dumps({"ok": True, "deployment": queued}).encode())
    with pytest.raises(client.DeploymentOutcomeUnknown, match="B3_INSTALL_SUBMISSION_UNKNOWN"):
        api.install_bundle(admitted, mode="activate", fpga_load=False)


def test_console_generic_b3_denies_mismatched_or_invalid_admission(tmp_path):
    api, fake = make(tmp_path)
    uploaded, b2_tx = "a" * 32, "e" * 32
    with pytest.raises(client.DeploymentAPIError, match="B3_VALID_B2"):
        api.install_bundle(client.DeploymentSubmission(uploaded, b2_tx, "queued", "a" * 64), mode="activate", fpga_load=False)
    with pytest.raises(client.DeploymentAPIError, match="B3_VALID_B2"):
        api.install_bundle(client.DeploymentSubmission(uploaded, b2_tx, "admitted"), mode="activate", fpga_load=False)
    assert fake.calls == []
    fake.override["/v1/deployment"] = (
        200, json.dumps({"ok": True, "deployment":
                         _admitted_bundle_record("b" * 32, b2_tx)}).encode())
    with pytest.raises(client.DeploymentOutcomeUnknown, match="B3_DEVICE_ADMISSION_CHANGED"):
        api.install_bundle(client.DeploymentSubmission(uploaded, b2_tx, "admitted", "a" * 64), mode="activate", fpga_load=False)
    # Bundle SHA changed: device admission is for different bytes than chosen.
    fake.override["/v1/deployment"] = (
        200, json.dumps({"ok": True, "deployment":
                         _admitted_bundle_record(uploaded, b2_tx, sha="c" * 64)}).encode())
    with pytest.raises(client.DeploymentOutcomeUnknown, match="B3_DEVICE_ADMISSION_CHANGED"):
        api.install_bundle(client.DeploymentSubmission(uploaded, b2_tx, "admitted", "a" * 64), mode="activate", fpga_load=False)
    assert [item[1] for item in fake.calls] == ["/v1/deployment", "/v1/deployment"]


def test_p4_console_does_not_skip_or_transfer_during_recovery(tmp_path):
    api, fake = make(tmp_path)
    archive = b"full-bundle-byte-identity"
    fake.override["/v1/assets"] = (200, json.dumps({"ok": True, "assets": {
        "schema": "plasma.ppu.active-assets.v1", "state": "RECOVERY_REQUIRED",
        "asset_set_sha256": hashlib.sha256(archive).hexdigest(), "ready": False,
    }}).encode())
    with pytest.raises(client.DeploymentOutcomeUnknown, match="ASSET_SET_RECOVERY_REQUIRED"):
        api.reconcile_bundle_assets(archive, fpga_load=False)
    assert [item[1] for item in fake.calls] == ["/v1/assets"]


def test_console_asset_set_sha_match_skips_transfer_and_never_claims_ready(tmp_path):
    archive = b"full-bundle-byte-identity"
    sha = hashlib.sha256(archive).hexdigest()
    api, fake = make(tmp_path)
    fake.override["/v1/assets"] = (200, json.dumps({
        "ok": True, "assets": {
            "schema": "plasma.ppu.active-assets.v1",
            "state": "ACTIVE", "asset_set_sha256": sha,
            "ready": False, "fpga": "NOT_VERIFIED", "generation": 2,
        },
    }).encode())
    record = api.reconcile_bundle_assets(archive, fpga_load=False)
    assert record["result"] == "ALREADY_ACTIVE"
    assert record["asset_set_sha256"] == sha
    assert record["ready"] is False
    assert [item[1] for item in fake.calls] == ["/v1/assets"]


def test_console_asset_set_mismatch_uploads_whole_bundle_then_b2_b3(tmp_path):
    archive = b"complete-replacement-bundle-data"
    sha = hashlib.sha256(archive).hexdigest()
    fake = FakeBootstrapTransport(tmp_path)
    fake.override["/v1/assets"] = (200, json.dumps({
        "ok": True, "assets": {
            "schema": "plasma.ppu.active-assets.v1",
            "state": "EMPTY", "asset_set_sha256": None,
            "ready": False, "fpga": "NOT_VERIFIED",
        },
    }).encode())
    def routed(method, path, raw, headers):
        body = json.loads(raw) if raw is not None else None
        if path == "/v1/deployments":
            fake.calls.append((method, path, body))
            if "fpga_load" in body:
                receipt = _queued_b3_record(fake.upload_id, "e" * 32, sha,
                                            mode=body["mode"], fpga_load=body["fpga_load"])
                return 202, json.dumps({"ok": True, "deployment": receipt}).encode()
            return 200, json.dumps({"ok": True, "deployment":
                _admitted_bundle_record(fake.upload_id, "e"*32, sha=sha)}).encode()
        if path == "/v1/deployment":
            fake.calls.append((method, path, body))
            return 200, json.dumps({"ok": True, "deployment":
                _admitted_bundle_record(fake.upload_id, "e"*32, sha=sha)}).encode()
        return fake(method, path, raw, headers)
    api = client.BootstrapAPIClient(
        "https://ppu.example.test:18081", TOKEN,
        transport=AuthenticatedFakePPU(routed, credential=TOKEN, device_id=DEVICE),
    )
    result = api.reconcile_bundle_assets(archive, fpga_load=True)
    assert result["result"] == "B3_INSTALL_QUEUED"
    assert result["asset_set_sha256"] == sha
    assert result["ready"] is False and result["fpga"] == "QUEUED"
    assert result["b3"]["transaction_id"] == "d"*32
    assert server._upload_paths(fake.paths, fake.upload_id).committed.read_bytes() == archive
    sent = [body for _method, path, body in fake.calls if path == "/v1/deployments"]
    assert [set(body) for body in sent] == [
        {"kind", "upload_id", "authorization"},
        {"kind", "upload_id", "mode", "fpga_load", "authorization"},
    ]
    assert sent[1]["mode"] == "activate"
    assert sent[1]["fpga_load"] is True
    owner.verify(sent[0]["authorization"], credential=TOKEN, action="bundle.admit",
                 device_id=DEVICE, subject_sha256=sha, transaction_id=fake.upload_id)
    owner.verify(sent[1]["authorization"], credential=TOKEN, action="bundle.activate-fpga-load",
                 device_id=DEVICE, subject_sha256=sha, transaction_id="e" * 32)


@pytest.mark.parametrize("record", [
    {"schema": "plasma.ppu.active-assets.v1", "state": "ACTIVE",
     "asset_set_sha256": "bad", "ready": False},
    {"schema": "plasma.ppu.active-assets.v1", "state": "ACTIVE",
     "asset_set_sha256": "a"*64, "ready": True},
    {"schema": "plasma.ppu.active-assets.v1", "state": "EMPTY",
     "asset_set_sha256": "a"*64, "ready": False},
])
def test_console_untrusted_active_identity_denies_transfer(record, tmp_path):
    api, fake = make(tmp_path)
    fake.override["/v1/assets"] = (
        200, json.dumps({"ok": True, "assets": record}).encode(),
    )
    with pytest.raises(client.DeploymentOutcomeUnknown, match="ASSET_SET_STATUS_UNTRUSTED"):
        api.reconcile_bundle_assets(b"archive-bytes", fpga_load=False)
    assert [item[1] for item in fake.calls] == ["/v1/assets"]

@pytest.mark.parametrize("mutate", [
    lambda r: r["result"]["plan"]["owner_authorization"].__setitem__("status", "UNAUTHORIZED"),
    lambda r: r["result"]["plan"]["owner_authorization"].__setitem__("action", "bundle.install"),
    lambda r: r["result"]["plan"]["owner_authorization"].__setitem__("subject_sha256", "f" * 64),
    lambda r: r["result"]["plan"]["owner_authorization"].__setitem__("transaction_id", "f" * 32),
    lambda r: r["result"]["plan"]["owner_authorization"].__setitem__("mac", "0" * 64),
    lambda r: r["result"].__setitem__("owner_authorized", False),
    lambda r: r["result"]["plan"].__setitem__("authorization", {"status": "LOCAL_APPROVED"})
    or r["result"]["plan"].__delitem__("owner_authorization"),
])
def test_console_refuses_b2_receipt_without_owner_authorization(tmp_path, mutate):
    api, fake = make(tmp_path)
    uid, tx = "a" * 32, "e" * 32
    admission = _admitted_bundle_record(uid, tx)
    mutate(admission)
    fake.override["/v1/deployments"] = (
        200, json.dumps({"ok": True, "deployment": admission}).encode(),
    )
    with pytest.raises(client.DeploymentOutcomeUnknown,
                       match="API_ADMISSION_RECEIPT_UNKNOWN"):
        api.submit(kind="bundle", upload_id=uid, archive_sha256="a" * 64)
    assert [item[1] for item in fake.calls] == ["/v1/status", "/v1/deployments"]


def test_console_b2_requires_operator_chosen_sha_before_any_request(tmp_path):
    api, fake = make(tmp_path)
    for bad in (None, "A" * 64, "a" * 63):
        with pytest.raises(client.DeploymentAPIError, match="API_OWNER_ARCHIVE_SHA256_REQUIRED"):
            api.submit(kind="bundle", upload_id="a" * 32, archive_sha256=bad)
    assert fake.calls == []


@pytest.mark.parametrize("mode, action", [
    ("stage_only", "bundle.install"), ("activate", "bundle.activate"),
])
def test_console_fpga_b3_without_load_never_carries_the_load_authorization(tmp_path, mode, action):
    api, fake = make(tmp_path)
    upload_id, tx = "a" * 32, "e" * 32
    admitted = client.DeploymentSubmission(upload_id, tx, "admitted", "a" * 64)
    fake.override["/v1/deployment"] = (
        200, json.dumps({"ok": True, "deployment":
                         _admitted_bundle_record(upload_id, tx)}).encode())
    fake.override["/v1/deployments"] = (
        202, json.dumps({"ok": True, "deployment": _queued_b3_record(
            upload_id, tx, "a" * 64, mode=mode, fpga_load=False,
        )}).encode())
    result = api.install_bundle(admitted, mode=mode, fpga_load=False)
    assert result.state == "queued"
    body = fake.calls[-1][2]
    assert body["mode"] == mode
    assert body["fpga_load"] is False
    owner.verify(body["authorization"], credential=TOKEN, action=action,
                 device_id=DEVICE, subject_sha256="a" * 64, transaction_id=tx)


def test_console_no_fpga_standard_b3_explicitly_activates_without_hardware(tmp_path):
    api, fake = make(tmp_path)
    upload_id, tx = "a" * 32, "e" * 32
    admitted = client.DeploymentSubmission(upload_id, tx, "admitted", "a" * 64)
    fake.override["/v1/deployment"] = (
        200, json.dumps({"ok": True, "deployment":
                         _admitted_bundle_record(upload_id, tx, with_fpga=False)}).encode())
    fake.override["/v1/deployments"] = (
        202, json.dumps({"ok": True, "deployment": _queued_b3_record(
            upload_id, tx, "a" * 64, mode="activate", fpga_load=False,
        )}).encode())
    result = api.install_bundle(admitted, mode="activate", fpga_load=False)
    assert result.state == "queued"
    body = fake.calls[-1][2]
    assert body["mode"] == "activate"
    assert body["fpga_load"] is False
    owner.verify(body["authorization"], credential=TOKEN, action="bundle.activate",
                 device_id=DEVICE, subject_sha256="a" * 64, transaction_id=tx)


@pytest.mark.parametrize("answer,shown", [
    ({"code": "UPLOAD_STORAGE_INSUFFICIENT", "free_bytes": 5, "required_bytes": 9},
     "API_HTTP_REJECTED:409:UPLOAD_STORAGE_INSUFFICIENT:free_bytes=5:required_bytes=9"),
    ({"code": "UPLOAD_STORAGE_UNKNOWN", "free_bytes": None, "required_bytes": 9},
     "API_HTTP_REJECTED:409:UPLOAD_STORAGE_UNKNOWN:required_bytes=9"),
    ({"code": "UPLOAD_STORAGE_INSUFFICIENT", "free_bytes": "do not leak"},
     "API_HTTP_REJECTED:409:UPLOAD_STORAGE_INSUFFICIENT"),
    ({"code": "do not leak"}, "API_HTTP_REJECTED:409"),
    ({"code": ["do not leak"]}, "API_HTTP_REJECTED:409"),
])
def test_a_storage_refusal_shows_only_its_code_and_byte_counts(tmp_path: Path, answer, shown):
    api, fake = make(tmp_path)
    fake.override["/v1/status"] = (409, json.dumps(
        {"ok": False, "error": "bootstrap_request_rejected", "message": "do not leak", **answer}).encode())
    with pytest.raises(client.DeploymentAPIError) as exc:
        api.status()
    assert str(exc.value) == shown
