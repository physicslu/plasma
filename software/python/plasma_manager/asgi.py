"""Controller-only ASGI transport candidate; not yet the installed entrypoint."""

from __future__ import annotations

from io import BytesIO
from urllib.parse import quote

from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from .server import MAX_MANAGER_REQUEST_BYTES, ManagerRequest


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
                    else quote(request.scope["path"], safe="/:@!path = request.scope["raw_path"].decode("ascii")'()*+,;=-._~"))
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
