from __future__ import annotations

import json
import logging
import os
import time
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import ProxyHandler, Request, build_opener

from . import kept_connections
from .shared_control import SharedControlError


class PPUHTTPError(RuntimeError):
    """Raised when a configured PPU cannot satisfy the fleet-facing REST contract."""


class PPUTransportError(PPUHTTPError):
    """Raised when Manager cannot establish or complete HTTP transport to a PPU."""


def _malformed(path: str, exc: HTTPException) -> PPUHTTPError:
    """The PPU answered, but not with HTTP: that PPU's state is unconfirmed."""
    return PPUHTTPError(f"{path} returned malformed HTTP: {type(exc).__name__}")


# Manager-to-PPU traffic is a product-managed private network path. Inheriting a
# desktop/server host's ambient HTTP proxy can redirect credentials and payloads,
# change failure semantics, or block startup on OS proxy discovery. Use an explicit
# direct opener for every PPU request; proxying this control-plane path is not part of
# the Plasma deployment contract.
_DIRECT_HTTP = build_opener(ProxyHandler({}))


def _open(request: Request, timeout_s: float) -> Any:
    if kept_connections.applies(request):
        return kept_connections.open_get(request, timeout_s)
    return _DIRECT_HTTP.open(request, timeout=timeout_s)


_CF_ACCESS_ORIGIN_ENV = "PLASMA_MANAGER_CF_ACCESS_ORIGIN"
_CF_ACCESS_CLIENT_ID_ENV = "PLASMA_MANAGER_CF_ACCESS_CLIENT_ID"
_CF_ACCESS_CLIENT_SECRET_ENV = "PLASMA_MANAGER_CF_ACCESS_CLIENT_SECRET"


def _normalize_origin(value: str) -> str | None:
    parsed = urlsplit(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.hostname is None:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        return None
    return urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))


def _cloudflare_access_headers(endpoint: str) -> dict[str, str]:
    """Return deployment-scoped Cloudflare Access service-token headers.

    Service identity is transport/deployment state, not PPU registry state. The
    credentials therefore live only in the Manager process environment and are
    emitted only when the configured protected origin exactly matches this PPU
    endpoint. They are never serialized into registry snapshots or forwarded from
    Browser-controlled request headers.
    """

    origin = os.environ.get(_CF_ACCESS_ORIGIN_ENV)
    client_id = os.environ.get(_CF_ACCESS_CLIENT_ID_ENV)
    client_secret = os.environ.get(_CF_ACCESS_CLIENT_SECRET_ENV)
    configured = (origin, client_id, client_secret)
    if not any(value is not None for value in configured):
        return {}
    if not all(isinstance(value, str) and value.strip() for value in configured):
        raise SharedControlError("Manager Cloudflare Access service identity is incomplete")

    normalized_origin = _normalize_origin(origin or "")
    normalized_endpoint = _normalize_origin(endpoint)
    if normalized_origin is None:
        raise SharedControlError("Manager Cloudflare Access origin is invalid")
    if normalized_endpoint != normalized_origin:
        return {}
    return {
        "CF-Access-Client-Id": (client_id or "").strip(),
        "CF-Access-Client-Secret": (client_secret or "").strip(),
    }


class PPUHttpClient:
    def __init__(self, endpoint: str, timeout_s: float, *, write_signer=None) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.timeout_s = timeout_s
        self._service_headers = _cloudflare_access_headers(self.endpoint)
        # LOM-P2A-2 G13: when set, every POST is sent through the enrolled
        # controller signer ``(client, path, headers, body, timeout_s) ->
        # (status, headers, body)``, which uses ``_raw_relay`` underneath.
        self.write_signer = write_signer

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        accepted_statuses: frozenset[int],
        body: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        data = None if body is None else json.dumps(body, separators=(",", ":")).encode("utf-8")
        request_headers = {
            "Accept": "application/json",
            "User-Agent": "plasma-manager/1",
            **(headers or {}),
            **self._service_headers,
        }
        if data is not None and "Content-Type" not in request_headers:
            request_headers["Content-Type"] = "application/json"
        if method == "POST" and self.write_signer is not None:
            status, _headers, response_data = self.write_signer(
                self, path, {k: v for k, v in request_headers.items() if k not in self._service_headers},
                data, self.timeout_s if timeout_s is None else timeout_s)
            if status not in accepted_statuses:
                raise PPUHTTPError(f"{path} returned HTTP {status}")
            try:
                payload = json.loads(response_data)
            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
                raise PPUHTTPError(f"{path} returned invalid JSON") from exc
            if not isinstance(payload, dict):
                raise PPUHTTPError(f"{path} JSON payload must be an object")
            return status, payload
        request = Request(
            f"{self.endpoint}{path}",
            data=data,
            headers=request_headers,
            method=method,
        )
        try:
            try:
                response = _open(request, self.timeout_s if timeout_s is None else timeout_s)
            except HTTPError as exc:
                response = exc
            with response:
                status = int(response.status if hasattr(response, "status") else response.code)
                response_data = response.read()
        except (URLError, OSError, TimeoutError) as exc:
            raise PPUTransportError(f"{path} request failed: {exc}") from exc
        except HTTPException as exc:
            raise _malformed(path, exc) from exc

        if status not in accepted_statuses:
            raise PPUHTTPError(f"{path} returned HTTP {status}")
        try:
            payload = json.loads(response_data)
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            raise PPUHTTPError(f"{path} returned invalid JSON") from exc
        if not isinstance(payload, dict):
            raise PPUHTTPError(f"{path} JSON payload must be an object")
        return status, payload

    def relay(
        self,
        method: str,
        path_and_query: str,
        *,
        headers: dict[str, str],
        body: bytes | None,
        timeout_s: float,
        max_response_bytes: int,
        extra_response_headers: frozenset[str] = frozenset(),
    ) -> tuple[int, dict[str, str], bytes]:
        if method == "POST" and self.write_signer is not None:
            return self.write_signer(self, path_and_query, dict(headers), body, timeout_s)
        return self._raw_relay(method, path_and_query, headers=headers, body=body,
                               timeout_s=timeout_s, max_response_bytes=max_response_bytes,
                               extra_response_headers=extra_response_headers)

    def _raw_relay(
        self,
        method: str,
        path_and_query: str,
        *,
        headers: dict[str, str],
        body: bytes | None,
        timeout_s: float,
        max_response_bytes: int,
        extra_response_headers: frozenset[str] = frozenset(),
    ) -> tuple[int, dict[str, str], bytes]:
        """Relay one Manager-approved PPU REST request.

        The caller owns the route allowlist. This transport never chooses a target
        URL and never forwards arbitrary browser headers. HTTP error statuses from
        the PPU are returned verbatim so the PPU security/error contract remains
        authoritative; only transport/protocol failures become Manager errors.
        """
        request_headers = {
            "User-Agent": "plasma-manager/1",
            **headers,
            **self._service_headers,
        }
        request = Request(
            f"{self.endpoint}{path_and_query}",
            data=body,
            headers=request_headers,
            method=method,
        )
        observe_status = method == "GET" and path_and_query in {"/api/status", "/api/health/ready"}
        started = time.monotonic() if observe_status else 0.0
        phase = "response_headers"
        try:
            try:
                response = _open(request, timeout_s)
            except HTTPError as exc:
                response = exc
            with response:
                status = int(response.status if hasattr(response, "status") else response.code)
                response_headers = {
                    key: value
                    for key, value in response.headers.items()
                    if key.lower() in {
                        "content-type",
                        "content-disposition",
                        "cache-control",
                    } or key.lower() in extra_response_headers
                }
                phase = "response_body"
                response_data = response.read(max_response_bytes + 1)
        except (URLError, OSError, TimeoutError) as exc:
            if observe_status:
                cause = exc.reason if isinstance(exc, URLError) else exc
                logging.getLogger(__name__).warning(
                    "PPU status transport failed path=%s phase=%s cause=%s errno=%s winerror=%s elapsed_ms=%.1f",
                    path_and_query, phase, type(cause).__name__,
                    getattr(cause, "errno", None), getattr(cause, "winerror", None),
                    (time.monotonic() - started) * 1000,
                )
            raise PPUTransportError(f"{path_and_query} request failed: {exc}") from exc
        except HTTPException as exc:
            raise _malformed(path_and_query, exc) from exc

        if len(response_data) > max_response_bytes:
            raise PPUHTTPError(f"{path_and_query} response exceeds Manager relay limit")
        return status, response_headers, response_data

    def _get(
        self,
        path: str,
        accepted_statuses: frozenset[int],
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return self._request_json(
            "GET",
            path,
            accepted_statuses=accepted_statuses,
            headers=headers,
        )

    def liveness(self) -> tuple[int, dict[str, Any]]:
        return self._get("/api/health/live", frozenset({200}))

    def readiness(self) -> tuple[int, dict[str, Any]]:
        return self._get("/api/health/ready", frozenset({200, 503}))

    def node(self, *, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
        return self._get("/api/node", frozenset({200, 503}), headers=headers)

    def status(self) -> tuple[int, dict[str, Any]]:
        return self._get("/api/status", frozenset({200}))

    def ppu_network_settings(
        self,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return self._get("/api/settings/ppu-network", frozenset({200}), headers=headers)

    def update_ppu_network_settings(
        self,
        body: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return self._request_json(
            "POST",
            "/api/settings/ppu-network",
            accepted_statuses=frozenset({200}),
            body=body,
            headers=headers,
        )

    def network_activation(
        self,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return self._get(
            "/api/settings/ppu-network/activation",
            frozenset({200}),
            headers=headers,
        )

    def start_network_activation(
        self,
        body: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return self._request_json(
            "POST",
            "/api/settings/ppu-network/activation",
            accepted_statuses=frozenset({202}),
            body=body,
            headers=headers,
        )

    def commit_network_activation(
        self,
        activation_id: str,
        body: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        encoded = quote(activation_id, safe="")
        return self._request_json(
            "POST",
            f"/api/settings/ppu-network/activation/{encoded}/commit",
            accepted_statuses=frozenset({200}),
            body=body,
            headers=headers,
        )

    def openocd_control_plane(
        self,
        body: dict[str, Any],
        *,
        timeout_s: float,
    ) -> tuple[int, dict[str, Any]]:
        """Relay the fixed safe OpenOCD control-plane diagnostic to one PPU."""
        return self._request_json(
            "POST",
            "/api/engineering/diagnostics/openocd-control-plane",
            accepted_statuses=frozenset({200, 400, 404, 409, 422, 500, 502, 503, 504}),
            body=body,
            timeout_s=timeout_s,
        )

    def ps_loopback(
        self,
        body: dict[str, Any],
        *,
        timeout_s: float,
    ) -> tuple[int, dict[str, Any]]:
        """Relay the legacy fixed PS loopback route.

        New Managed Mode Console traffic uses the explicit Manager PPU relay
        allowlist. This helper remains for compatibility with the Phase-0 route.
        """
        return self._request_json(
            "POST",
            "/api/engineering/diagnostics/loopback",
            accepted_statuses=frozenset({200, 400, 404, 409, 422, 500, 502, 503, 504}),
            body=body,
            timeout_s=timeout_s,
        )
