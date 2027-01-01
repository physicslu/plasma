from __future__ import annotations

import json
import threading
import unittest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch
from urllib.error import URLError

import plasma_manager.client as client_module
from plasma_manager.client import PPUHTTPError, PPUHttpClient, PPUTransportError


class FakePPUGatewayHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _json(self, status, payload):
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/api/health/live":
            self._json(HTTPStatus.OK, {"ok": True, "gateway": "alive"})
            return
        if self.path == "/api/health/ready":
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "ok": False,
                    "gateway": "alive",
                    "execution": "unavailable",
                    "error": {"message": "local Plasma Server is unavailable"},
                },
            )
            return
        if self.path == "/api/node":
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False})
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"not-json")


class ManagerPPUHttpClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakePPUGatewayHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.client = PPUHttpClient(
            f"http://127.0.0.1:{cls.server.server_port}",
            timeout_s=1.0,
        )

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        # Reads on a Windows loopback address: see test_kept_connections.py.
        direct = patch.object(client_module.kept_connections, "applies", return_value=False)
        direct.start()
        self.addCleanup(direct.stop)

    def test_ppu_transport_uses_explicit_direct_opener(self):
        with patch.object(
            client_module._DIRECT_HTTP,
            "open",
            wraps=client_module._DIRECT_HTTP.open,
        ) as direct_open:
            status, payload = self.client.liveness()

        self.assertEqual(status, 200)
        self.assertEqual(payload["gateway"], "alive")
        direct_open.assert_called_once()

    def test_failed_status_relay_logs_wire_phase_without_sensitive_details_or_retry(self):
        for phase in ("response_headers", "response_body"):
            cause = TimeoutError("sensitive simulated transport detail")
            response = MagicMock(status=200, headers={})
            response.__enter__.return_value = response
            response.read.side_effect = cause
            error = URLError(cause) if phase == "response_headers" else None
            with self.subTest(phase=phase), patch.object(
                client_module._DIRECT_HTTP, "open", return_value=response, side_effect=error,
            ) as direct_open, self.assertLogs(client_module.__name__, level="WARNING") as logs:
                with self.assertRaises(PPUTransportError):
                    self.client.relay("GET", "/api/status", headers={}, body=None,
                                      timeout_s=1.0, max_response_bytes=1024)
                direct_open.assert_called_once()
            self.assertIn(f"path=/api/status phase={phase} cause=TimeoutError", logs.output[0])
            self.assertNotIn("sensitive simulated transport detail", logs.output[0])

    def test_liveness_uses_real_http_transport(self):
        status, payload = self.client.liveness()
        self.assertEqual(status, 200)
        self.assertEqual(payload["gateway"], "alive")

    def test_readiness_preserves_expected_503_payload(self):
        status, payload = self.client.readiness()
        self.assertEqual(status, 503)
        self.assertEqual(payload["execution"], "unavailable")
        self.assertEqual(payload["error"]["message"], "local Plasma Server is unavailable")

    def test_unexpected_http_status_and_invalid_json_are_errors(self):
        with self.assertRaises(PPUHTTPError):
            self.client.node()
        with self.assertRaises(PPUHTTPError):
            self.client.status()


if __name__ == "__main__":
    unittest.main()
