import json
import time
from threading import Thread
from types import SimpleNamespace

import httpx
import uvicorn
from fastapi.testclient import TestClient

from plasma_manager import asgi
from plasma_manager.poller import InvalidationBroker
from plasma_manager.server import ManagerRequest


def test_sse_denies_unconfigured_unauthenticated_and_cross_origin(monkeypatch):
    broker = InvalidationBroker()
    class RequestType(ManagerRequest):
        poller = SimpleNamespace(invalidations=broker)

    monkeypatch.delenv(asgi._SSE_TOKEN_ENV, raising=False)
    with TestClient(asgi.create_app(RequestType), client=("127.0.0.1", 1)) as client:
        assert client.get("/api/events").status_code == 503
        monkeypatch.setenv(asgi._SSE_TOKEN_ENV, "s" * 40)
        assert client.get("/api/events").status_code == 401
        assert client.get("/api/events", headers={"Authorization": "Bearer wrong"}).status_code == 401
        headers = {"Authorization": "Bearer " + "s" * 40}
        assert client.get("/api/events?token=bad", headers=headers).status_code == 403
        assert client.get("/api/events", headers={**headers, "Origin": "https://foreign.invalid"}).status_code == 403
        assert client.get("/api/health/live").status_code == 200
        token = broker.subscribe()
        broker.unsubscribe(token)


def test_real_tcp_stream_heartbeat_capacity_disconnect_resync(monkeypatch):
    broker = InvalidationBroker(max_subscribers=1)
    class RequestType(ManagerRequest):
        poller = SimpleNamespace(invalidations=broker)

    monkeypatch.setenv(asgi._SSE_TOKEN_ENV, "s" * 40)
    monkeypatch.setattr(asgi, "_SSE_HEARTBEAT_S", 0.05)
    server = uvicorn.Server(uvicorn.Config(asgi.create_app(RequestType),
                            host="127.0.0.1", port=0, lifespan="off", log_level="error"))
    thread = Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        port = server.servers[0].sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}/api/events"
        headers = {"Authorization": "Bearer " + "s" * 40}
        with httpx.Client(timeout=5, trust_env=False) as client:
            with client.stream("GET", url, headers=headers) as response:
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("text/event-stream")
                lines = response.iter_lines()
                assert next(lines) == "event: invalidate"
                assert json.loads(next(lines)[6:]) == {"v": 1, "topics": ["resync"]}
                assert next(lines) == ""
                assert client.get(url, headers=headers).status_code == 503
                assert next(lines) == ": heartbeat"
                assert next(lines) == ""
                broker.publish("cycle")
                for line in lines:
                    if line.startswith("data: "):
                        assert json.loads(line[6:]) == {"v": 1, "topics": ["cycle"]}
                        break
                else:
                    raise AssertionError("cycle notification missing")
            deadline = time.monotonic() + 5
            while True:
                with client.stream("GET", url, headers=headers) as response:
                    if response.status_code == 200:
                        lines = response.iter_lines()
                        assert next(lines) == "event: invalidate"
                        assert json.loads(next(lines)[6:]) == {"v": 1, "topics": ["resync"]}
                        broker.close()
                        list(lines)
                        break
                    assert response.status_code == 503 and time.monotonic() < deadline
                time.sleep(0.05)
    finally:
        broker.close()
        server.should_exit = True
        thread.join(timeout=10)
        assert not thread.is_alive()
