"""Controller Manager ASGI transport; existing domain policy remains authoritative."""

from __future__ import annotations

import argparse
from importlib.metadata import distribution
from io import BytesIO
from pathlib import Path
from threading import Thread
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.openapi.docs import get_swagger_ui_html
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, Response

from .config import ManagerConfig, load_manager_config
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
    ("/api/programming/batches", "POST", "Start managed programming batch"),
    ("/api/programming/batches/{batch_id}", "GET", "Batch status"),
    ("/api/programming/batches/{batch_id}/cycles", "GET", "Batch cycle history"),
    ("/api/programming/batches/{batch_id}/stop", "POST", "Stop queueing batch work"),
    ("/api/programming/batches/{batch_id}/continue", "POST", "Continue managed batch"),
    ("/api/programming/starts", "POST", "Create programming start"),
    ("/api/programming/starts/{start_id}", "GET", "Reconcile start outcome"),
    ("/api/programming/starts/{start_id}/void", "POST", "Void programming start"),
    ("/api/programming/profiles", "GET", "List programming profiles"),
    ("/api/programming/profiles", "POST", "Create programming profile"),
    ("/api/programming/profiles/{profile_id}", "GET", "Read programming profile"),
    ("/api/programming/profiles/{profile_id}", "PUT", "Update programming profile"),
    ("/api/programming/profiles/{profile_id}", "DELETE", "Delete programming profile"),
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


def create_app(request_type: type[ManagerRequest]) -> FastAPI:
    """Expose one existing Manager policy with local, read-only API documentation."""
    app = FastAPI(title="Plasma Manager", version="3",
                  description="Manager-owned REST API overview. Existing Manager policy validates requests. Dynamic managed relay routes are not enumerated here.",
                  docs_url=None, redoc_url=None, openapi_url="/openapi.json", redirect_slashes=False)
    _add_docs(app)

    class ASGIManagerRequest(request_type):
        def __init__(self, request: Request, body: bytes) -> None:
            self.command = request.method
            raw_path = request.scope.get("raw_path")
            path = (raw_path.decode("ascii") if raw_path is not None
                    else quote(request.scope["path"], safe="/:@!$&'()*+,;=-._~"))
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

    async def dispatch(request: Request) -> Response:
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
        return await run_in_threadpool(context.dispatch)

    from .bootstrap_server import BootstrapManagerRequest
    documented = _DOCUMENTED_ROUTES
    if issubclass(request_type, BootstrapManagerRequest):
        documented += _PROGRAMMING_ROUTES
    for path, method, summary in documented:
        # FastAPI must not parse/validate request bodies before existing policy.
        # Declare path parameters only in OpenAPI metadata, not in the handler.
        parameters = [{"name": name, "in": "path", "required": True,
                       "schema": {"type": "string"}}
                      for name in ("batch_id", "start_id", "profile_id")
                      if "{" + name + "}" in path]
        app.add_api_route(path, dispatch, methods=[method], summary=summary,
                          name=method.lower() + "_" + path.strip("/").replace("/", "_").replace("{", "").replace("}", ""),
                          response_class=Response,
                          openapi_extra={"parameters": parameters})
    app.add_api_route("/{path:path}", dispatch, methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                      include_in_schema=False)
    return app


def serve(config: ManagerConfig) -> None:
    """Run the ASGI candidate with the same Manager-owned services."""
    import uvicorn
    from .bootstrap_server import BootstrapManagerRequest

    class ConfiguredManagerRequest(BootstrapManagerRequest):
        operation_gate = PPUOperationGate()
        bootstrap_coordinator = None
        programming_workflow = None
        programming_batches = None

    poller = configure_manager_request(config, ConfiguredManagerRequest)
    app = create_app(ConfiguredManagerRequest)
    server = uvicorn.Server(uvicorn.Config(
        app, host=config.host, port=config.port, workers=1,
        proxy_headers=False, ws="none", lifespan="off",
    ))
    poller.start(prime_cache=False)
    try:
        Thread(target=warm_device_selector, name="plasma-device-selector-warm", daemon=True).start()
        server.run()
        if not server.started:
            raise RuntimeError("Manager ASGI service did not start")
    finally:
        poller.stop(timeout_s=max(5.0, config.request_timeout_s * 4 + 1.0))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Plasma Manager ASGI candidate")
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    serve(load_manager_config(args.config))


if __name__ == "__main__":
    main()
