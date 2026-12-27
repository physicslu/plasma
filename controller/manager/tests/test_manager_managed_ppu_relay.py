from __future__ import annotations

import json
import threading
import unittest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from plasma_manager.config import ManagerConfig, PPURegistryEntry
from fastapi.testclient import TestClient

from plasma_manager.asgi import create_app
from plasma_manager.server import ManagerRequest


class FakeManagedPPUGatewayHandler(BaseHTTPRequestHandler):
    requests: list[dict] = []

    def log_message(self, format, *args):
        return

    def _record(self, body: bytes = b"") -> None:
        self.__class__.requests.append(
            {
                "method": self.command,
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "idempotency_key": self.headers.get("Idempotency-Key"),
                "content_type": self.headers.get("Content-Type"),
                "body": body,
            }
        )

    def do_GET(self):
        self._record()
        if "/files/" in self.path:
            data = b"readback-bytes"
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", 'attachment; filename="readback.bin"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        data = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self._record(body)
        if self.path == "/api/engineering/diagnostics/loopback":
            request = json.loads(body)
            payload = {
                "ok": True,
                "diagnostic_protocol_version": "1",
                "loopback": {
                    "endpoint": "ps",
                    "source": "ps",
                    "test_id": request["test_id"],
                    "sequence": request["sequence"],
                    "transform": "echo",
                    "pattern": request["pattern"],
                    "seed": request["seed"],
                    "payload_length": request["payload_length"],
                    "tx_crc32": request["tx_crc32"],
                    "rx_crc32": request["tx_crc32"],
                    "ppu_rtt_ms": 0.5,
                },
                "payload_base64": request["payload_base64"],
            }
            status = HTTPStatus.OK
        elif self.path == "/api/engineering/diagnostics/openocd-control-plane":
            request = json.loads(body)
            payload = {
                "ok": True,
                "result": "PASS",
                "site_id": request["site_id"],
                "openocd_version": "0.12.0",
                "openocd_version_banner": "Open On-Chip Debugger 0.12.0",
                "runtime_id": "0.12.0-9ea7f3d647c8",
                "process_state": "stopped",
                "probe_process_state": "running",
                "process_id": 4321,
                "tcl_rpc_state": "pass",
                "rpc_scope": "loopback",
                "rpc_port": 45678,
                "architecture": "armv7l",
                "host_architecture": "armv7l",
                "worker_generation": 1,
                "latency_ms": 2.5,
                "execution_capability": "openocd-control-plane-only",
                "hardware_runtime_ready": False,
                "not_claimed": ["SWD/JTAG", "FPGA PL", "real IC"],
            }
            status = HTTPStatus.OK
        else:
            payload = {"ok": True, "path": self.path, "size": len(body)}
            status = HTTPStatus.OK
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class ManagerManagedPPURelayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        FakeManagedPPUGatewayHandler.requests.clear()
        cls.ppu_server = ThreadingHTTPServer(("127.0.0.1", 0), FakeManagedPPUGatewayHandler)
        cls.ppu_thread = threading.Thread(target=cls.ppu_server.serve_forever, daemon=True)
        cls.ppu_thread.start()

        cls.addClassCleanup(cls.ppu_thread.join)
        cls.addClassCleanup(cls.ppu_server.server_close)
        cls.addClassCleanup(cls.ppu_server.shutdown)

        class RelayRequest(ManagerRequest):
            registry_store = None

        RelayRequest.config = ManagerConfig(
            request_timeout_s=1.0,
            ppus=(
                PPURegistryEntry(
                    endpoint=f"http://127.0.0.1:{cls.ppu_server.server_port}",
                    alias="ppu-a",
                ),
            ),
        )
        cls.client = cls.enterClassContext(TestClient(create_app(RelayRequest), client=("127.0.0.1", 1)))

    def relay(self, method: str, target: str, *, body: bytes | None = None, headers: dict | None = None):
        response = self.client.request(
            method, f"/api/ppus/ppu-a/gateway{target}", content=body, headers=headers,
        )
        return response.status_code, response.headers, response.content

    def test_catalog_failure_is_isolated_from_managed_programming(self):
        """PR-C2: a Manager Catalog fault is confined to the Device Selector.

        The Selector answers 503 (never empty), is never relayed to a PPU, and
        authorized PPU programming relays keep working unchanged.
        """
        import sys
        from unittest.mock import patch

        from plasma_manager import server as manager_server

        before = len(FakeManagedPPUGatewayHandler.requests)
        with patch.dict(sys.modules, {manager_server.DEVICE_SELECTOR_MODULE: None}):
            response = self.client.get("/api/devices/search?q=STM32")
            selector = response.json()
            self.assertEqual(response.status_code, 503)
            self.assertEqual(selector["error"]["error_type"], "DEVICE_SELECTOR_UNAVAILABLE")
            self.assertNotIn("results", selector)

            status, _, _ = self.relay("GET", "/api/devices/search?q=STM32")
            self.assertNotEqual(status, 200)
            self.assertFalse(any("/api/devices/search" in r["path"]
                                 for r in FakeManagedPPUGatewayHandler.requests[before:]))

            status, _, _ = self.relay("GET", "/api/status")
            self.assertEqual(status, 200)

    def test_json_command_preserves_security_headers(self):
        body = b"{}"
        status, _, data = self.relay(
            "POST",
            "/api/mock/runtime",
            body=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer test-secret",
                "Idempotency-Key": "command-123",
                "X-Do-Not-Forward": "private-hop-header",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(data)["ok"])
        observed = FakeManagedPPUGatewayHandler.requests[-1]
        self.assertEqual(observed["authorization"], "Bearer test-secret")
        self.assertEqual(observed["idempotency_key"], "command-123")
        self.assertEqual(observed["content_type"], "application/json")
        self.assertEqual(observed["body"], body)

    def test_retired_ppu_batch_routes_are_denied_before_ppu_contact(self):
        # A Manager-owned Batch is started through /api/programming/batches;
        # the PPU runs no Batch, so no /api/batches route is relayed (U10).
        before = len(FakeManagedPPUGatewayHandler.requests)
        for method, path in (
            ("POST", "/api/batches"),
            ("POST", "/api/batches/batch-1/cancel"),
            ("POST", "/api/batches/batch-1/targets/ppu-01/1/cancel"),
            ("GET", "/api/batches/batch-1"),
        ):
            with self.subTest(method=method, path=path):
                status, _, data = self.relay(
                    method, path, body=b"{}" if method == "POST" else None,
                    headers={"Content-Type": "application/json"} if method == "POST" else None,
                )
                self.assertEqual(status, 404, data)
                self.assertEqual(json.loads(data)["error"]["code"], "managed_route_not_allowed")
                self.assertEqual(len(FakeManagedPPUGatewayHandler.requests), before)

    def test_direct_programming_routes_are_denied_before_ppu_contact(self):
        # U7: a Programming Job is admitted only under a Manager Batch Resource
        # Reservation, so no direct Job, Job cancel or Engineering Programming
        # Asset write is relayed to a PPU.
        before = len(FakeManagedPPUGatewayHandler.requests)
        for path in (
            "/api/jobs",
            "/api/jobs/job-7/cancel",
            "/api/engineering/targets/fac-a/ppu-01/api/jobs",
            "/api/engineering/targets/fac-a/ppu-01/api/jobs/job-7/cancel",
            "/api/engineering/targets/fac-a/ppu-01/api/programming-assets",
            "/api/engineering/targets/fac-a/ppu-01/api/programming-assets/check",
            "/api/engineering/session",
        ):
            with self.subTest(path=path):
                status, _, data = self.relay(
                    "POST", path, body=b"{}", headers={"Content-Type": "application/json"})
                self.assertEqual(status, 404, data)
                self.assertEqual(json.loads(data)["error"]["code"], "managed_route_not_allowed")
                self.assertEqual(len(FakeManagedPPUGatewayHandler.requests), before)

    def test_manager_frames_sequential_responses_without_hop_by_hop_headers(self):
        # ASGI/Uvicorn owns connection reuse and response framing, not the
        # retired HTTP/1.0 adapter. The same ASGI client can read then write.
        for method, path, body in (
            ("GET", "/api/status", None),
            ("POST", "/api/mock/runtime", b"{}"),
        ):
            status, headers, data = self.relay(
                method, path, body=body,
                headers={"Content-Type": "application/json"} if body is not None else None,
            )
            self.assertEqual(status, 200)
            self.assertEqual(int(headers["content-length"]), len(data))
            self.assertNotIn("connection", headers)
            self.assertNotIn("transfer-encoding", headers)
            self.assertTrue(json.loads(data)["ok"])

    def test_managed_workspace_settings_routes_preserve_security_headers(self):
        for path in ("/api/settings/gateway", "/api/settings/ppu-network", "/api/mock/runtime"):
            status, _, data = self.relay("GET", path)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(data)["path"], path)

            body = b'{"enabled":true}'
            status, _, data = self.relay(
                "POST",
                path,
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer settings-secret",
                    "Idempotency-Key": f"settings-{path.rsplit('/', 1)[-1]}",
                },
            )
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(data)["ok"])
            observed = FakeManagedPPUGatewayHandler.requests[-1]
            self.assertEqual(observed["path"], path)
            self.assertEqual(observed["authorization"], "Bearer settings-secret")
            self.assertIsNotNone(observed["idempotency_key"])
            self.assertEqual(observed["body"], body)

    def test_status_query_is_preserved(self):
        status, _, data = self.relay(
            "GET",
            "/api/engineering/targets/fac-a/ppu-01/api/status?job=job-7",
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["path"], "/api/engineering/targets/fac-a/ppu-01/api/status?job=job-7")

    def test_readback_binary_and_content_disposition_pass_through(self):
        status, headers, data = self.relay(
            "GET",
            "/api/engineering/targets/fac-a/ppu-01/api/jobs/job-7/files/readback.bin",
        )
        self.assertEqual(status, 200)
        self.assertEqual(data, b"readback-bytes")
        self.assertEqual(headers.get("Content-Disposition"), 'attachment; filename="readback.bin"')

    def test_loopback_uses_same_managed_relay_and_adds_manager_proof(self):
        body = json.dumps(
            {
                "endpoint": "ps",
                "test_id": "managed-route",
                "sequence": 1,
                "pattern": "zero",
                "seed": "",
                "payload_length": 1,
                "payload_base64": "AA==",
                "tx_crc32": "d202ef8d",
                "timeout_ms": 5000,
            }
        ).encode("utf-8")
        status, _, data = self.relay(
            "POST",
            "/api/engineering/diagnostics/loopback",
            body=body,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        payload = json.loads(data)
        self.assertEqual(payload["manager"]["relay"], "pass-through")
        self.assertEqual(payload["manager"]["ppu_alias"], "ppu-a")
        self.assertEqual(payload["loopback"]["source"], "ps")

    def test_openocd_control_plane_uses_same_managed_relay_and_adds_manager_proof(self):
        body = json.dumps({"site_id": 1, "timeout_ms": 5000}).encode("utf-8")
        status, _, data = self.relay(
            "POST",
            "/api/engineering/diagnostics/openocd-control-plane",
            body=body,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        payload = json.loads(data)
        self.assertEqual(payload["manager"]["relay"], "pass-through")
        self.assertEqual(payload["manager"]["ppu_alias"], "ppu-a")
        self.assertEqual(payload["result"], "PASS")
        self.assertEqual(payload["site_id"], 1)
        self.assertEqual(payload["execution_capability"], "openocd-control-plane-only")
        self.assertIs(payload["hardware_runtime_ready"], False)

    def test_non_allowlisted_route_is_rejected_before_ppu_contact(self):
        before = len(FakeManagedPPUGatewayHandler.requests)
        status, _, data = self.relay("GET", "/api/internal/debug")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(data)["error"]["code"], "managed_route_not_allowed")
        self.assertEqual(len(FakeManagedPPUGatewayHandler.requests), before)

    def test_caller_cannot_supply_arbitrary_destination_url(self):
        before = len(FakeManagedPPUGatewayHandler.requests)
        status, _, data = self.relay("GET", "/api/http://example.invalid/anything")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(data)["error"]["code"], "managed_route_not_allowed")
        self.assertEqual(len(FakeManagedPPUGatewayHandler.requests), before)


if __name__ == "__main__":
    unittest.main()
