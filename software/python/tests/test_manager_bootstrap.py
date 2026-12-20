from __future__ import annotations

import json
from pathlib import Path

import pytest

from plasma_manager.bootstrap import (
    BootstrapCredentialError,
    BootstrapCredentialStore,
    BootstrapManagerError,
    ManagerBootstrapCoordinator,
    bootstrap_endpoint_for_gateway,
)
from plasma_manager.config import PPURegistryEntry
from plasma_manager.registry import PPURegistryStore
from plasma_manager.verified_bootstrap import VerifiedManagerBootstrapCoordinator

DEVICE_ID = "ppu-device-0123456789abcdef"
TOKEN = "t" * 40


def _registry(tmp_path: Path):
    return PPURegistryStore(
        (PPURegistryEntry(endpoint="http://192.168.2.99:18080", alias="z2"),),
        tmp_path / "registry.json",
    )


def test_bootstrap_endpoint_is_derived_without_changing_gateway_registry_semantics():
    assert bootstrap_endpoint_for_gateway("http://192.168.2.99:18080") == "http://192.168.2.99:18081"
    assert bootstrap_endpoint_for_gateway("http://ppu-a.local:18080") == "http://ppu-a.local:18081"
    with pytest.raises(BootstrapManagerError, match="private HTTP"):
        bootstrap_endpoint_for_gateway("https://ppu-a.example:18080")


def test_credentials_are_separate_0600_state_and_never_exposed(tmp_path: Path):
    path = tmp_path / "bootstrap-credentials.json"
    store = BootstrapCredentialStore(path)
    store.set("z2", DEVICE_ID, TOKEN)
    assert path.stat().st_mode & 0o777 == 0o600
    assert store.credential_for("z2") == (DEVICE_ID, TOKEN)
    state = store.public_state("z2")
    assert state["paired"] is True
    assert state["device_id"] == DEVICE_ID
    assert "token" not in state
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["credentials"]["z2"]["token"] == TOKEN


def test_device_bound_credential_rejects_alias_reuse_for_another_appliance(tmp_path: Path):
    store = BootstrapCredentialStore(tmp_path / "bootstrap-credentials.json")
    store.set("z2", DEVICE_ID, TOKEN)

    class OtherAppliance(FakeBootstrapClient):
        def status(self, credential=None, device_id=None):
            _status, payload = super().status(credential, device_id)
            payload["identity"] = {"device_id": "ppu-device-fedcba9876543210"}
            return 200, payload

    coordinator = ManagerBootstrapCoordinator(
        _registry(tmp_path), store, 2.0, client_factory=OtherAppliance)
    with pytest.raises(BootstrapCredentialError, match="different Bootstrap device_id"):
        coordinator.create_upload("z2", {"size": 1, "sha256": "0" * 64})
    assert not any(call[0] == "create_upload" for call in OtherAppliance.instances[-1].calls)


def test_insecure_credential_permissions_fail_closed(tmp_path: Path):
    path = tmp_path / "bootstrap-credentials.json"
    path.write_text(json.dumps({
        "schema_version": 1,
        "credentials": {"z2": {"device_id": DEVICE_ID, "token": TOKEN, "updated_at": "now"}},
    }), encoding="utf-8")
    path.chmod(0o644)
    with pytest.raises(BootstrapCredentialError, match="0600"):
        BootstrapCredentialStore(path)


class FakeBootstrapClient:
    instances = []

    def __init__(self, endpoint: str, timeout_s: float):
        self.endpoint = endpoint
        self.timeout_s = timeout_s
        self.calls = []
        self.__class__.instances.append(self)

    def status(self, credential=None, device_id=None):
        self.calls.append(("status", credential, device_id))
        return 200, {
            "bootstrap": {"state": "bootstrap_ready"},
            "identity": {"device_id": DEVICE_ID},
            "runtime": {"state": "runtime_absent"},
            "capabilities": {"runtime_deployment": True, "fpga_update": False, "contracts": {
                "bootstrap_api": 1, "job_fpga_resolution": 1, "runtime_deploy_authorization": 1}},
        }

    def create_upload(self, token, device_id, body):
        self.calls.append(("create_upload", token, dict(body)))
        return 201, {"ok": True, "upload": {"upload_id": "a" * 32}}

    def append_chunk(self, token, device_id, upload_id, body):
        self.calls.append(("append_chunk", token, {"upload_id": upload_id, **dict(body)}))
        return 200, {"ok": True}

    def commit_upload(self, token, device_id, upload_id):
        self.calls.append(("commit_upload", token, {"upload_id": upload_id}))
        return 200, {"ok": True}

    def start_deployment(self, token, device_id, body):
        self.calls.append(("start_deployment", token, dict(body)))
        return 202, {"ok": True, "deployment": {"state": "queued"}}


def test_upload_chunks_do_not_each_read_the_maced_status(tmp_path: Path):
    """DEP-B T08: a status (Platform Inventory) per MiB starved the PPU. The
    upload is opened and committed under a MACed status proof; each chunk is
    authenticated by its own device/generation-bound request and response MAC."""
    FakeBootstrapClient.instances.clear()
    coordinator = VerifiedManagerBootstrapCoordinator(
        _registry(tmp_path), BootstrapCredentialStore(tmp_path / "credentials.json"), 2.0,
        client_factory=FakeBootstrapClient,
    )
    coordinator.credentials.set("z2", DEVICE_ID, TOKEN)
    coordinator.create_upload("z2", {"size": 3, "sha256": "0" * 64})
    for offset in range(3):
        coordinator.append_chunk("z2", "a" * 32, {"offset": offset, "data_base64": "AA==",
                                                   "sha256": "0" * 64})
    coordinator.commit_upload("z2", "a" * 32)
    kinds = [call[0] for client in FakeBootstrapClient.instances for call in client.calls]
    assert kinds == ["status", "create_upload", "append_chunk", "append_chunk", "append_chunk",
                     "status", "commit_upload"]


def test_manager_owns_bootstrap_target_and_secret_after_enrollment(tmp_path: Path):
    FakeBootstrapClient.instances.clear()
    coordinator = VerifiedManagerBootstrapCoordinator(
        _registry(tmp_path), BootstrapCredentialStore(tmp_path / "credentials.json"), 2.0,
        client_factory=FakeBootstrapClient,
    )
    before = coordinator.status("z2")
    assert before["pairing"]["paired"] is False
    assert before["bootstrap_endpoint_policy"] == "z2-ps-same-host:18081"
    assert FakeBootstrapClient.instances[-1].endpoint == "http://192.168.2.99:18081"
    coordinator.credentials.set("z2", DEVICE_ID, TOKEN)        # local enrollment result
    paired = coordinator.status("z2")
    assert paired["pairing"]["paired"] is True
    assert TOKEN not in json.dumps(paired)
    status, _ = coordinator.create_upload("z2", {"size": 123, "sha256": "0" * 64})
    assert status == 201
    call = FakeBootstrapClient.instances[-1].calls[-1]
    assert call[0] == "create_upload"
    assert call[1] == TOKEN


def test_unpaired_mutation_fails_before_authenticated_ppu_request(tmp_path: Path):
    FakeBootstrapClient.instances.clear()
    coordinator = ManagerBootstrapCoordinator(
        _registry(tmp_path), BootstrapCredentialStore(tmp_path / "credentials.json"), 2.0,
        client_factory=FakeBootstrapClient,
    )
    with pytest.raises(BootstrapCredentialError, match="not enrolled"):
        coordinator.create_upload("z2", {"size": 1, "sha256": "0" * 64})
    # Fails from local credential state before any PPU request is made.
    assert FakeBootstrapClient.instances == []


@pytest.mark.parametrize("contracts", [None, {}, {"bootstrap_api": 2, "job_fpga_resolution": 1},
                                      {"bootstrap_api": True, "job_fpga_resolution": 1},
                                      {"bootstrap_api": 1, "job_fpga_resolution": 1,
                                       "runtime_deploy_authorization": None},
                                      {"bootstrap_api": 1, "job_fpga_resolution": 1,
                                       "runtime_deploy_authorization": True},
                                      {"bootstrap_api": 1, "job_fpga_resolution": 1,
                                       "runtime_deploy_authorization": 2}])
def test_incompatible_interface_contract_refused_before_b1(tmp_path, contracts):
    class Incompatible(FakeBootstrapClient):
        def status(self, credential=None, device_id=None):
            status, payload = super().status(credential, device_id)
            payload["capabilities"]["contracts"] = contracts
            return status, payload
    store = BootstrapCredentialStore(tmp_path / "credentials.json")
    store.set("z2", DEVICE_ID, TOKEN)
    coordinator = ManagerBootstrapCoordinator(_registry(tmp_path), store, 2.0, client_factory=Incompatible)
    status, response = coordinator.create_upload("z2", {"size": 1, "sha256": "0" * 64})
    assert status == 409 and response["error"]["code"] == "PPU_INTERFACE_CONTRACT_INCOMPATIBLE"
    assert not any(call[0] == "create_upload" for call in Incompatible.instances[-1].calls)


@pytest.mark.parametrize("advertised", [True, False])
def test_update_refuses_reentered_identity_but_first_install_preserves_inputs(tmp_path, advertised):
    class Installed(FakeBootstrapClient):
        def status(self, credential=None, device_id=None):
            status, payload = super().status(credential, device_id)
            payload["runtime"]["state"] = "runtime_active"
            if not advertised:
                del payload["capabilities"]["contracts"]["runtime_deploy_authorization"]
            return status, payload
    store = BootstrapCredentialStore(tmp_path / "credentials.json")
    store.set("z2", DEVICE_ID, TOKEN)
    coordinator = ManagerBootstrapCoordinator(_registry(tmp_path), store, 2.0, client_factory=Installed)
    status, _ = coordinator.create_upload("z2", {"size": 1, "sha256": "b" * 64})
    assert status == 201
    with pytest.raises(BootstrapManagerError, match="unsupported Manager deployment fields"):
        coordinator.start_deployment("z2", {"upload_id": "a" * 32, "ppu_id": "untrusted"})
    with pytest.raises(BootstrapManagerError, match="archive_sha256 is invalid"):
        coordinator.start_deployment("z2", {"upload_id": "a" * 32})
    status, _ = coordinator.start_deployment("z2", {"upload_id": "a" * 32, "archive_sha256": "b" * 64})
    assert status == 202
    sent = Installed.instances[-1].calls[-1][2]
    assert set(sent) == {"upload_id", "gateway_host", "authorization"}
    # #1817 P1: the Runtime release carries the paired owner's operation.
    assert sent["authorization"]["action"] == "runtime.deploy"
    assert sent["authorization"]["subject_sha256"] == "b" * 64
    assert sent["authorization"]["transaction_id"] == "a" * 32
