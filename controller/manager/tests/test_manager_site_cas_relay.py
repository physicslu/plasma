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


class FakeSiteGatewayHandler(BaseHTTPRequestHandler):
    observed: dict[str, object] = {}

    def log_message(self, format, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        type(self).observed = {
            "path": self.path,
            "if_match": self.headers.get("If-Match"),
            "idempotency_key": self.headers.get("Idempotency-Key"),
            "authorization": self.headers.get("Authorization"),
            "forbidden": self.headers.get("X-Do-Not-Forward"),
            "body": body,
        }
        payload = json.dumps({"ok": True}).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class ManagerSiteCasRelayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ppu_server = ThreadingHTTPServer(("127.0.0.1", 0), FakeSiteGatewayHandler)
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

    def test_site_if_match_is_forwarded_without_opening_generic_header_proxy(self):
        body = json.dumps(
            {"enabled": True, "interface": "openocd"},
            separators=(",", ":"),
        ).encode("utf-8")
        revision = "sha256:" + "a" * 64
        response = self.client.request(
            "POST",
            "/api/ppus/ppu-a/gateway/api/settings/sites/1",
            content=body,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
                "Authorization": "Bearer test-secret",
                "Idempotency-Key": "site-write-1",
                "If-Match": f'"{revision}"',
                "X-Do-Not-Forward": "private-hop-header",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(FakeSiteGatewayHandler.observed["path"], "/api/settings/sites/1")
        self.assertEqual(FakeSiteGatewayHandler.observed["if_match"], f'"{revision}"')
        self.assertEqual(FakeSiteGatewayHandler.observed["idempotency_key"], "site-write-1")
        self.assertEqual(FakeSiteGatewayHandler.observed["authorization"], "Bearer test-secret")
        self.assertIsNone(FakeSiteGatewayHandler.observed["forbidden"])
        self.assertEqual(FakeSiteGatewayHandler.observed["body"], body)


if __name__ == "__main__":
    unittest.main()
