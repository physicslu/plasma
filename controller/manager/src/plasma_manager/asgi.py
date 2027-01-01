"""Controller Manager ASGI transport; existing domain policy remains authoritative."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
from importlib.metadata import distribution
from io import BytesIO
from pathlib import Path
from threading import Thread
from urllib.parse import quote

from anyio import CapacityLimiter, to_thread
from fastapi import FastAPI, Request
from fastapi.openapi.docs import get_swagger_ui_html
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, Response, StreamingResponse

from .config import ManagerConfig, is_loopback, load_manager_config
from .machine_auth import MachineRefused
from .poller import InvalidationBroker
from .server import (MAX_MANAGER_REQUEST_BYTES, ManagerRequest, PPUOperationGate,
                     configure_manager_request, warm_device_selector)



# Only these local files are exposed. Do not mount third-party templates,
# OAuth helpers, ReDoc, or an arbitrary static directory.
_SWAGGER_ASSETS = {
    "swagger-ui-bundle.js": "application/javascript",
    "swagger-ui.css": "text/css",
    "favicon.png": "image/png",
}
_SWAGGER_ROOT = "/docs/assets"
_DOCS_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "font-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

# Explicitly document the stable Manager-owned endpoints; the legacy
# parser still authorizes every request, including dynamic relay routes.
# No framework body/parameter validation is inserted ahead of that policy.
_DOCUMENTED_ROUTES = (
    ("/api/health/live", "GET", "Manager liveness"),
    ("/api/registry", "GET", "Registry snapshot"),
    ("/api/registry", "POST", "Register PPU"),
    ("/api/fleet", "GET", "Fleet snapshot"),
    ("/api/devices/search", "GET", "Search qualified Device Catalog"),
)
_PROGRAMMING_ROUTES = (
    ("/api/mock-fleet", "GET", "Built-in Mock fleet state"),
    ("/api/mock-fleet/start", "POST", "Start the built-in Mock fleet"),
    ("/api/mock-fleet/stop", "POST", "Stop an idle built-in Mock fleet"),
    ("/api/programming/history", "GET", "Daily Controller production history"),
    ("/api/programming/unknown-runs", "GET", "Open OUTCOME_UNKNOWN runs"),
    ("/api/programming/unknown-runs/{run_id}", "GET", "One open OUTCOME_UNKNOWN run and its PPU record"),
    ("/api/programming/removed-ppu-acks", "GET", "Pending evidence ACKs of removed PPUs"),
    ("/api/programming/removed-ppu-acks", "POST", "Close them without an ACK"),
    ("/api/programming/batches", "POST", "Start managed programming batch"),
    ("/api/programming/batches/{batch_id}", "GET", "Batch status"),
    ("/api/programming/batches/{batch_id}/cycles", "GET", "Batch cycle history"),
    ("/api/programming/batches/{batch_id}/stop", "POST", "Stop queueing batch work"),
    ("/api/programming/batches/{batch_id}/continue", "POST", "Continue managed batch"),
    ("/api/programming/work-orders", "GET", "Open Work Orders"),
    ("/api/programming/work-orders", "POST", "Create or revise a Work Order"),
    ("/api/programming/work-orders/{work_order_id}", "GET", "Work Order counts and result"),
    ("/api/programming/work-orders/{work_order_id}/close", "POST", "End a Work Order early"),
    ("/api/programming/work-orders/{work_order_id}/handler-events", "POST", "Message of the order's Handler"),
    ("/api/programming/work-orders/{work_order_id}/site-cleared", "POST", "Owner: a person emptied the socket"),
    ("/api/programming/starts", "POST", "Create programming start"),
    ("/api/programming/starts/{start_id}", "GET", "Reconcile start outcome"),
    ("/api/programming/starts/{start_id}/void", "POST", "Void programming start"),
    ("/api/programming/profiles", "GET", "List programming profiles"),
    ("/api/programming/profiles", "POST", "Create programming profile"),
    ("/api/programming/profiles/{profile_id}", "GET", "Read programming profile"),
    ("/api/programming/profiles/{profile_id}", "PUT", "Update programming profile"),
    ("/api/programming/profiles/{profile_id}", "DELETE", "Delete programming profile"),
    ("/api/programming/fpga-images", "GET", "List FPGA Images for Projects"),
    ("/api/programming/projects", "POST", "Make a Project file"),
    ("/api/programming/projects/open", "POST", "Check a Project file"),
    ("/api/programming/projects/export", "POST", "Pack a Project file with its Programmer"),
    ("/api/programming/projects/import", "POST", "Check and unpack an exported Project"),
    ("/api/programming/production-log/events", "GET", "Production log Console events"),
    ("/api/programming/production-log/operator-events", "POST", "Record a browser-reported Console event"),
    ("/api/programming/production-log/files", "GET", "List production log files"),
    ("/api/programming/production-log/files/{name}", "GET", "Download production log file chunk"),
    ("/api/programming/production-log/rotate", "POST", "Start a new production log file"),
    ("/api/programming/production-log/settings", "GET", "Production log settings"),
    ("/api/programming/production-log/settings", "PUT", "Update production log settings"),
)


def _swagger_assets() -> dict[str, Path]:
    dist = distribution("fastapi-offline")
    assets = {}
    for name in _SWAGGER_ASSETS:
        files = [entry for entry in dist.files or ()
                 if str(entry).replace("\\", "/") == "fastapi_offline/static/" + name]
        if len(files) != 1:
            raise RuntimeError(f"local Swagger asset missing from wheel: {name}")
        file = Path(dist.locate_file(files[0]))
        if not file.is_file() or not file.stat().st_size:
            raise RuntimeError(f"local Swagger asset unavailable: {name}")
        assets[name] = file
    return assets


def _add_docs(app: FastAPI) -> None:
    assets = _swagger_assets()

    @app.get("/docs", include_in_schema=False)
    async def swagger():
        response = get_swagger_ui_html(
            openapi_url="/openapi.json", title="Plasma Manager API",
            swagger_js_url=f"{_SWAGGER_ROOT}/swagger-ui-bundle.js",
            swagger_css_url=f"{_SWAGGER_ROOT}/swagger-ui.css",
            swagger_favicon_url=f"{_SWAGGER_ROOT}/favicon.png",
            swagger_ui_parameters={"validatorUrl": None, "supportedSubmitMethods": [],
                                   "persistAuthorization": False},
        )
        response.headers.update(_DOCS_HEADERS)
        return response

    @app.get(_SWAGGER_ROOT + "/{name}", include_in_schema=False)
    async def swagger_asset(name: str):
        if name not in assets:
            return Response(status_code=404, headers=_DOCS_HEADERS)
        return FileResponse(assets[name], media_type=_SWAGGER_ASSETS[name], headers=_DOCS_HEADERS)


_SSE_TOKEN_ENV = "PLASMA_MANAGER_SSE_SERVICE_TOKEN"
_SSE_HEARTBEAT_S = 10.0
_SSE_HEADERS = {"Cache-Control": "no-store, no-transform",
                "X-Content-Type-Options": "nosniff", "X-Accel-Buffering": "no"}


def _sse_error(status: int, message: str) -> Response:
    return Response(json.dumps({"ok": False, "error": {"message": message}}),
                    status_code=status, media_type="application/json", headers=_SSE_HEADERS)


class _InvalidationStream(StreamingResponse):
    """Own a subscription from admission through the final ASGI send."""

    def __init__(self, broker: InvalidationBroker, token: object,
                 limiter: CapacityLimiter) -> None:
        self.broker = broker
        self.token = token
        self.limiter = limiter
        super().__init__(self._events(), media_type="text/event-stream",
                         headers=_SSE_HEADERS)

    async def _events(self):
        while True:
            # SSE waits must not consume the REST/domain default thread pool.
            topics = await to_thread.run_sync(
                self.broker.wait, self.token, _SSE_HEARTBEAT_S,
                abandon_on_cancel=True, limiter=self.limiter)
            if topics is None:
                return
            if not topics:
                yield ": heartbeat\n\n"
            else:
                payload = json.dumps({"v": 1, "topics": sorted(topics)},
                                     separators=(",", ":"))
                yield f"event: invalidate\ndata: {payload}\n\n"

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Also covers cancellation before the generator's first iteration.
            self.broker.unsubscribe(self.token)


def _refused(status: int, code: str, message: str) -> Response:
    return Response(json.dumps({"ok": False, "error": {"code": code, "message": message}}),
                    status_code=status, media_type="application/json",
                    headers={"Cache-Control": "no-store"})


class _LoopbackOnly:
    """Refuse a caller on another host on every route, whatever it sends.

    The configuration already allows only a loopback bind. This holds even if
    the application is ever served in another way: the peer address is the
    socket's own (no proxy header is read), and an unknown one is refused.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "lifespan" and not is_loopback((scope.get("client") or (None,))[0]):
            await _refused(403, "loopback_required",
                           "the Manager serves only its own host; nothing was done")(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _raw_path(request: Request) -> str:
    """The path exactly as the Manager policy parses it."""
    raw_path = request.scope.get("raw_path")
    return (raw_path.decode("ascii") if raw_path is not None
            else quote(request.scope["path"], safe="/:@!$&'()*+,;=-._~"))


def create_app(request_type: type[ManagerRequest]) -> FastAPI:
    """Expose one existing Manager policy with local, read-only API documentation."""
    app = FastAPI(title="Plasma Manager", version="3",
                  description="Manager-owned REST API overview. Existing Manager policy validates requests. Dynamic managed relay routes are not enumerated here.",
                  docs_url=None, redoc_url=None, openapi_url="/openapi.json", redirect_slashes=False)
    app.add_middleware(_LoopbackOnly)
    _add_docs(app)

    class ASGIManagerRequest(request_type):
        def __init__(self, request: Request, body: bytes) -> None:
            self.command = request.method
            path = _raw_path(request)
            query = request.scope["query_string"].decode("ascii")
            self.path = path + ("?" + query if query else "")
            self.headers = request.headers
            self.rfile = BytesIO(body)
            self.response = None

        def _read_raw_body(self) -> bytes:
            data = super()._read_raw_body()
            if len(data) != int(self.headers.get("Content-Length", "0")):
                raise ValueError("request body size is invalid")
            return data

        def _raw_response(self, status, headers, body):
            outgoing = {
                key: value for key, value in headers.items()
                if key.lower() not in {"connection", "transfer-encoding", "content-length"}
            }
            if not any(key.lower() == "cache-control" for key in outgoing):
                outgoing["Cache-Control"] = "no-store"
            self.response = Response(content=body, status_code=int(status), headers=outgoing)

        def dispatch(self) -> Response:
            getattr(self, "do_" + self.command)()
            if self.response is None:
                raise RuntimeError("Manager request completed without a response")
            return self.response

    # The class whose attributes hold the lazily created Manager state.
    app.state.request_type = ASGIManagerRequest

    async def dispatch(request: Request) -> Response:
        # Before the body is read. No browser writes here directly: the Web UI
        # goes through its BFF, which sends no Origin (AF01-D5).
        if request.method != "GET" and "origin" in request.headers:
            return _refused(403, "browser_write_refused",
                           "a browser cannot write to the Manager directly; nothing was done")
        caller = None
        supplied = request.headers.getlist("authorization")
        if supplied:
            try:
                caller = await run_in_threadpool(
                    request_type.machine_credentials.authorize, request.method,
                    _raw_path(request), supplied)
            except MachineRefused as exc:
                return _refused(exc.status, exc.code, str(exc))
        # Preserve the existing bounded body contract. Do not read an unbounded
        # upload into memory or invoke policy on an incomplete request.
        chunks = bytearray()
        async for chunk in request.stream():
            if len(chunks) + len(chunk) > MAX_MANAGER_REQUEST_BYTES:
                return Response(
                    content=b'{"ok": false, "error": {"message": "request body size is invalid"}}',
                    status_code=413,
                    headers={"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"},
                )
            chunks.extend(chunk)
        context = ASGIManagerRequest(request, bytes(chunks))
        context.caller = caller
        return await run_in_threadpool(context.dispatch)

    # Separate bounded worker capacity from ordinary REST dispatch. The
    # broker independently limits subscriptions to 64 by default.
    sse_limiter = CapacityLimiter(64)

    @app.get("/api/events", response_class=StreamingResponse,
             responses={200: {"content": {"text/event-stream": {}}}},
             summary="Authenticated Manager invalidation stream")
    async def events(request: Request) -> Response:
        expected = os.environ.get(_SSE_TOKEN_ENV, "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", expected):
            return _sse_error(503, "SSE is not configured")
        # Manager SSE is server-to-server only. Never authenticate by origin,
        # forwarded identity, loopback location or the maintenance cookie.
        if request.headers.get("origin") is not None or request.url.query:
            return _sse_error(403, "SSE request denied")
        supplied = request.headers.getlist("authorization")
        if len(supplied) != 1 or not hmac.compare_digest(
                supplied[0].encode("utf-8"), ("Bearer " + expected).encode("ascii")):
            return _sse_error(401, "SSE authorization required")
        broker = getattr(getattr(request_type, "poller", None), "invalidations", None)
        if broker is None:
            return _sse_error(503, "SSE is unavailable")
        try:
            token = broker.subscribe()
        except RuntimeError:
            return _sse_error(503, "SSE subscriptions unavailable")
        return _InvalidationStream(broker, token, sse_limiter)

    from .bootstrap_server import BootstrapManagerRequest
    documented = _DOCUMENTED_ROUTES
    if issubclass(request_type, BootstrapManagerRequest):
        documented += _PROGRAMMING_ROUTES
    for path, method, summary in documented:
        # FastAPI must not parse/validate request bodies before existing policy.
        # Declare path parameters only in OpenAPI metadata, not in the handler.
        parameters = [{"name": name, "in": "path", "required": True,
                       "schema": {"type": "string"}}
                      for name in ("batch_id", "start_id", "profile_id", "work_order_id")
                      if "{" + name + "}" in path]
        app.add_api_route(path, dispatch, methods=[method], summary=summary,
                          name=method.lower() + "_" + path.strip("/").replace("/", "_").replace("{", "").replace("}", ""),
                          response_class=Response,
                          openapi_extra={"parameters": parameters})
    app.add_api_route("/{path:path}", dispatch, methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                      include_in_schema=False)
    return app


def serve(config: ManagerConfig) -> None:
    """Run the Manager under one ASGI service process."""
    import uvicorn
    from .bootstrap_server import BootstrapManagerRequest

    class ConfiguredManagerRequest(BootstrapManagerRequest):
        operation_gate = PPUOperationGate()
        bootstrap_coordinator = None
        programming_workflow = None
        programming_batches = None
        mock_fleet = None

    poller = configure_manager_request(config, ConfiguredManagerRequest)
    app = create_app(ConfiguredManagerRequest)
    # The class that serves the requests holds the lazily created Manager
    # state; everything below uses that one class.
    serving = app.state.request_type

    class ManagerServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            # Only once the port is ours: a second Manager started by mistake
            # exits above and never opens the event log. In the background:
            # replaying a long log must not delay the first request.
            Thread(target=serving.prepare_programming,
                   name="plasma-programming-start", daemon=True).start()

        async def shutdown(self, sockets=None):
            # Wake indefinite streams before Uvicorn drains outstanding HTTP
            # work; preserve the existing REST graceful shutdown semantics.
            if poller.invalidations is not None:
                poller.invalidations.close()
            await super().shutdown(sockets=sockets)

    server = ManagerServer(uvicorn.Config(
        app, host=config.host, port=config.port, workers=1,
        proxy_headers=False, ws="none", lifespan="off",
    ))
    object.__new__(serving)._mock_fleet().forget_stopped()
    poller.start(prime_cache=False)
    try:
        Thread(target=warm_device_selector, name="plasma-device-selector-warm", daemon=True).start()
        server.run()
        if not server.started:
            raise RuntimeError("Manager ASGI service did not start")
    finally:
        if poller.invalidations is not None:
            poller.invalidations.close()
        poller.stop(timeout_s=max(5.0, config.request_timeout_s * 4 + 1.0))
        # CR09: a clean shutdown leaves no pending event-log line behind.
        workflow = serving.programming_workflow
        if workflow is not None:
            workflow.flush_log()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Plasma Manager (FastAPI/Uvicorn)")
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    serve(load_manager_config(args.config))


if __name__ == "__main__":
    main()
