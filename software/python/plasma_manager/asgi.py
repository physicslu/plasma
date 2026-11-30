"""Controller-only ASGI transport candidate; not yet the installed entrypoint."""

from __future__ import annotations

import argparse
from io import BytesIO
from pathlib import Path
from threading import Thread
from urllib.parse import quote

from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from .config import ManagerConfig, load_manager_config
from .server import (MAX_MANAGER_REQUEST_BYTES, ManagerRequest, PPUOperationGate,
                     configure_manager_request, warm_device_selector)


def create_app(request_type: type[ManagerRequest]) -> FastAPI:
    """Exercise the existing Manager policy on ASGI without a second policy owner.

    The caller supplies the configured request class. Explicit endpoint schemas
    and production lifecycle wiring are subsequent migration work.
    """
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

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

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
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
