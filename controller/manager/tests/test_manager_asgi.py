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
    with TestClient(create_app(ManagerRequest), client=("127.0.0.1", 1)) as client:
        response = client.get("/api/health/live")
        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-type"] == "application/json; charset=utf-8"


def test_batch_observation_selection_and_invalid_views():
    selected = []

    class Batches:
        def status_batch(self, batch_id, *, observation=False, caller=None):
            selected.append(observation)
            return {"ok": True, "batch": {"batch_id": batch_id}}

    class RequestType(BootstrapManagerRequest):
        def _batches(self):
            return Batches()

    path = "/api/programming/batches/" + "a" * 32
    with TestClient(create_app(RequestType), client=("127.0.0.1", 1)) as client:
        assert client.get(path).status_code == 200
        assert client.get(path + "?view=observation").status_code == 200
        assert selected == [False, True]
        for query in ("view=", "view=unknown", "view=detail&view=observation"):
            reply = client.get(path + "?" + query)
            assert reply.status_code == 400
            assert reply.json()["error"]["code"] == "invalid_request"
        assert selected == [False, True]


def test_unknown_mutations_preserve_read_only_contract():
    with TestClient(create_app(BootstrapManagerRequest), client=("127.0.0.1", 1)) as client:
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            response = client.request(method, "/api/fleet")
            assert response.status_code == 405
            assert response.json()["ok"] is False
            assert "read-only" in response.json()["error"]["message"]


def test_missing_route_is_json_not_found():
    with TestClient(create_app(ManagerRequest), client=("127.0.0.1", 1)) as client:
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

    with TestClient(create_app(BinaryRequest), client=("127.0.0.1", 1)) as client:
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

    with TestClient(create_app(EchoRequest), client=("127.0.0.1", 1)) as client:
        response = client.get("/test/a%2Fb?q=a%2Bb", headers={"Idempotency-Key": "test-key"})
        assert response.json() == {"path": "/test/a%2Fb?q=a%2Bb", "idempotency": "test-key"}


def test_body_limit_prevents_policy_execution(monkeypatch):
    from plasma_manager import asgi

    class DenyExecutionRequest(ManagerRequest):
        def do_POST(self):
            raise AssertionError("oversized request reached domain policy")

    monkeypatch.setattr(asgi, "MAX_MANAGER_REQUEST_BYTES", 4)
    with TestClient(create_app(DenyExecutionRequest), client=("127.0.0.1", 1)) as client:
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

    with TestClient(create_app(BodyRequest), client=("127.0.0.1", 1)) as client:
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
    with TestClient(create_app(BootstrapManagerRequest), client=("127.0.0.1", 1)) as client:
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


class _IdlePPU:
    """A healthy IDLE PPU; ``rounds`` lists its requests per poll round."""

    requests: list[str] = []
    ppu = {"ppu_id": "ppu-a", "facility_id": "f", "model": "m", "display_name": "a", "site_count": 1,
           "enabled_site_count": 1, "operation_state": "IDLE", "revision": "r1"}

    def __init__(self, endpoint, timeout_s):
        self.endpoint = endpoint

    def liveness(self):
        self.requests.append("live")
        return 200, {"ok": True, "service": "plasma-web-rest-gateway", "gateway": "alive"}

    def readiness(self):
        self.requests.append("ready")
        return 200, {"ok": True, "gateway": "alive", "execution": "ready", "ppu_id": "ppu-a",
                     "operation_state": "IDLE", "revision": "r1"}

    def node(self):
        self.requests.append("node")
        return 200, {"ok": True, "contract_version": "1", "node_role": "ppu", "manager_required": False,
                     "ppu": self.ppu, "sites": [{"site_id": 1, "enabled": True, "state": "idle"}]}


def _serve(monkeypatch, root, while_running, port=0):
    """Run the real ``asgi.serve`` on a loopback port; ``while_running`` ends it."""
    import threading

    import uvicorn
    from plasma_manager import asgi
    from plasma_manager.config import ManagerConfig, PPURegistryEntry
    seen = {}
    configure = asgi.configure_manager_request

    def configured(config, request_type):
        poller = configure(config, request_type)
        request_type.aggregator.client_factory = _IdlePPU
        seen["type"] = request_type
        return poller

    serve_port = uvicorn.Server.run

    def run(server):
        seen["type"] = server.config.app.state.request_type   # the one holding the state

        def body():
            try:
                _wait(lambda: server.started)
                while_running(seen["type"])
            except BaseException as exc:  # noqa: BLE001 - re-raised by the test thread
                seen["error"] = exc
            finally:
                server.should_exit = True
        thread = threading.Thread(target=body, daemon=True)
        if while_running is not None:
            thread.start()
        serve_port(server)
        if while_running is not None:
            thread.join(15)
    _IdlePPU.requests = []
    monkeypatch.setattr(asgi, "configure_manager_request", configured)
    monkeypatch.setattr(asgi, "warm_device_selector", lambda: None)
    monkeypatch.setattr(uvicorn.Server, "run", run)
    asgi.serve(ManagerConfig(ppus=(PPURegistryEntry(endpoint="http://ppu", alias="a"),), port=port,
                             registry_state_path=root / "registry.json", poll_interval_s=0.05))
    if "error" in seen:
        raise seen["error"]


def _wait(condition, seconds=10):
    import time
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_a_started_manager_polls_idle_ppus_lightly_without_any_request(monkeypatch, tmp_path):
    """FIO-01 N9: the first programming request is not what enables it."""
    def running(request_type):
        requests = _IdlePPU.requests
        _wait(lambda: requests[-4:] == ["ready"] * 4)
        workflow = request_type.programming_workflow
        assert request_type.aggregator.open_work == workflow.has_open_work
        assert request_type.aggregator.on_status_observed == workflow.retry_terminal_evidence_acks
        assert request_type.poller.after_poll == [workflow.flush_log]
        workflow.production_log.notice("SYS", "INFO", "LOG.NOTICE", "pending line")
        _wait(lambda: workflow.production_log.oldest_pending_age_s() is None)
        assert request_type._programming() is workflow        # requests share it
        assert request_type.poller.after_poll == [workflow.flush_log]
        # Open work still gets the full round.
        request_type.aggregator.open_work = lambda _endpoint: True
        _wait(lambda: requests[-3:] == ["live", "ready", "node"])
    _serve(monkeypatch, tmp_path, running)


def test_a_manager_whose_event_log_is_refused_still_serves_and_retries(monkeypatch, tmp_path, capsys):
    from plasma_manager import production_log
    held = production_log.ProductionLog
    calls = []

    def locked(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise production_log.ProductionLogError("PRODUCTION_LOG_LOCKED", "in use")
        return held(*args, **kwargs)
    monkeypatch.setattr(production_log, "ProductionLog", locked)

    def running(request_type):
        requests = _IdlePPU.requests
        _wait(lambda: calls and requests.count("node") >= 3)   # full rounds, as before
        assert request_type.programming_workflow is None
        assert request_type.bootstrap_coordinator is not None
        assert request_type._programming().production_log is not None
        assert request_type.aggregator.open_work is not None
    _serve(monkeypatch, tmp_path, running)
    assert "programming workflow is not ready" in capsys.readouterr().err


def test_a_manager_that_does_not_get_its_port_never_opens_the_event_log(monkeypatch, tmp_path):
    import socket

    import pytest
    from plasma_manager import production_log
    opened = []
    monkeypatch.setattr(production_log, "ProductionLog", lambda *a, **k: opened.append(1))
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        with pytest.raises((SystemExit, RuntimeError)):
            _serve(monkeypatch, tmp_path, None, port=taken.getsockname()[1])
    assert opened == []
