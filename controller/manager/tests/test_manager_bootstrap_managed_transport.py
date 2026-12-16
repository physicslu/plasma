from __future__ import annotations

from pathlib import Path

import pytest

from plasma_manager.bootstrap import (
    BootstrapCredentialStore,
    BootstrapEndpointError,
    BootstrapHttpClient,
    BootstrapManagerError,
    MANAGED_BOOTSTRAP_PATH_PREFIX,
    MANAGED_BOOTSTRAP_RUNTIME_GATEWAY_HOST_ENV,
    MANAGED_BOOTSTRAP_TRANSPORT,
    MANAGED_BOOTSTRAP_TRANSPORT_ENV,
    ManagerBootstrapCoordinator,
    bootstrap_endpoint_for_gateway,
)
from plasma_manager.config import PPURegistryEntry
from plasma_manager.registry import PPURegistryStore
from plasma_manager.shared_control import SharedControlError
from plasma_manager.verified_bootstrap import VerifiedManagerBootstrapCoordinator


DEVICE_ID = "ppu-device-0123456789abcdef"
TOKEN = "t" * 40
MANAGED_ORIGIN = "https://ppu-managed-lab.example"


def _managed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MANAGED_BOOTSTRAP_TRANSPORT_ENV, MANAGED_BOOTSTRAP_TRANSPORT)


def _registry(tmp_path: Path) -> PPURegistryStore:
    return PPURegistryStore(
        (PPURegistryEntry(endpoint=MANAGED_ORIGIN, alias="managed-ppu"),),
        tmp_path / "registry.json",
    )


def test_managed_transport_reuses_protected_https_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    _managed(monkeypatch)
    assert bootstrap_endpoint_for_gateway(MANAGED_ORIGIN) == MANAGED_ORIGIN
    with pytest.raises(BootstrapManagerError, match="protected HTTPS"):
        bootstrap_endpoint_for_gateway("http://10.42.0.2:18080")


def test_unknown_managed_transport_policy_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MANAGED_BOOTSTRAP_TRANSPORT_ENV, "future-unqualified-mode")
    with pytest.raises(BootstrapManagerError, match="unsupported Manager Bootstrap transport policy"):
        bootstrap_endpoint_for_gateway(MANAGED_ORIGIN)


class FakeRelay:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, str], bytes | None]] = []

    def relay(self, method, path, *, headers, body, timeout_s, max_response_bytes,
              extra_response_headers=frozenset()):
        self.calls.append((method, path, dict(headers), body))
        return (
            200,
            {"Content-Type": "application/json"},
            b'{"bootstrap":{"state":"bootstrap_ready"},"identity":{"device_id":"ppu-device-0123456789abcdef"}}',
        )


def test_managed_http_client_projects_only_through_fixed_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    _managed(monkeypatch)
    client = BootstrapHttpClient(MANAGED_ORIGIN, 2.0)
    relay = FakeRelay()
    client.client = relay  # type: ignore[assignment]

    status, payload = client.status()

    assert status == 200
    assert payload["bootstrap"]["state"] == "bootstrap_ready"
    assert relay.calls == [
        (
            "GET",
            f"{MANAGED_BOOTSTRAP_PATH_PREFIX}/v1/status",
            {"Accept": "application/json"},
            None,
        )
    ]


class FakeBootstrapClient:
    instances: list["FakeBootstrapClient"] = []

    def __init__(self, endpoint: str, timeout_s: float):
        self.endpoint = endpoint
        self.timeout_s = timeout_s
        self.calls: list[tuple[str, str | None, dict[str, object] | None]] = []
        self.__class__.instances.append(self)

    def status(self, credential=None, device_id=None):
        self.calls.append(("status", credential, device_id))
        return 200, {
            "bootstrap": {"state": "bootstrap_ready"},
            "identity": {"device_id": DEVICE_ID},
            "runtime": {"state": "runtime_active"},
            "capabilities": {"runtime_deployment": True, "fpga_update": False},
        }

    def create_upload(self, token, device_id, body):
        self.calls.append(("create_upload", token, dict(body)))
        return 201, {"ok": True}

    def append_chunk(self, token, device_id, upload_id, body):
        self.calls.append(("append_chunk", token, {"upload_id": upload_id, **dict(body)}))
        return 200, {"ok": True}

    def commit_upload(self, token, device_id, upload_id):
        self.calls.append(("commit_upload", token, {"upload_id": upload_id}))
        return 200, {"ok": True}

    def start_deployment(self, token, device_id, body):
        self.calls.append(("start_deployment", token, dict(body)))
        return 202, {"ok": True, "deployment": {"state": "queued"}}


def test_managed_coordinator_keeps_public_reachability_separate_from_device_bind_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeBootstrapClient.instances.clear()
    _managed(monkeypatch)
    monkeypatch.setenv(MANAGED_BOOTSTRAP_RUNTIME_GATEWAY_HOST_ENV, "10.42.0.2")
    coordinator = VerifiedManagerBootstrapCoordinator(
        _registry(tmp_path),
        BootstrapCredentialStore(tmp_path / "bootstrap-credentials.json"),
        2.0,
        client_factory=FakeBootstrapClient,
    )

    before = coordinator.status("managed-ppu")
    assert before["bootstrap_endpoint_policy"] == MANAGED_BOOTSTRAP_TRANSPORT
    assert FakeBootstrapClient.instances[-1].endpoint == MANAGED_ORIGIN

    coordinator.credentials.set("managed-ppu", DEVICE_ID, TOKEN)   # enrolled (LOM-P2A-2)
    status, _ = coordinator.start_deployment(
        "managed-ppu",
        {
            "upload_id": "a" * 32,
            "archive_sha256": "b" * 64,
        },
    )

    assert status == 202
    client = FakeBootstrapClient.instances[-1]
    assert client.endpoint == MANAGED_ORIGIN
    operation, token, body = client.calls[-1]
    assert operation == "start_deployment"
    assert token == TOKEN
    assert body is not None
    authorization = body.pop("authorization")
    assert body == {"upload_id": "a" * 32, "gateway_host": "10.42.0.2"}
    assert (authorization["action"], authorization["subject_sha256"]) == ("runtime.deploy", "b" * 64)


def test_managed_deployment_requires_manager_owned_private_runtime_gateway_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeBootstrapClient.instances.clear()
    _managed(monkeypatch)
    coordinator = VerifiedManagerBootstrapCoordinator(
        _registry(tmp_path),
        BootstrapCredentialStore(tmp_path / "bootstrap-credentials.json"),
        2.0,
        client_factory=FakeBootstrapClient,
    )
    coordinator.credentials.set("managed-ppu", DEVICE_ID, TOKEN)   # enrolled (LOM-P2A-2)

    with pytest.raises(BootstrapManagerError, match="unsupported Manager deployment fields"):
        coordinator.start_deployment("managed-ppu", {
            "upload_id": "a" * 32, "ppu_id": "managed-ppu-01"})
    for value in (None, "127.0.0.1", "0.0.0.0", "ppu-managed-lab.example"):
        if value is None:
            monkeypatch.delenv(MANAGED_BOOTSTRAP_RUNTIME_GATEWAY_HOST_ENV, raising=False)
        else:
            monkeypatch.setenv(MANAGED_BOOTSTRAP_RUNTIME_GATEWAY_HOST_ENV, value)
        with pytest.raises(BootstrapManagerError, match="runtime Gateway host"):
            coordinator.start_deployment(
                "managed-ppu",
                {
                    "upload_id": "a" * 32,
                },
            )


@pytest.mark.parametrize("upstream, verdict", [(401, "REJECTED"), (503, "UNAVAILABLE")])
def test_authenticated_status_refusal_classification(tmp_path, monkeypatch, upstream, verdict):
    _managed(monkeypatch)

    class RefusingClient(FakeBootstrapClient):
        def status(self, credential=None, device_id=None):
            if credential is not None:
                return upstream, {"ok": False}
            return super().status(credential, device_id)

    coordinator = VerifiedManagerBootstrapCoordinator(
        _registry(tmp_path), BootstrapCredentialStore(tmp_path / "credentials.json"),
        2.0, client_factory=RefusingClient)
    coordinator.credentials.set("managed-ppu", DEVICE_ID, TOKEN)
    pairing = coordinator.status("managed-ppu")["pairing"]
    assert pairing["authentication"] == verdict
    assert pairing["device_authenticated"] is False


def test_authenticated_status_timeout_after_public_read(tmp_path, monkeypatch):
    _managed(monkeypatch)

    class TimingOutClient(FakeBootstrapClient):
        def status(self, credential=None, device_id=None):
            if credential is not None:
                raise BootstrapManagerError("/v1/status request failed: timed out")
            return super().status(credential, device_id)

    coordinator = VerifiedManagerBootstrapCoordinator(
        _registry(tmp_path), BootstrapCredentialStore(tmp_path / "credentials.json"),
        2.0, client_factory=TimingOutClient)
    coordinator.credentials.set("managed-ppu", DEVICE_ID, TOKEN)
    pairing = coordinator.status("managed-ppu")["pairing"]
    assert pairing["authentication"] == "UNAVAILABLE"
    assert pairing["device_match"] is False


@pytest.mark.parametrize("managed", [False, True])
def test_mixed_registry_transport_refusal_is_target_local(tmp_path, monkeypatch, managed):
    if managed:
        _managed(monkeypatch)
    else:
        monkeypatch.delenv(MANAGED_BOOTSTRAP_TRANSPORT_ENV, raising=False)
    good = MANAGED_ORIGIN if managed else "http://127.0.0.1:18080"
    bad = "http://127.0.80.2:18080" if managed else MANAGED_ORIGIN
    registry = PPURegistryStore((
        PPURegistryEntry(endpoint=good, alias="healthy"),
        PPURegistryEntry(endpoint=bad, alias="incompatible"),
        PPURegistryEntry(endpoint="http://192.0.2.1:18080", alias="offline"),
    ), tmp_path / "registry.json")
    credentials = BootstrapCredentialStore(tmp_path / "credentials.json")
    credentials.set("healthy", DEVICE_ID, TOKEN)
    credentials.set("incompatible", DEVICE_ID, TOKEN)
    FakeBootstrapClient.instances.clear()
    coordinator = VerifiedManagerBootstrapCoordinator(
        registry, credentials, 2.0, client_factory=FakeBootstrapClient,
    )
    coordinator.shared_control_check()
    assert not FakeBootstrapClient.instances  # shared check performs no PPU I/O
    assert coordinator.status("healthy")["pairing"]["device_authenticated"] is True
    count = len(FakeBootstrapClient.instances)
    with pytest.raises(BootstrapEndpointError):
        coordinator.status("incompatible")
    with pytest.raises(BootstrapEndpointError):
        coordinator.assets("incompatible")
    assert len(FakeBootstrapClient.instances) == count
    monkeypatch.setenv(MANAGED_BOOTSTRAP_TRANSPORT_ENV, "invalid-global-policy")
    with pytest.raises(SharedControlError, match="BOOTSTRAP_SHARED_AUTHORITY"):
        coordinator.shared_control_check()


def test_shared_credential_store_failure_remains_global(tmp_path, monkeypatch):
    coordinator = ManagerBootstrapCoordinator(
        _registry(tmp_path), BootstrapCredentialStore(tmp_path / "credentials.json"), 2.0,
    )
    def fail(_alias):
        raise OSError("fixture storage failure")
    monkeypatch.setattr(coordinator.credentials, "public_state", fail)
    with pytest.raises(SharedControlError, match="BOOTSTRAP_SHARED_AUTHORITY_OSError"):
        coordinator.shared_control_check()
