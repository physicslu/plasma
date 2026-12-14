from fastapi.testclient import TestClient

from plasma_manager.asgi import create_app
from plasma_manager.bootstrap_server import BootstrapManagerRequest
from plasma_manager.server import ManagerRequest


def test_uvicorn_bind_is_dns_independent():
    import socket
    import time
    from threading import Thread
    from unittest.mock import patch

    import uvicorn

    server = uvicorn.Server(uvicorn.Config(create_app(ManagerRequest), host="127.0.0.1",
                                           port=0, lifespan="off", log_level="error"))
    with patch.object(socket, "getfqdn", side_effect=AssertionError("bind must not resolve FQDN")):
        thread = Thread(target=server.run, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            assert server.servers[0].sockets[0].getsockname()[0] == "127.0.0.1"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


def test_manager_health_uses_existing_contract():
    with TestClient(create_app(ManagerRequest)) as client:
        response = client.get("/api/health/live")
        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-type"] == "application/json; charset=utf-8"


def test_batch_observation_selection_and_invalid_views():
    selected = []

    class Batches:
        def status_batch(self, batch_id, *, observation=False):
            selected.append(observation)
            return {"ok": True, "batch": {"batch_id": batch_id}}

    class RequestType(BootstrapManagerRequest):
        def _batches(self):
            return Batches()

    path = "/api/programming/batches/" + "a" * 32
    with TestClient(create_app(RequestType)) as client:
        assert client.get(path).status_code == 200
        assert client.get(path + "?view=observation").status_code == 200
        assert selected == [False, True]
        for query in ("view=", "view=unknown", "view=detail&view=observation"):
            reply = client.get(path + "?" + query)
            assert reply.status_code == 400
            assert reply.json()["error"]["code"] == "invalid_request"
        assert selected == [False, True]


def test_unknown_mutations_preserve_read_only_contract():
    with TestClient(create_app(BootstrapManagerRequest)) as client:
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            response = client.request(method, "/api/fleet")
            assert response.status_code == 405
            assert response.json()["ok"] is False
            assert "read-only" in response.json()["error"]["message"]


def test_missing_route_is_json_not_found():
    with TestClient(create_app(ManagerRequest)) as client:
        response = client.get("/not-a-route")
        assert response.status_code == 404
        assert response.json() == {"ok": False, "error": {"message": "not found"}}


def test_binary_response_preserves_content_and_cache_headers():
    class BinaryRequest(ManagerRequest):
        def do_GET(self):
            self._raw_response(200, {
                "Content-Type": "application/octet-stream",
                "Content-Disposition": 'attachment; filename="read.bin"',
            }, b"\x00\xff\x80")

    with TestClient(create_app(BinaryRequest)) as client:
        response = client.get("/test")
        assert response.status_code == 200
        assert response.content == b"\x00\xff\x80"
        assert response.headers["content-disposition"] == 'attachment; filename="read.bin"'
        assert response.headers["content-type"] == "application/octet-stream"
        assert response.headers["content-length"] == "3"
        assert response.headers["cache-control"] == "no-store"


def test_raw_path_query_and_case_insensitive_headers_are_preserved():
    class EchoRequest(ManagerRequest):
        def do_GET(self):
            self._json(200, {
                "path": self.path,
                "idempotency": self.headers.get("Idempotency-Key"),
            })

    with TestClient(create_app(EchoRequest)) as client:
        response = client.get("/test/a%2Fb?q=a%2Bb", headers={"Idempotency-Key": "test-key"})
        assert response.json() == {"path": "/test/a%2Fb?q=a%2Bb", "idempotency": "test-key"}


def test_body_limit_prevents_policy_execution(monkeypatch):
    from plasma_manager import asgi

    class DenyExecutionRequest(ManagerRequest):
        def do_POST(self):
            raise AssertionError("oversized request reached domain policy")

    monkeypatch.setattr(asgi, "MAX_MANAGER_REQUEST_BYTES", 4)
    with TestClient(create_app(DenyExecutionRequest)) as client:
        response = client.post("/test", content=b"12345")
        assert response.status_code == 413
        assert response.json()["ok"] is False


def test_truncated_declared_body_is_rejected():
    class BodyRequest(ManagerRequest):
        def do_POST(self):
            try:
                self._read_raw_body()
            except ValueError as exc:
                self._json(400, {"ok": False, "error": {"message": str(exc)}})
                return
            self._json(200, {"ok": True})

    with TestClient(create_app(BodyRequest)) as client:
        response = client.post("/test", content=b"12", headers={"Content-Length": "4"})
        assert response.status_code == 400
        assert response.json()["ok"] is False


def test_configured_manager_request_uses_existing_owners(tmp_path):
    from plasma_manager.config import ManagerConfig
    from plasma_manager.server import configure_manager_request

    class ConfiguredRequest(BootstrapManagerRequest):
        pass

    config = ManagerConfig(registry_state_path=tmp_path / "registry.json",
                           observation_db_path=tmp_path / "observations.sqlite3")
    poller = configure_manager_request(config, ConfiguredRequest)
    assert ConfiguredRequest.poller is poller
    assert ConfiguredRequest.config is config
    assert ConfiguredRequest.registry_store is not None
    assert ConfiguredRequest.network_commissioning is not None
    assert ConfiguredRequest.aggregator is not None


def test_local_swagger_assets_and_read_only_documentation():
    with TestClient(create_app(BootstrapManagerRequest)) as client:
        page = client.get("/docs")
        assert page.status_code == 200
        assert "https://" not in page.text and "http://" not in page.text
        assert '"validatorUrl": null' in page.text
        assert '"supportedSubmitMethods": []' in page.text
        assert "connect-src 'self'" in page.headers["content-security-policy"]
        for name, media in (("swagger-ui-bundle.js", "application/javascript"),
                            ("swagger-ui.css", "text/css"), ("favicon.png", "image/png")):
            asset = client.get("/docs/assets/" + name)
            assert asset.status_code == 200 and asset.content
            assert asset.headers["content-type"].startswith(media)
        assert client.get("/docs/assets/unknown.js").status_code == 404
        schema = client.get("/openapi.json").json()
        assert "get" in schema["paths"]["/api/health/live"]
        assert "post" in schema["paths"]["/api/programming/batches"]
        assert schema["paths"]["/api/programming/batches/{batch_id}"]["get"]["parameters"][0]["name"] == "batch_id"
        assert "/{path}" not in schema["paths"]
        assert client.post("/api/fleet").status_code == 405
