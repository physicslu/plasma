from __future__ import annotations

import base64
import hashlib
import json
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

from plasma_core.job_logging import OutputManager
from plasma_web.gateway import PlasmaWebHandler


class FakeClient:
    last_request = None
    last_requests = None
    last_status_kwargs = None

    async def status(self, **kwargs):
        FakeClient.last_status_kwargs = kwargs
        return {
            "ok": True,
            "ppu": {"ppu_id": "ppu-test", "facility_id": "facility-test"},
            "sites": [{"site_id": 1}],
        }

    async def start_many(self, requests):
        FakeClient.last_requests = requests
        return {"ok": True, "admissions": [
            {"site_id": request.site_id, "job_id": request.job_id,
             "accepted": True, "job": {"job_id": request.job_id, "state": "queued"}}
            for request in requests]}

    async def cancel(self, job_id):
        return {"ok": True, "job": {"job_id": job_id, "cancel_requested": True}}


class WebGatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.output_root = Path(cls.temporary.name)
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.addClassCleanup(setattr, PlasmaWebHandler, "output_root", PlasmaWebHandler.output_root)
        cls.addClassCleanup(setattr, PlasmaWebHandler, "client_factory", PlasmaWebHandler.client_factory)
        PlasmaWebHandler.client_factory = staticmethod(FakeClient)
        PlasmaWebHandler.output_root = cls.output_root
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), PlasmaWebHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def request(self, method, path, body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.server.server_port)
        raw = json.dumps(body).encode() if body is not None else None
        request_headers = dict(headers or {})
        if raw:
            request_headers["Content-Type"] = "application/json"
        conn.request(method, path, raw, request_headers)
        response = conn.getresponse()
        response_headers = dict(response.getheaders())
        response_body = response.read()
        conn.close()
        payload = (
            json.loads(response_body)
            if response_body and response_headers.get("Content-Type", "").startswith("application/json")
            else (response_body or None)
        )
        return response.status, payload, response_headers

    def test_status(self):
        status, payload, _ = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertIn("ppu", payload)
        self.assertIn("sites", payload)

    def test_windows_mock_status_timing_separates_runtime_and_http(self):
        clock = iter((1.0, 2.8, 3.0))
        with (patch("plasma_web.gateway_base.os", SimpleNamespace(name="nt")),
              patch("plasma_web.gateway_base.time", SimpleNamespace(monotonic=lambda: next(clock))),
              patch.object(PlasmaWebHandler, "managed_mock_settings", object()),
              patch.object(FakeClient, "host", "127.0.0.1", create=True),
              patch("plasma_web.gateway_base._gateway_diagnostic") as trace):
            written = threading.Event()
            trace.side_effect = lambda *_args, **_fields: written.set()
            status, payload, _ = self.request("GET", "/api/status")
            # The server thread writes it after the response (#1974).
            self.assertTrue(written.wait(10), "the diagnostic was not written")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        trace.assert_called_once_with("windows_mock_slow_status", runtime_host="127.0.0.1",
                                      started_monotonic=1.0, total_ms=2000.0,
                                      runtime_tcp_ms=1800.0, http_write_ms=200.0)

    def test_legacy_site_and_job_status_queries_are_retired(self):
        for query in ("site=1", "job=old-job"):
            with self.subTest(query=query):
                status, payload, _ = self.request("GET", "/api/status?" + query)
                self.assertEqual(status, 400)
                self.assertFalse(payload["ok"])

    def test_start_program_materializes_image_asset(self):
        image = b"\x01\x02\x03"
        sha256 = hashlib.sha256(image).hexdigest()
        status, payload, _ = self.request(
            "POST",
            "/api/jobs",
            {"jobs": [{
                "site_id": 1,
                "operation": "program",
                "asset_name": "app.bin",
                "asset_type": "image",
                "asset_format": "binary",
                "asset_size": len(image),
                "asset_sha256": sha256,
            }], "asset_base64": base64.b64encode(image).decode(),
            },
        )
        self.assertEqual(status, 202)
        self.assertEqual(payload["admissions"][0]["job_id"], FakeClient.last_requests[0].job_id)
        self.assertEqual(FakeClient.last_requests[0].image, image)
        self.assertEqual(FakeClient.last_requests[0].site_id, 1)
        self.assertEqual(FakeClient.last_requests[0].metadata["image_name"], "app.bin")
        self.assertEqual(FakeClient.last_requests[0].metadata["source_asset_sha256"], sha256)

    def test_start_job_rejects_non_integer_or_zero_site_id(self):
        for site_id in (True, 1.5, 0, -1, "1.5"):
            with self.subTest(site_id=site_id):
                status, payload, _ = self.request(
                    "POST", "/api/jobs", {"jobs": [{"site_id": site_id, "operation": "erase"}]}
                )
                self.assertEqual(status, 400)
                self.assertFalse(payload["ok"])

    def test_one_or_more_sites_use_same_ppu_command_schema(self):
        for sites in ([1], [1, 2]):
            with self.subTest(sites=sites):
                status, payload, _ = self.request("POST", "/api/jobs", {"jobs": [
                    {"site_id": site, "operation": "erase"} for site in sites]})
                self.assertEqual(status, 202)
                self.assertEqual([row["site_id"] for row in payload["admissions"]], sites)
                self.assertEqual([request.site_id for request in FakeClient.last_requests], sites)

    def test_single_site_payload_without_jobs_is_retired(self):
        status, payload, _ = self.request(
            "POST", "/api/jobs", {"site_id": 1, "operation": "erase"})
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])

    def test_ppu_command_refuses_duplicate_site_before_send(self):
        FakeClient.last_requests = None
        status, payload, _ = self.request("POST", "/api/jobs", {"jobs": [
            {"site_id": 1, "operation": "erase"},
            {"site_id": 1, "operation": "erase"}]})
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])
        self.assertIsNone(FakeClient.last_requests)

    def test_terminal_receipt_reads_persisted_binding_and_result(self):
        job_id = "receipt-job-1"
        directory = self.output_root / job_id
        directory.mkdir(exist_ok=True)
        state = {"job_id": job_id, "site_id": 1, "operation": "programming",
                 "state": "success", "job_binding": {"job_binding_sha256": "a" * 64},
                 "attempt": 1}
        result = {"job_id": job_id, "site_id": 1, "operation": "programming",
                  "state": "success", "details": {"programming": {"safe_off": True}}}
        (directory / "job_state.json").write_text(json.dumps(state))
        (directory / "result.json").write_text(json.dumps(result))

        status, payload, _ = self.request("GET", f"/api/jobs/{job_id}/receipt")
        self.assertEqual(status, 200)
        self.assertEqual(payload["job"]["job_binding"], state["job_binding"])
        self.assertEqual(payload["job"]["result"], result)

        (directory / "result.json").write_text(json.dumps({**result, "site_id": 2}))
        status, payload, _ = self.request("GET", f"/api/jobs/{job_id}/receipt")
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])

    def test_a_receipt_the_ppu_does_not_hold_is_gone(self):
        status, payload, _ = self.request("GET", "/api/jobs/job-20261201-000000-0123abcd/receipt")
        self.assertEqual((status, payload["error"]["code"]), (410, "receipt_expired"))
        # Present but damaged is never "gone".
        directory = self.output_root / "job-20261202-000000-0123abcd"
        directory.mkdir()
        (directory / "job_state.json").write_text("{bad")
        self.assertEqual(self.request("GET", f"/api/jobs/{directory.name}/receipt")[0], 400)

    def test_terminal_receipt_accepts_timeout_and_restart_aborted(self):
        for state_name in ("timeout", "aborted"):
            with self.subTest(state=state_name):
                job_id = f"receipt-{state_name}-1"
                directory = self.output_root / job_id
                directory.mkdir(exist_ok=True)
                state = {"job_id": job_id, "site_id": 1, "operation": "programming",
                         "state": state_name, "job_binding": {"job_binding_sha256": "b" * 64}}
                result = {"job_id": job_id, "site_id": 1, "operation": "programming",
                          "state": state_name, "error": {"error_code": "E9002"}}
                (directory / "job_state.json").write_text(json.dumps(state))
                (directory / "result.json").write_text(json.dumps(result))
                status, payload, _ = self.request("GET", f"/api/jobs/{job_id}/receipt")
                self.assertEqual(status, 200)
                self.assertEqual(payload["job"]["state"], state_name)

        job_id = "receipt-restart-aborted-1"
        directory = self.output_root / job_id
        directory.mkdir(exist_ok=True)
        state = {"job_id": job_id, "site_id": 1, "operation": "programming",
                 "state": "running", "job_binding": {"job_binding_sha256": "c" * 64}}
        (directory / "job_state.json").write_text(json.dumps(state))
        # Simulate a crash between result and terminal state writes.
        (directory / "result.json").write_text(json.dumps({
            "job_id": job_id, "site_id": 1, "operation": "programming", "state": "success"}))
        self.assertEqual(OutputManager(self.output_root).recover_incomplete(), [job_id])
        status, payload, _ = self.request("GET", f"/api/jobs/{job_id}/receipt")
        self.assertEqual(status, 200)
        self.assertEqual(payload["job"]["state"], "aborted")
        self.assertEqual(payload["job"]["result"]["state"], "aborted")
        self.assertEqual(payload["job"]["job_binding"], state["job_binding"])

    def test_terminal_evidence_ack_is_identity_bound_and_keeps_fail_diagnostics_readable(self):
        job_id = "receipt-ack-1"
        directory = self.output_root / job_id
        directory.mkdir()
        state = {"job_id": job_id, "site_id": 1, "operation": "programming",
                 "state": "failed", "job_binding": {"ppu_id": "ppu-test"}}
        (directory / "job_state.json").write_text(json.dumps(state))
        (directory / "result.json").write_text(json.dumps({
            "job_id": job_id, "site_id": 1, "operation": "programming", "state": "failed"}))
        root = self.output_root
        class AckClient(FakeClient):
            async def acknowledge_terminal_evidence(self, ppu_id, site_id, job_id, **proof):
                OutputManager(root).acknowledge_evidence(ppu_id, site_id, job_id, **proof)
                return {"ok": True}
        self.addCleanup(setattr, PlasmaWebHandler, "client_factory", PlasmaWebHandler.client_factory)
        PlasmaWebHandler.client_factory = staticmethod(AckClient)
        route = f"/api/jobs/{job_id}/evidence-ack"
        body = {"ppu_id": "wrong", "site_id": 1, "job_id": job_id,
                "verified_outcome": "FAIL", "safe_off_verified": True,
                "debug_evidence_sha256": "d" * 64}
        self.assertEqual(self.request("POST", route, body)[0], 400)
        self.assertTrue((directory / "result.json").exists())
        body["ppu_id"] = "ppu-test"
        for _ in range(2):
            self.assertEqual(self.request("POST", route, body)[0], 200)
        self.assertFalse(directory.exists())
        self.assertEqual(self.request("GET", f"/api/jobs/{job_id}/receipt")[0], 200)

    def test_verify_requires_programming_asset(self):
        FakeClient.last_requests = None
        status, payload, _ = self.request(
            "POST", "/api/jobs", {"jobs": [{"site_id": 1, "operation": "verify"}]}
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["submission_state"], "not_dispatched")
        self.assertIsNone(FakeClient.last_requests)

    def test_read_without_asset_uses_logical_range(self):
        status, _, _ = self.request(
            "POST", "/api/jobs", {"jobs": [{"site_id": 1, "operation": "read", "offset": 12, "length": 4}]}
        )
        self.assertEqual(status, 202)
        self.assertEqual(FakeClient.last_requests[0].image, b"")
        self.assertEqual(
            FakeClient.last_requests[0].map_data["sections"],
            [{"name": "flash", "address": 12, "length": 4}],
        )

    def test_read_rejects_invalid_range(self):
        status, payload, _ = self.request(
            "POST", "/api/jobs", {"jobs": [{"site_id": 1, "operation": "read", "offset": -1, "length": 4}]}
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])

    def test_read_rejects_non_integer_and_non_positive_ranges(self):
        invalid_ranges = [
            {"offset": True, "length": 4},
            {"offset": 1.5, "length": 4},
            {"offset": "1", "length": 4},
            {"offset": 0, "length": False},
            {"offset": 0, "length": 1.5},
            {"offset": 0, "length": "4"},
            {"offset": 0, "length": 0},
            {"offset": 0, "length": -1},
        ]
        for values in invalid_ranges:
            with self.subTest(**values):
                status, payload, _ = self.request(
                    "POST", "/api/jobs", {"jobs": [{"site_id": 1, "operation": "read", **values}]}
                )
                self.assertEqual(status, 400)
                self.assertFalse(payload["ok"])

    def test_download_is_job_scoped_and_binary(self):
        job_dir = self.output_root / "web-job-1"
        job_dir.mkdir(exist_ok=True)
        output = job_dir / "read_SITE1_flash.bin"
        output.write_bytes(b"\x01\x02\xff")
        (job_dir / "result.json").write_text(json.dumps({"output_files": [str(output)]}))
        status, payload, headers = self.request(
            "GET", "/api/jobs/web-job-1/files/read_SITE1_flash.bin"
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload, b"\x01\x02\xff")
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertIn("read_SITE1_flash.bin", headers["Content-Disposition"])

        other = self.output_root / "other-job"
        other.mkdir(exist_ok=True)
        secret = other / "secret.bin"
        secret.write_bytes(b"secret")
        status, payload, _ = self.request("GET", "/api/jobs/web-job-1/files/secret.bin")
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])

    def test_download_rejects_path_traversal(self):
        status, payload, _ = self.request(
            "GET", "/api/jobs/web-job-1/files/%2e%2e%2fresult.json"
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])

    def test_cancel(self):
        status, payload, _ = self.request("POST", "/api/jobs/web-job-1/cancel", {})
        self.assertEqual(status, 200)
        self.assertTrue(payload["job"]["cancel_requested"])

    def test_cors_preflight(self):
        status, payload, headers = self.request(
            "OPTIONS",
            "/api/jobs",
            headers={
                "Origin": "http://localhost:4173",
                "Access-Control-Request-Method": "POST",
            },
        )
        self.assertEqual(status, 204)
        self.assertIsNone(payload)
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
        self.assertIn("POST", headers["Access-Control-Allow-Methods"])


class StaticGatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name)
        cls.static_root = cls.root / "public"
        assets = cls.static_root / "assets"
        assets.mkdir(parents=True)
        (cls.static_root / "index.html").write_text("<html>Plasma test assets</html>")
        (assets / "app-1234.js").write_text("console.log('Plasma')")
        (cls.root / "private.txt").write_text("private")

        cls.handler = type("StaticPlasmaWebHandler", (PlasmaWebHandler,), {"static_root": cls.static_root})
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), cls.handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.temporary.cleanup()

    def request(self, path: str) -> tuple[int, bytes, dict[str, str]]:
        connection = HTTPConnection("127.0.0.1", self.server.server_port)
        connection.request("GET", path)
        response = connection.getresponse()
        payload = response.read()
        headers = dict(response.getheaders())
        connection.close()
        return response.status, payload, headers

    def test_root_and_spa_routes_share_the_existing_gateway_origin(self) -> None:
        for path in ("/", "/demo", "/fleet", "/fleet/programming", "/engineering", "/devices", "/ppu"):
            with self.subTest(path=path):
                status, payload, headers = self.request(path)
                self.assertEqual(status, 200)
                self.assertEqual(payload, b"<html>Plasma test assets</html>")
                self.assertTrue(headers["Content-Type"].startswith("text/html"))
                self.assertEqual(headers["Cache-Control"], "no-cache")

    def test_static_javascript_uses_content_type_and_immutable_cache(self) -> None:
        status, payload, headers = self.request("/assets/app-1234.js")
        self.assertEqual(status, 200)
        self.assertEqual(payload, b"console.log('Plasma')")
        self.assertIn("javascript", headers["Content-Type"])
        self.assertEqual(headers["Cache-Control"], "public, max-age=31536000, immutable")

    def test_unknown_api_routes_do_not_fall_back_to_the_spa(self) -> None:
        status, payload, headers = self.request("/api/missing")
        self.assertEqual(status, 404)
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        self.assertFalse(json.loads(payload)["ok"])

    def test_missing_assets_do_not_fall_back_to_the_spa(self) -> None:
        status, payload, _ = self.request("/assets/missing.js")
        self.assertEqual(status, 404)
        self.assertFalse(json.loads(payload)["ok"])

    def test_static_files_reject_encoded_directory_traversal(self) -> None:
        status, payload, _ = self.request("/%2e%2e/private.txt")
        self.assertEqual(status, 404)
        self.assertFalse(json.loads(payload)["ok"])


if __name__ == "__main__":
    unittest.main()
