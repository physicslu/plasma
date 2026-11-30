from fastapi.testclient import TestClient

from plasma_manager.asgi import create_app
from plasma_manager.bootstrap_server import BootstrapManagerRequest
from plasma_manager.server import ManagerRequest


def test_manager_health_uses_existing_contract():
    with TestClient(create_app(ManagerRequest)) as client:
        response = client.get("/api/health/live")
        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-type"] == "application/json; charset=utf-8"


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
