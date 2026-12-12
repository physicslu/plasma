from __future__ import annotations

import json
import base64
import hashlib
from unittest.mock import patch
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from plasma_manager.bootstrap_server import BootstrapPlasmaManagerHandler
from plasma_manager.config import ManagerConfig
from plasma_manager.registry import PPURegistryStore
from plasma_manager.server import PPUOperationGate


class FakePoller:
    def __init__(
        self,
        *,
        active: bool = False,
        observation_state: str = "current",
        include_ppu: bool = True,
        gateway_live: bool = True,
        identity_conflict: bool = False,
        errors: list[str] | None = None,
    ) -> None:
        self.active = active
        self.observation_state = observation_state
        self.include_ppu = include_ppu
        self.gateway_live = gateway_live
        self.identity_conflict = identity_conflict
        self.errors = [] if errors is None else errors

    def snapshot(self):
        ppus = []
        if self.include_ppu:
            ppus.append({
                "alias": "z2",
                "gateway_live": self.gateway_live,
                "observation": {"state": self.observation_state},
                "identity_conflict": self.identity_conflict,
                "errors": self.errors,
                "sites": [{
                    "state": "running" if self.active else "ready",
                    "current_job_id": "job-1" if self.active else None,
                }],
            })
        return {"ok": True, "ppus": ppus}


class FakeBootstrapCoordinator:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, object]] = []
        self.paired = False
        self.runtime_state = "runtime_active"
        self.runtime_release_id = "release-1"
        self.deployment_state: str | None = None
        self.upload_digest = None
        self.restart_state = "not_required"
        self.record_available = True
        self.runtime_deployment_state = None
        self.display_deployment = None

    def status(self, alias: str):
        self.calls.append(("status", alias, None))
        return {
            "ok": True,
            "ppu_alias": alias,
            "pairing": {"paired": self.paired, "device_match": True,
                        "device_authenticated": self.paired},
            "bootstrap": {
                "bootstrap": {"state": "bootstrap_ready",
                              "installed_software_release_id": self.runtime_release_id,
                              "running_software_release_id": self.runtime_release_id},
                "identity": {"device_id": "ppu-device-0123456789abcdef"},
                "runtime": {"state": self.runtime_state, "release_id": self.runtime_release_id},
                "runtime_deployment": self.runtime_deployment_state,
                "bootstrap_restart": {"state": self.restart_state,
                    "api_transaction_id": "b" * 32, "release_id": "release-1",
                    "coordinator_transaction_id": "c" * 32},
                "capabilities": {"runtime_deployment": True, "fpga_update": False},
                "deployment": (
                    self.display_deployment if self.display_deployment is not None
                    else self.deployment_record(alias)
                    if self.deployment_state is not None
                    else None
                ),
            },
        }

    def deployment_record(self, alias: str):
        self.calls.append(("deployment_record", alias, None))
        if not self.record_available:
            raise OSError("disconnected")
        if self.deployment_state is None:
            return None
        return {"state": self.deployment_state, "upload_id": "a" * 32,
                "transaction_id": "b" * 32,
                "result": {"result": "PASS", "kit_release_id": "release-1",
                           "coordinator_receipt": {"coordinator_transaction_id": "c" * 32}},
                "bootstrap_restart": {"state": self.restart_state,
                    "api_transaction_id": "b" * 32, "release_id": "release-1",
                    "coordinator_transaction_id": "c" * 32}}

    def enrollment(self, alias: str, body):
        self.calls.append(("enrollment", alias, dict(body)))
        self.paired = True
        return {"ok": True, "ppu_alias": alias, "state": "ENROLLED", "pairing": {"paired": True}}

    def create_upload(self, alias: str, body):
        self.calls.append(("create_upload", alias, dict(body)))
        self.upload_digest = body["sha256"]
        return 201, {"ok": True, "upload": {"upload_id": "a" * 32}}

    def append_chunk(self, alias: str, upload_id: str, body):
        self.calls.append(("append_chunk", alias, {"upload_id": upload_id, **dict(body)}))
        return 200, {"ok": True, "upload": {"received_bytes": body["offset"] + len(base64.b64decode(body["data_base64"]))}}

    def commit_upload(self, alias: str, upload_id: str):
        self.calls.append(("commit_upload", alias, upload_id))
        return 200, {"ok": True, "upload": {"state": "committed", "sha256": self.upload_digest}}

    def start_deployment(self, alias: str, body):
        self.calls.append(("start_deployment", alias, dict(body)))
        self.deployment_state = "queued"
        return 202, {"ok": True, "deployment": {"state": "queued", "upload_id": body["upload_id"], "transaction_id": "b" * 32}}


class FakeRuntimeClient:
    calls: list[dict] = []

    def __init__(self, endpoint: str, timeout_s: float) -> None:
        self.endpoint = endpoint
        self.timeout_s = timeout_s

    def ps_loopback(self, body: dict, *, timeout_s: float):
        self.__class__.calls.append({"endpoint": self.endpoint, "body": dict(body), "timeout_s": timeout_s})
        return 200, {
            "ok": True,
            "diagnostic_protocol_version": "1",
            "loopback": {
                "endpoint": "ps",
                "source": "ps",
                "test_id": body["test_id"],
                "sequence": body["sequence"],
                "transform": "echo",
                "pattern": body["pattern"],
                "seed": body["seed"],
                "payload_length": body["payload_length"],
                "tx_crc32": body["tx_crc32"],
                "rx_crc32": body["tx_crc32"],
                "ppu_rtt_ms": 1.25,
            },
            "payload_base64": body["payload_base64"],
        }

    def openocd_control_plane(self, body: dict, *, timeout_s: float):
        self.__class__.calls.append({"endpoint": self.endpoint, "body": dict(body), "timeout_s": timeout_s})
        return 200, {
            "ok": True,
            "result": "PASS",
            "site_id": body["site_id"],
            "openocd_version": "0.12.0",
            "runtime_id": "0.12.0-9ea7f3d647c8",
            "process_state": "stopped",
            "tcl_rpc_state": "pass",
            "rpc_scope": "loopback",
            "architecture": "armv7l",
            "worker_generation": 1,
            "latency_ms": 2.0,
            "execution_capability": "openocd-control-plane-only",
            "hardware_runtime_ready": False,
        }


class ManagerBootstrapRestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        root = Path(self.temp.name)
        self.registry = PPURegistryStore((), root / "registry.json")
        self.registry.add(alias="z2", endpoint="http://192.168.2.99:18080")
        self.coordinator = FakeBootstrapCoordinator()
        FakeRuntimeClient.calls.clear()
        self.previous = (
            BootstrapPlasmaManagerHandler.config,
            BootstrapPlasmaManagerHandler.registry_store,
            BootstrapPlasmaManagerHandler.poller,
            BootstrapPlasmaManagerHandler.bootstrap_coordinator,
            BootstrapPlasmaManagerHandler.runtime_client_factory,
            BootstrapPlasmaManagerHandler.operation_gate,
        )
        BootstrapPlasmaManagerHandler.config = ManagerConfig(registry_state_path=root / "registry.json")
        BootstrapPlasmaManagerHandler.registry_store = self.registry
        BootstrapPlasmaManagerHandler.poller = FakePoller()
        BootstrapPlasmaManagerHandler.bootstrap_coordinator = self.coordinator
        BootstrapPlasmaManagerHandler.runtime_client_factory = FakeRuntimeClient
        BootstrapPlasmaManagerHandler.operation_gate = PPUOperationGate()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), BootstrapPlasmaManagerHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        (
            BootstrapPlasmaManagerHandler.config,
            BootstrapPlasmaManagerHandler.registry_store,
            BootstrapPlasmaManagerHandler.poller,
            BootstrapPlasmaManagerHandler.bootstrap_coordinator,
            BootstrapPlasmaManagerHandler.runtime_client_factory,
            BootstrapPlasmaManagerHandler.operation_gate,
        ) = self.previous
        self.temp.cleanup()

    def request(self, method: str, path: str, body=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        payload = None if body is None else json.dumps(body)
        headers = {"Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        connection.request(method, path, body=payload, headers=headers)
        response = connection.getresponse()
        data = json.loads(response.read())
        connection.close()
        return response.status, data

    def prepare_upload(self, *, commit=True):
        digest = hashlib.sha256(b"abc").hexdigest()
        status, _ = self.request("POST", "/api/registry/z2/bootstrap/uploads", {"size": 3, "sha256": digest})
        self.assertEqual(status, 201)
        status, _ = self.request("POST", "/api/registry/z2/bootstrap/uploads/" + "a" * 32 + "/chunks",
                                 {"offset": 0, "data_base64": "YWJj", "sha256": digest})
        self.assertEqual(status, 200)
        if commit:
            status, _ = self.request("POST", "/api/registry/z2/bootstrap/uploads/" + "a" * 32 + "/commit", {"action": "commit"})
            self.assertEqual(status, 200)

    @staticmethod
    def loopback_body(endpoint: str = "ps") -> dict:
        return {
            "endpoint": endpoint,
            "test_id": "platform-loopback",
            "sequence": 1,
            "pattern": "zero",
            "seed": "",
            "payload_length": 1,
            "payload_base64": "AA==",
            "tx_crc32": "d202ef8d",
            "timeout_ms": 5000,
        }

    def assert_platform_loopback_passes(self) -> None:
        self.coordinator.paired = True
        status, payload = self.request(
            "POST",
            "/api/registry/z2/bootstrap/ps-loopback",
            self.loopback_body(),
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["loopback"]["source"], "ps")
        self.assertEqual(payload["manager"]["context"], "platform")
        self.assertEqual(payload["manager"]["relay"], "platform-maintenance")
        self.assertEqual(payload["manager"]["ppu_alias"], "z2")
        self.assertEqual(FakeRuntimeClient.calls[-1]["body"], self.loopback_body())

    def test_pending_ppu_can_read_bootstrap_before_runtime_exists(self) -> None:
        status, payload = self.request("GET", "/api/registry/z2/bootstrap")
        self.assertEqual(status, 200)
        self.assertEqual(payload["bootstrap"]["runtime"]["state"], "runtime_active")
        self.assertEqual(self.coordinator.calls, [("status", "z2", None)])

    def test_pending_ppu_can_enroll_without_being_commissioned(self) -> None:
        token = "a" * 64
        status, payload = self.request("POST", "/api/registry/z2/bootstrap/enrollment",
                                       {"entry": "ticket", "ticket": token})
        self.assertEqual(status, 200)
        self.assertTrue(payload["pairing"]["paired"])
        self.assertEqual(self.coordinator.calls[-1],
                         ("enrollment", "z2", {"entry": "ticket", "ticket": token}))

    def test_commissioned_ppu_can_enroll_before_entering_maintenance(self) -> None:
        self.registry.set_lifecycle("z2", "commissioned")
        token = "a" * 64
        status, payload = self.request("POST", "/api/registry/z2/bootstrap/enrollment",
                                       {"entry": "ticket", "ticket": token})
        self.assertEqual(status, 200)
        self.assertTrue(payload["pairing"]["paired"])
        self.assertEqual(self.coordinator.calls[-1],
                         ("enrollment", "z2", {"entry": "ticket", "ticket": token}))

    def test_enrollment_is_not_blocked_by_active_execution_because_it_does_not_mutate_runtime(self) -> None:
        self.registry.set_lifecycle("z2", "commissioned")
        BootstrapPlasmaManagerHandler.poller = FakePoller(active=True)
        token = "a" * 64
        status, payload = self.request("POST", "/api/registry/z2/bootstrap/enrollment",
                                       {"entry": "ticket", "ticket": token})
        self.assertEqual(status, 200)
        self.assertTrue(payload["pairing"]["paired"])
        self.assertEqual(self.coordinator.calls[-1],
                         ("enrollment", "z2", {"entry": "ticket", "ticket": token}))

    def test_platform_ps_loopback_requires_platform_pairing(self) -> None:
        status, payload = self.request(
            "POST",
            "/api/registry/z2/bootstrap/ps-loopback",
            self.loopback_body(),
        )
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "controller_enrollment_required")
        self.assertEqual(FakeRuntimeClient.calls, [])

    def test_pending_ppu_can_run_platform_ps_loopback(self) -> None:
        self.assert_platform_loopback_passes()

    def test_disabled_ppu_can_run_platform_ps_loopback(self) -> None:
        self.registry.set_lifecycle("z2", "commissioned")
        self.registry.set_lifecycle("z2", "disabled")
        self.assert_platform_loopback_passes()

    def test_commissioned_ppu_can_run_platform_ps_loopback(self) -> None:
        self.registry.set_lifecycle("z2", "commissioned")
        self.assert_platform_loopback_passes()

    def test_platform_ps_loopback_is_not_blocked_by_active_execution(self) -> None:
        self.registry.set_lifecycle("z2", "commissioned")
        BootstrapPlasmaManagerHandler.poller = FakePoller(active=True)
        self.assert_platform_loopback_passes()

    def test_platform_ps_loopback_rejects_non_ps_endpoint(self) -> None:
        self.coordinator.paired = True
        status, payload = self.request(
            "POST",
            "/api/registry/z2/bootstrap/ps-loopback",
            self.loopback_body("pl"),
        )
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "unsupported_endpoint")
        self.assertEqual(FakeRuntimeClient.calls, [])

    def test_platform_openocd_control_plane_requires_platform_pairing(self) -> None:
        status, payload = self.request(
            "POST",
            "/api/registry/z2/bootstrap/openocd-control-plane",
            {"site_id": 1, "timeout_ms": 5000},
        )
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "controller_enrollment_required")
        self.assertEqual(FakeRuntimeClient.calls, [])

    def test_pending_ppu_can_run_platform_openocd_control_plane(self) -> None:
        self.coordinator.paired = True
        status, payload = self.request(
            "POST",
            "/api/registry/z2/bootstrap/openocd-control-plane",
            {"site_id": 1, "timeout_ms": 5000},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["result"], "PASS")
        self.assertEqual(payload["manager"]["context"], "platform")
        self.assertEqual(payload["manager"]["relay"], "platform-maintenance")
        self.assertEqual(payload["execution_capability"], "openocd-control-plane-only")
        self.assertIs(payload["hardware_runtime_ready"], False)
        self.assertEqual(FakeRuntimeClient.calls[-1]["body"], {"site_id": 1, "timeout_ms": 5000})

    def test_platform_openocd_control_plane_rejects_extra_tcl_surface(self) -> None:
        self.coordinator.paired = True
        status, payload = self.request(
            "POST",
            "/api/registry/z2/bootstrap/openocd-control-plane",
            {"site_id": 1, "timeout_ms": 5000, "command": "shutdown"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "invalid_request")
        self.assertEqual(FakeRuntimeClient.calls, [])

    def test_runtime_absent_first_install_does_not_require_programming_registration_or_fleet_idle(self) -> None:
        self.coordinator.runtime_state = "runtime_absent"
        BootstrapPlasmaManagerHandler.poller = FakePoller(include_ppu=False)
        status, payload = self.request("POST", "/api/registry/z2/bootstrap/uploads", {"size": 3, "sha256": "0" * 64})
        self.assertEqual(status, 201)
        self.assertTrue(payload["ok"])
        self.assertEqual(self.coordinator.calls[-1][0], "create_upload")

    def test_runtime_active_requires_current_trusted_idle_independent_of_registration(self) -> None:
        cases = [
            FakePoller(include_ppu=False),
            FakePoller(observation_state="stale"),
            FakePoller(gateway_live=False),
            FakePoller(identity_conflict=True),
            FakePoller(errors=["gateway_unreachable"]),
            FakePoller(active=True),
        ]
        for lifecycle in ("pending", "commissioned", "disabled"):
            if lifecycle == "commissioned":
                self.registry.set_lifecycle("z2", "commissioned")
            elif lifecycle == "disabled":
                if self.registry.record_by_alias("z2").lifecycle != "commissioned":
                    self.registry.set_lifecycle("z2", "commissioned")
                self.registry.set_lifecycle("z2", "disabled")
            else:
                # Each subtest needs pending; reset through a fresh registry record.
                self.registry.remove("z2")
                self.registry.add(alias="z2", endpoint="http://192.168.2.99:18080")
            for poller in cases:
                with self.subTest(lifecycle=lifecycle, poller=poller.__dict__):
                    BootstrapPlasmaManagerHandler.poller = poller
                    before = len(self.coordinator.calls)
                    status, payload = self.request("POST", "/api/registry/z2/bootstrap/uploads", {"size": 3, "sha256": "0" * 64})
                    self.assertEqual(status, 409)
                    self.assertIn(payload["error"]["code"], {"ppu_idle_state_unproven", "ppu_busy"})
                    self.assertNotIn("create_upload", [call[0] for call in self.coordinator.calls[before:]])

    def test_commissioned_ppu_with_current_trusted_idle_observation_can_upgrade(self) -> None:
        self.registry.set_lifecycle("z2", "commissioned")
        BootstrapPlasmaManagerHandler.poller = FakePoller()
        status, payload = self.request("POST", "/api/registry/z2/bootstrap/uploads", {"size": 3, "sha256": "0" * 64})
        self.assertEqual(status, 201)
        self.assertTrue(payload["ok"])
        self.assertEqual(self.coordinator.calls[-1][0], "create_upload")

    def test_disabled_ppu_with_current_trusted_idle_observation_can_upgrade(self) -> None:
        self.registry.set_lifecycle("z2", "commissioned")
        self.registry.set_lifecycle("z2", "disabled")
        BootstrapPlasmaManagerHandler.poller = FakePoller()
        status, payload = self.request("POST", "/api/registry/z2/bootstrap/uploads", {"size": 3, "sha256": "0" * 64})
        self.assertEqual(status, 201)
        self.assertTrue(payload["ok"])
        self.assertEqual(self.coordinator.calls[-1][0], "create_upload")

    def test_recovery_required_blocks_platform_mutation_independent_of_registration(self) -> None:
        for lifecycle in ("pending", "commissioned"):
            if lifecycle == "commissioned":
                self.registry.set_lifecycle("z2", "commissioned")
            self.coordinator.runtime_state = "recovery_required"
            status, payload = self.request("POST", "/api/registry/z2/bootstrap/uploads", {"size": 3, "sha256": "0" * 64})
            self.assertEqual(status, 409)
            self.assertEqual(payload["error"]["code"], "ppu_recovery_required")
            self.coordinator.runtime_state = "runtime_active"

    def test_explicit_upload_commit_and_deployment_routes(self) -> None:
        status, _ = self.request("POST", "/api/registry/z2/bootstrap/uploads", {"size": 3, "sha256": "0" * 64})
        self.assertEqual(status, 201)
        upload_id = "a" * 32
        status, _ = self.request("POST", f"/api/registry/z2/bootstrap/uploads/{upload_id}/chunks", {"offset": 0, "data_base64": "YWJj", "sha256": hashlib.sha256(b"abc").hexdigest()})
        self.assertEqual(status, 200)
        status, _ = self.request("POST", f"/api/registry/z2/bootstrap/uploads/{upload_id}/commit", {"action": "commit"})
        self.assertEqual(status, 200)
        status, payload = self.request("POST", "/api/registry/z2/bootstrap/deployments", {
            "upload_id": upload_id,
        })
        self.assertEqual(status, 202)
        self.assertEqual(payload["deployment"]["state"], "queued")

    def test_platform_deployment_launch_is_serialized_against_managed_write(self) -> None:
        gate = BootstrapPlasmaManagerHandler.operation_gate
        self.assertTrue(gate.try_begin_managed_write("z2"))
        try:
            status, payload = self.request(
                "POST",
                "/api/registry/z2/bootstrap/deployments",
                {
                    "upload_id": "a" * 32,
                },
            )
        finally:
            gate.end_managed_write("z2")
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "ppu_update_ownership_absent")
        self.assertNotIn("start_deployment", [call[0] for call in self.coordinator.calls])

    def test_durable_platform_deployment_state_blocks_registration_changes_until_terminal(self) -> None:
        self.registry.set_lifecycle("z2", "commissioned")
        self.prepare_upload()
        status, payload = self.request(
            "POST",
            "/api/registry/z2/bootstrap/deployments",
            {
                "upload_id": "a" * 32,
            },
        )
        self.assertEqual(status, 202)
        self.assertEqual(payload["deployment"]["state"], "queued")

        status, payload = self.request(
            "PATCH",
            "/api/registry/z2",
            {"lifecycle": "disabled"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "ppu_platform_maintenance_starting")
        self.assertEqual(self.registry.record_by_alias("z2").lifecycle, "commissioned")

        self.coordinator.deployment_state = "succeeded"
        status, payload = self.request(
            "PATCH",
            "/api/registry/z2",
            {"lifecycle": "disabled"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["entry"]["lifecycle"], "disabled")

    def test_active_execution_blocks_pending_mutations(self) -> None:
        BootstrapPlasmaManagerHandler.poller = FakePoller(active=True)
        status, payload = self.request("POST", "/api/registry/z2/bootstrap/uploads", {"size": 1, "sha256": "0" * 64})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "ppu_busy")

    def test_unknown_bootstrap_route_fails_closed(self) -> None:
        status, payload = self.request("POST", "/api/registry/z2/bootstrap/shell", {"command": "id"})
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "bootstrap_route_not_allowed")

    def test_chunks_never_fetch_inventory_and_duplicate_does_not_extend_lease(self):
        tick = [0.0]
        gate = PPUOperationGate(clock=lambda: tick[0])
        BootstrapPlasmaManagerHandler.operation_gate = gate
        self.prepare_upload(commit=False)
        tick[0] = 100
        before = len([c for c in self.coordinator.calls if c[0] == "status"])
        digest = hashlib.sha256(b"abc").hexdigest()
        status, _ = self.request("POST", "/api/registry/z2/bootstrap/uploads/" + "a" * 32 + "/chunks",
                                 {"offset": 0, "data_base64": "YWJj", "sha256": digest})
        self.assertEqual(status, 200)
        self.assertEqual(len([c for c in self.coordinator.calls if c[0] == "status"]), before)
        self.assertEqual(gate.update_owner("z2").progress, 0)
        self.assertFalse(gate.try_begin_managed_write("z2"))
        self.assertFalse(gate.try_begin_platform_launch("z2"))
        tick[0] = 121
        # Observation polls do not renew the lease; timeout obtains one MACed
        # deployment record and proves no Runtime mutation before releasing.
        status, _ = self.request("GET", "/api/registry/z2/bootstrap")
        self.assertEqual(status, 200)
        self.assertIsNone(gate.update_owner("z2"))

    def test_invalid_chunks_do_not_renew_and_expired_disconnected_owner_stays_fenced(self):
        tick = [0.0]
        gate = PPUOperationGate(clock=lambda: tick[0])
        BootstrapPlasmaManagerHandler.operation_gate = gate
        self.prepare_upload(commit=False)
        tick[0] = 119
        for bad in ({"offset": 1, "data_base64": "YWJj", "sha256": hashlib.sha256(b"abc").hexdigest()},
                    {"offset": 0, "data_base64": "YWJj", "sha256": "0" * 64}):
            status, _ = self.request("POST", "/api/registry/z2/bootstrap/uploads/" + "a" * 32 + "/chunks", bad)
            self.assertEqual(status, 400)
        self.coordinator.record_available = False
        tick[0] = 121
        status, payload = self.request("POST", "/api/registry/z2/bootstrap/uploads", {"size": 3, "sha256": "0" * 64})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "ppu_update_owned")
        self.assertEqual(gate.update_owner("z2").phase, "OUTCOME_UNKNOWN")
        self.assertFalse(gate.try_begin_managed_write("z2"))
        self.coordinator.record_available = True
        self.request("GET", "/api/registry/z2/bootstrap")
        self.assertIsNone(gate.update_owner("z2"))

    def test_abort_requires_device_evidence_and_never_aborts_submitted_deployment(self):
        self.prepare_upload(commit=False)
        self.coordinator.record_available = False
        path = "/api/registry/z2/bootstrap/uploads/" + "a" * 32 + "/commit"
        self.assertEqual(self.request("POST", path, {"action": "abort"})[0], 202)
        self.request("GET", "/api/registry/z2/bootstrap")
        self.assertIsNotNone(BootstrapPlasmaManagerHandler.operation_gate.update_owner("z2"))
        self.coordinator.record_available = True
        self.request("GET", "/api/registry/z2/bootstrap")
        self.prepare_upload()
        self.assertEqual(self.request("POST", "/api/registry/z2/bootstrap/deployments", {"upload_id": "a" * 32})[0], 202)
        self.assertEqual(self.request("POST", path, {"action": "abort"})[0], 409)
        self.assertIsNotNone(BootstrapPlasmaManagerHandler.operation_gate.update_owner("z2"))

    def test_deployment_unknown_is_never_resubmitted_or_released_by_deadline(self):
        tick = [0.0]
        gate = PPUOperationGate(clock=lambda: tick[0])
        BootstrapPlasmaManagerHandler.operation_gate = gate
        self.prepare_upload()
        original = self.coordinator.start_deployment
        def lost(alias, body):
            original(alias, body)
            raise OSError("response lost after acceptance")
        # Model a translated transport failure, as the authenticated client does.
        from plasma_manager.bootstrap import BootstrapManagerError
        def failed(alias, body):
            try:
                return lost(alias, body)
            except OSError as exc:
                raise BootstrapManagerError(str(exc)) from exc
        self.coordinator.start_deployment = failed
        path = "/api/registry/z2/bootstrap/deployments"
        self.assertEqual(self.request("POST", path, {"upload_id": "a" * 32})[0], 409)
        tick[0] = 2000
        self.assertEqual(self.request("POST", path, {"upload_id": "a" * 32})[0], 409)
        self.assertEqual(len([c for c in self.coordinator.calls if c[0] == "start_deployment"]), 1)
        self.assertFalse(gate.try_begin_managed_write("z2"))
        self.coordinator.deployment_state = "recovery_required"
        self.request("GET", "/api/registry/z2/bootstrap")
        self.assertEqual(gate.update_owner("z2").phase, "RECOVERY_REQUIRED")
        self.coordinator.deployment_state = "failed"
        self.request("GET", "/api/registry/z2/bootstrap")
        self.assertIsNone(gate.update_owner("z2"))

    def test_success_waits_for_correlated_bootstrap_restart_and_readiness(self):
        self.prepare_upload()
        self.assertEqual(self.request("POST", "/api/registry/z2/bootstrap/deployments", {"upload_id": "a" * 32})[0], 202)
        self.coordinator.deployment_state = "succeeded"
        self.coordinator.restart_state = "scheduled"
        self.request("GET", "/api/registry/z2/bootstrap")
        gate = BootstrapPlasmaManagerHandler.operation_gate
        self.assertIsNotNone(gate.update_owner("z2"))
        self.assertFalse(gate.try_begin_managed_write("z2"))
        self.coordinator.restart_state = "restarted"
        self.request("GET", "/api/registry/z2/bootstrap")
        self.assertIsNone(gate.update_owner("z2"))
        self.assertTrue(gate.try_begin_managed_write("z2"))
        gate.end_managed_write("z2")

    def test_ownerless_chunks_after_manager_restart_fail_closed(self):
        self.prepare_upload(commit=False)
        BootstrapPlasmaManagerHandler.operation_gate = PPUOperationGate()
        status, payload = self.request("POST", "/api/registry/z2/bootstrap/uploads/" + "a" * 32 + "/chunks",
                                      {"offset": 0, "data_base64": "YWJj", "sha256": hashlib.sha256(b"abc").hexdigest()})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "ppu_update_ownership_absent")

    def test_manager_restart_durable_deployment_blocks_programming(self):
        self.coordinator.deployment_state = "running"
        probe = object.__new__(BootstrapPlasmaManagerHandler)
        self.assertEqual(probe._platform_mutation_block("z2", programming=True)[0],
                         "ppu_platform_maintenance_active")

    def test_reused_platform_proof_rechecks_current_fleet_identity(self):
        self.coordinator.paired = True
        probe = object.__new__(BootstrapPlasmaManagerHandler)
        platform = self.coordinator.status("z2")
        self.coordinator.calls.clear()
        self.assertIsNone(probe._platform_mutation_block("z2", programming=True,
                                                         platform=platform))
        BootstrapPlasmaManagerHandler.poller = FakePoller(identity_conflict=True)
        self.assertEqual(probe._platform_mutation_block("z2", programming=True,
                                                        platform=platform)[0],
                         "ppu_observation_untrusted")
        self.assertFalse(any(call[0] == "status" for call in self.coordinator.calls))

    def test_verified_local_completion_admits_after_manager_restart_only_with_maced_identity(self):
        self.coordinator.deployment_state = "succeeded"  # historical API result
        self.coordinator.runtime_release_id = "release-2"
        self.coordinator.runtime_deployment_state = {
            "schema": "plasma.ppu.runtime-deployment-state.v1", "state": "succeeded",
            "source": "local", "coordinator_transaction_id": "d" * 32,
            "release_id": "release-2", "artifact_sha256": "e" * 64}
        probe = object.__new__(BootstrapPlasmaManagerHandler)
        self.coordinator.paired = True
        self.assertIsNone(probe._platform_mutation_block("z2", programming=True))
        BootstrapPlasmaManagerHandler.operation_gate = PPUOperationGate()  # Manager restart
        self.assertIsNone(probe._platform_mutation_block("z2", programming=True))
        self.coordinator.paired = False
        self.assertEqual(probe._platform_mutation_block("z2", programming=True)[0],
                         "ppu_platform_maintenance_active")

    def test_manager_status_preserves_device_failure_when_runtime_completion_is_blocked(self):
        for state in ("failed", "recovery_required"):
            with self.subTest(state=state):
                self.coordinator.deployment_state = state
                self.coordinator.runtime_deployment_state = {
                    "schema": "plasma.ppu.runtime-deployment-state.v1",
                    "state": "recovery_required"}
                status, body = self.request("GET", "/api/registry/z2/bootstrap")
                self.assertEqual(status, 200)
                self.assertEqual(body["bootstrap"]["deployment"]["state"], state)
                self.assertNotIn("runtime_deployment_state", body["bootstrap"]["deployment"])

    def test_manager_status_reports_latest_local_runtime_and_bootstrap_identity(self):
        self.coordinator.paired = True
        self.coordinator.runtime_release_id = "release-2"
        self.coordinator.deployment_state = "succeeded"
        self.coordinator.runtime_deployment_state = {
            "schema": "plasma.ppu.runtime-deployment-state.v1", "state": "succeeded",
            "source": "local", "coordinator_transaction_id": "d" * 32,
            "release_id": "release-2", "artifact_sha256": "e" * 64}
        self.coordinator.display_deployment = self.coordinator.runtime_deployment_state
        status, body = self.request("GET", "/api/registry/z2/bootstrap")
        self.assertEqual(status, 200)
        observed = body["bootstrap"]
        self.assertEqual(observed["deployment"]["source"], "local")
        self.assertEqual(observed["runtime"]["release_id"], "release-2")
        self.assertEqual(observed["bootstrap"]["installed_software_release_id"], "release-2")
        self.assertEqual(observed["bootstrap"]["running_software_release_id"], "release-2")


class RuntimeCompletionClassificationTests(unittest.TestCase):
    def test_latest_local_completion_overrides_historical_api_success_for_admission(self):
        historical = {"state": "succeeded", "kind": "ppu-runtime",
                      "transaction_id": "a" * 32, "result": {"result": "PASS"}}
        bootstrap = {"deployment": historical,
                     "bootstrap": {"installed_software_release_id": "V2",
                                   "running_software_release_id": "V2"},
                     "runtime": {"state": "runtime_active", "release_id": "V2"},
                     "runtime_deployment": {
                         "schema": "plasma.ppu.runtime-deployment-state.v1",
                         "state": "succeeded", "source": "local",
                         "coordinator_transaction_id": "b" * 32,
                         "release_id": "V2", "artifact_sha256": "d" * 64}}
        check = BootstrapPlasmaManagerHandler._runtime_completion_block
        self.assertIsNone(check(bootstrap))
        bootstrap["runtime"]["release_id"] = "V1"
        self.assertEqual(check(bootstrap)[0], "ppu_platform_maintenance_active")
        bootstrap["runtime"]["release_id"] = "V2"
        bootstrap["bootstrap"]["running_software_release_id"] = "V1"
        self.assertEqual(check(bootstrap)[0], "ppu_platform_maintenance_active")
        bootstrap["bootstrap"]["running_software_release_id"] = "V2"
        for state in ("running", "outcome_unknown", "recovery_required"):
            with self.subTest(state=state):
                bootstrap["runtime_deployment"]["state"] = state
                self.assertEqual(check(bootstrap)[0], "ppu_platform_maintenance_active")

    def test_local_display_never_masks_independent_bundle_receipt(self):
        runtime = {"schema": "plasma.ppu.runtime-deployment-state.v1",
                   "state": "succeeded", "source": "local",
                   "coordinator_transaction_id": "d" * 32, "release_id": "V2"}
        record = {"state": "succeeded", "transaction_id": "a" * 32,
                  "mode": "activate", "fpga_load": False,
                  "result": {"result": "PASS", "mode": "activate",
                             "stage": "bundle_install_and_activate",
                             "coordinator_receipt": {"api_transaction_id": "a" * 32,
                                 "coordinator_transaction_id": "b" * 32,
                                 "coordinator_state": "asset_set_active"}}}
        bootstrap = {"deployment": runtime, "api_deployment": record,
                     "runtime_deployment": runtime,
                     "runtime": {"state": "runtime_active", "release_id": "V2"},
                     "bootstrap": {"installed_software_release_id": "V2",
                                   "running_software_release_id": "V2"}}
        check = BootstrapPlasmaManagerHandler._runtime_completion_block
        self.assertIsNone(check(bootstrap))
        record["result"]["coordinator_receipt"]["api_transaction_id"] = "c" * 32
        self.assertEqual(check(bootstrap)[0], "ppu_platform_maintenance_active")

    def test_correlated_bundle_success_needs_no_bootstrap_restart(self):
        for mode, fpga_load, stage, state in (
                ("stage_only", False, "bundle_staged_only", "bundle_installed"),
                ("activate", False, "bundle_install_and_activate", "asset_set_active"),
                ("activate", True, "bundle_install_and_fpga_load", "fpga_loaded")):
            with self.subTest(mode=mode, fpga_load=fpga_load):
                record = {
                    "state": "succeeded", "transaction_id": "a" * 32,
                    "mode": mode, "fpga_load": fpga_load,
                    "result": {"result": "PASS", "mode": mode, "stage": stage,
                               "coordinator_receipt": {"api_transaction_id": "a" * 32,
                                   "coordinator_transaction_id": "b" * 32,
                                   "coordinator_state": state}},
                }
                bootstrap = {"deployment": record, "bootstrap_restart": None}
                check = BootstrapPlasmaManagerHandler._runtime_completion_block
                self.assertIsNone(check(bootstrap))
                # A mismatched or incomplete receipt is not proven Bundle success.
                receipt = record["result"]["coordinator_receipt"]
                receipt["api_transaction_id"] = "c" * 32
                self.assertEqual(check(bootstrap)[0], "ppu_platform_maintenance_active")
                receipt["api_transaction_id"] = "a" * 32
                receipt["coordinator_state"] = "runtime_active"
                self.assertEqual(check(bootstrap)[0], "ppu_platform_maintenance_active")
                receipt["coordinator_state"] = state
                record["kind"] = "ppu-runtime"
                self.assertEqual(check(bootstrap)[0], "ppu_platform_maintenance_active")


class UpdateLeaseTests(unittest.TestCase):
    def setUp(self):
        self.tick = [0.0]
        self.gate = PPUOperationGate(clock=lambda: self.tick[0])
        self.assertTrue(self.gate.try_begin_update("ppu", 2048, "d" * 64))
        self.gate.change_update("ppu", upload_id="a" * 32, phase="UPLOADING")
        self.gate.end_platform_launch("ppu")

    def test_progress_renews_idle_but_never_maximum_lifetime(self):
        for offset in range(20):
            self.tick[0] = offset * 100
            if offset < 18:
                self.assertEqual(self.gate.update_owner("ppu").phase, "UPLOADING")
                self.gate.update_progress("ppu", offset=offset, size=1, sha256="b" * 64)
            else:
                self.assertEqual(self.gate.update_owner("ppu").phase, "ABORTING")
        self.assertFalse(self.gate.try_begin_update("ppu", 1, "e" * 64))

    def test_lost_chunk_response_replay_advances_offset_without_renewal(self):
        self.tick[0] = 100
        self.gate.update_progress("ppu", offset=0, size=10, sha256="b" * 64, replayed=True)
        owner = self.gate.update_owner("ppu")
        self.assertEqual((owner.next_offset, owner.progress), (10, 0))

    def test_terminal_api_lease_releases_after_verified_newer_local_runtime(self):
        self.gate.change_update("ppu", phase="DEPLOYING", submitted=1.0,
                                transaction_id="b" * 32)
        record = {"state": "succeeded", "upload_id": "a" * 32,
                  "transaction_id": "b" * 32,
                  "result": {"result": "PASS", "kit_release_id": "V1",
                             "install_evidence": {"result": "PASS", "release_id": "V1"},
                             "coordinator_receipt": {"api_transaction_id": "b" * 32,
                                                     "coordinator_transaction_id": "c" * 32}},
                  "bootstrap_restart": {"state": "restarted", "api_transaction_id": None,
                                        "coordinator_transaction_id": "d" * 32,
                                        "release_id": "V2"},
                  "runtime_deployment": {"schema": "plasma.ppu.runtime-deployment-state.v1",
                                         "state": "running", "source": "local",
                                         "api_transaction_id": None,
                                         "coordinator_transaction_id": "d" * 32}}
        self.gate.observe_update("ppu", record)
        self.assertEqual(self.gate.update_owner("ppu").phase, "OUTCOME_UNKNOWN")
        record["runtime_deployment"]["state"] = "succeeded"
        self.gate.observe_update("ppu", record)
        self.assertIsNone(self.gate.update_owner("ppu"))

    def test_all_conflicting_operations_block_and_other_ppu_remains_independent(self):
        self.assertFalse(self.gate.try_begin_managed_write("ppu"))
        self.assertFalse(self.gate.try_begin_platform_launch("ppu"))
        self.assertFalse(self.gate.try_begin_platform_launch("ppu", owner_upload_id="b" * 32))
        self.assertTrue(self.gate.try_begin_platform_launch("other"))
        self.gate.end_platform_launch("other")
        self.assertTrue(self.gate.try_begin_platform_launch("ppu", owner_upload_id="a" * 32))
        self.assertFalse(self.gate.try_begin_platform_launch("ppu", owner_upload_id="a" * 32))
        self.gate.end_platform_launch("ppu")

    def test_expiration_does_not_release_without_explicit_remote_observation(self):
        self.tick[0] = 121
        self.assertEqual(self.gate.update_owner("ppu").phase, "ABORTING")
        self.gate.observe_update("ppu", {"state": "running"})
        self.assertIsNotNone(self.gate.update_owner("ppu"))
        self.gate.observe_update("ppu", None)
        self.assertIsNone(self.gate.update_owner("ppu"))

    def test_deployment_deadline_and_mismatched_transaction_remain_fenced(self):
        self.gate.change_update("ppu", phase="DEPLOYING", submitted=0, transaction_id="c" * 32)
        self.tick[0] = 901
        self.assertEqual(self.gate.update_owner("ppu").phase, "OUTCOME_UNKNOWN")
        self.gate.observe_update("ppu", {"state": "failed", "upload_id": "a" * 32, "transaction_id": "d" * 32})
        self.assertFalse(self.gate.try_begin_managed_write("ppu"))
        self.assertFalse(self.gate.try_begin_platform_launch("ppu"))
        self.assertTrue(self.gate.try_begin_platform_launch("ppu", recovery=True))
        self.gate.end_platform_launch("ppu")
        self.gate.observe_update("ppu", {"state": "failed", "upload_id": "a" * 32, "transaction_id": "c" * 32})
        self.assertIsNone(self.gate.update_owner("ppu"))


if __name__ == "__main__":
    unittest.main()
