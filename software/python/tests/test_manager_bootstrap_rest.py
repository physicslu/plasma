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
        self.operation_state = "IDLE"
        self.refusal = None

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
                "operation": {"schema": "plasma.ppu.operation-state.v1",
                              "operation_state": self.operation_state},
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
        if self.refusal is not None:
            return 409, self.refusal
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
        if self.refusal is not None:
            return 409, self.refusal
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

    def test_deployment_routes_are_a_stateless_signed_transport(self) -> None:
        # DPS-01: the PPU Bootstrap admits, owns and completes a deployment.
        # The Manager forwards each step and holds no ownership, lock or lease.
        self.registry.set_lifecycle("z2", "commissioned")
        self.prepare_upload()
        status, payload = self.request("POST", "/api/registry/z2/bootstrap/deployments",
                                       {"upload_id": "a" * 32})
        self.assertEqual(status, 202)
        self.assertEqual(payload["deployment"]["state"], "queued")
        self.assertEqual([call[0] for call in self.coordinator.calls if call[0] != "status"],
                         ["create_upload", "append_chunk", "commit_upload", "start_deployment"])
        gate = BootstrapPlasmaManagerHandler.operation_gate
        self.assertTrue(gate.try_begin_platform_launch("z2"))
        gate.end_platform_launch("z2")

    def test_upload_needs_no_manager_fleet_or_registration_proof(self) -> None:
        # Fleet observation, registration and Site activity are not deployment
        # admission any more: the PPU decides atomically from its own state.
        for poller in (FakePoller(include_ppu=False), FakePoller(active=True),
                       FakePoller(observation_state="stale")):
            with self.subTest(poller=poller.__dict__):
                BootstrapPlasmaManagerHandler.poller = poller
                status, _ = self.request("POST", "/api/registry/z2/bootstrap/uploads",
                                         {"size": 3, "sha256": "0" * 64})
                self.assertEqual(status, 201)

    def test_ppu_operation_state_refusal_is_relayed_without_retry(self) -> None:
        refusal = {"ok": False, "error": "operation_state_refused", "code": "PROGRAMMING_ACTIVE",
                   "operation": {"operation_state": "PROGRAMMING"}}
        self.coordinator.refusal = refusal
        status, payload = self.request("POST", "/api/registry/z2/bootstrap/uploads",
                                       {"size": 3, "sha256": "0" * 64})
        self.assertEqual((status, payload), (409, refusal))
        status, payload = self.request("POST", "/api/registry/z2/bootstrap/deployments",
                                       {"upload_id": "a" * 32})
        self.assertEqual((status, payload), (409, refusal))
        self.assertEqual(len([c for c in self.coordinator.calls if c[0] == "start_deployment"]), 1)

    def test_force_deployment_request_is_forwarded_verbatim(self) -> None:
        self.coordinator.operation_state = "RECOVERY"
        status, _ = self.request("POST", "/api/registry/z2/bootstrap/uploads",
                                 {"size": 3, "sha256": "0" * 64, "force": True})
        self.assertEqual(status, 201)
        self.assertEqual(self.coordinator.calls[-1],
                         ("create_upload", "z2", {"size": 3, "sha256": "0" * 64, "force": True}))
        status, _ = self.request("POST", "/api/registry/z2/bootstrap/deployments",
                                 {"upload_id": "a" * 32, "force": True})
        self.assertEqual(status, 202)
        self.assertEqual(self.coordinator.calls[-1][2], {"upload_id": "a" * 32, "force": True})

    def test_manager_restart_does_not_orphan_an_upload(self) -> None:
        self.prepare_upload(commit=False)
        BootstrapPlasmaManagerHandler.operation_gate = PPUOperationGate()  # Manager restart
        status, _ = self.request("POST", "/api/registry/z2/bootstrap/uploads/" + "a" * 32 + "/commit",
                                 {"action": "commit"})
        self.assertEqual(status, 200)

    def test_commit_accepts_only_commit(self) -> None:
        status, payload = self.request("POST", "/api/registry/z2/bootstrap/uploads/" + "a" * 32 + "/commit",
                                       {"action": "abort"})
        self.assertEqual(status, 400)
        self.assertNotIn("commit_upload", [call[0] for call in self.coordinator.calls])

    def test_operation_state_blocks_registration_changes_until_idle(self) -> None:
        self.registry.set_lifecycle("z2", "commissioned")
        for state, code in (("DEPLOYMENT", "ppu_platform_maintenance_active"),
                            ("BOOTING", "ppu_platform_maintenance_active"),
                            ("RECOVERY", "ppu_recovery_required")):
            with self.subTest(state=state):
                self.coordinator.operation_state = state
                status, payload = self.request("PATCH", "/api/registry/z2", {"lifecycle": "disabled"})
                self.assertEqual(status, 409)
                self.assertEqual(payload["error"]["code"], code)
                self.assertEqual(self.registry.record_by_alias("z2").lifecycle, "commissioned")
        self.coordinator.operation_state = "IDLE"
        status, payload = self.request("PATCH", "/api/registry/z2", {"lifecycle": "disabled"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["entry"]["lifecycle"], "disabled")

    def test_programming_admission_reads_the_ppu_operation_state(self) -> None:
        self.coordinator.paired = True
        probe = object.__new__(BootstrapPlasmaManagerHandler)
        for state, expected in (("IDLE", None), ("PROGRAMMING", None),
                                ("BOOTING", "ppu_platform_maintenance_active"),
                                ("DEPLOYMENT", "ppu_platform_maintenance_active"),
                                ("RECOVERY", "ppu_recovery_required"),
                                (None, "ppu_platform_state_invalid")):
            with self.subTest(state=state):
                self.coordinator.operation_state = state
                block = probe._platform_mutation_block("z2")
                self.assertEqual(block if block is None else block[0], expected)
        self.coordinator.operation_state = "IDLE"
        self.coordinator.paired = False  # an unauthenticated state proves nothing
        self.assertEqual(probe._platform_mutation_block("z2")[0], "ppu_platform_state_invalid")

    def test_programming_admission_says_why_the_ppu_state_is_not_authenticated(self) -> None:
        """#1866: an unanswered read is not an invalid state; every case refuses."""
        probe = object.__new__(BootstrapPlasmaManagerHandler)
        for authentication, expected in (
                ("UNAVAILABLE", "bootstrap_authentication_unavailable"),
                ("REJECTED", "bootstrap_authentication_rejected"),
                ("NOT_PAIRED", "bootstrap_pairing_required"),
                ("PROVEN", "ppu_platform_state_invalid"),  # a contradiction proves nothing
                (None, "ppu_platform_state_invalid")):
            with self.subTest(authentication=authentication):
                platform = {"ppu_alias": "z2", "pairing": {
                    "device_authenticated": False, "authentication": authentication}}
                self.assertEqual(probe._platform_mutation_block("z2", platform=platform)[0], expected)
        self.assertEqual(probe._platform_mutation_block("z2", platform={"ppu_alias": "z2"})[0],
                         "ppu_platform_state_invalid")

    def test_active_execution_does_not_block_platform_status_or_loopback(self) -> None:
        BootstrapPlasmaManagerHandler.poller = FakePoller(active=True)
        status, _ = self.request("GET", "/api/registry/z2/bootstrap")
        self.assertEqual(status, 200)

    def test_unknown_bootstrap_route_fails_closed(self) -> None:
        status, payload = self.request("POST", "/api/registry/z2/bootstrap/shell", {"command": "id"})
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "bootstrap_route_not_allowed")

    def test_reused_platform_proof_rechecks_current_fleet_identity(self):
        self.coordinator.paired = True
        probe = object.__new__(BootstrapPlasmaManagerHandler)
        platform = self.coordinator.status("z2")
        self.coordinator.calls.clear()
        self.assertIsNone(probe._platform_mutation_block("z2",
                                                         platform=platform))
        BootstrapPlasmaManagerHandler.poller = FakePoller(identity_conflict=True)
        self.assertEqual(probe._platform_mutation_block("z2",
                                                        platform=platform)[0],
                         "ppu_observation_untrusted")
        self.assertFalse(any(call[0] == "status" for call in self.coordinator.calls))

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



if __name__ == "__main__":
    unittest.main()
