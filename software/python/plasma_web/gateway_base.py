from __future__ import annotations

import argparse
import asyncio
import base64
import json
import mimetypes
import os
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from plasma_client.client import PlasmaClient
from plasma_core.assets import ProgrammingAsset
from plasma_core.enums import JobState, Operation
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.job_logging import replay_expired
from plasma_core.models import JobRequest, validate_job_id
from plasma_opf import bundle_v3

from .diagnostics import execute_ps_loopback
from .openocd_control_plane import execute_openocd_control_plane
from .engineering_targets import EngineeringPPUProvider, MockEngineeringPPUProvider


FLEET_CONTRACT_VERSION = "1"
WEB_REST_CONTRACT_VERSION = "3"
GATEWAY_SERVICE_NAME = "plasma-web-rest-gateway"


def _gateway_diagnostic(event: str, **fields: Any) -> None:
    print(
        json.dumps(
            {"component": GATEWAY_SERVICE_NAME, "event": event, **fields},
            ensure_ascii=False,
            sort_keys=True,
        ),
        flush=True,
    )


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _parse_site_id(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("site_id must be a positive integer starting at 1")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and value and value.isascii() and value.isdecimal():
        parsed = int(value)
    else:
        raise ValueError("site_id must be a positive integer starting at 1")
    if parsed < 1:
        raise ValueError("site_id must be a positive integer starting at 1")
    return parsed


def _with_rest_version(payload: dict[str, Any]) -> dict[str, Any]:
    return {**payload, "rest_contract_version": WEB_REST_CONTRACT_VERSION}


def _require_declared_keys(
    values: dict[str, Any],
    *,
    allowed: set[str],
    required: set[str] | None = None,
    label: str = "request",
) -> None:
    unknown = sorted(set(values) - allowed)
    if unknown:
        raise ValueError(f"{label} contains unexpected fields: {', '.join(unknown)}")
    missing = sorted((required or set()) - set(values))
    if missing:
        raise ValueError(f"{label} is missing required fields: {', '.join(missing)}")


def _query_value(query: dict[str, list[str]], name: str, *, required: bool = False) -> str | None:
    values = query.get(name)
    if not values:
        if required:
            raise ValueError(f"query parameter {name} is required")
        return None
    if len(values) != 1:
        raise ValueError(f"query parameter {name} must appear exactly once")
    if required and values[0] == "":
        raise ValueError(f"query parameter {name} is required")
    return values[0]


class PlasmaWebHandler(BaseHTTPRequestHandler):
    client_factory: Callable[[], PlasmaClient] = PlasmaClient
    engineering_provider: EngineeringPPUProvider | None = None
    max_body_bytes = 24 * 1024 * 1024
    allowed_origins = frozenset({"*"})
    output_root = Path("output")
    # Where the Plasma Server writes Job output (its ``server.output_root``).
    # The Gateway's own ``output_root`` holds Gateway state and may be a
    # different directory; ``None`` means both share ``output_root``.
    job_output_root: Path | None = None
    static_root: Path | None = None

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _extra_response_headers(self, status: int, data: bytes) -> dict[str, str]:
        """Hook for response proofs (G13 controller admission); none by default."""
        return {}

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        extra = self._extra_response_headers(int(status), data)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for key, value in extra.items():
            self.send_header(key, value)
        self._cors_headers()
        self.end_headers()
        self.wfile.write(data)

    def _binary_data(self, data: bytes, filename: str) -> None:
        extra = self._extra_response_headers(int(HTTPStatus.OK), data)
        self.send_response(HTTPStatus.OK)
        for key, value in extra.items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(data)

    def _binary(self, path: Path) -> None:
        self._binary_data(path.read_bytes(), path.name)

    def _static(self, request_path: str) -> bool:
        if self.static_root is None:
            return False

        root = self.static_root.resolve()
        relative_path = unquote(request_path).lstrip("/")
        candidate = (root / relative_path).resolve()
        if not candidate.is_relative_to(root):
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": {"message": "not found"}})
            return True

        if candidate.is_dir():
            candidate = candidate / "index.html"
        elif not candidate.is_file() and not Path(relative_path).suffix:
            candidate = root / "index.html"

        if not candidate.is_file():
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": {"message": "not found"}})
            return True

        content_type, _ = mimetypes.guess_type(candidate.name)
        if content_type is None:
            content_type = "application/octet-stream"
        elif content_type.startswith("text/") or content_type == "application/javascript":
            content_type += "; charset=utf-8"
        data = candidate.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header(
            "Cache-Control",
            "public, max-age=31536000, immutable"
            if candidate.parent.name == "assets"
            else "no-cache",
        )
        self.end_headers()
        self.wfile.write(data)
        return True

    def _cors_headers(self) -> None:
        origin = self.headers.get("Origin")
        if "*" in self.allowed_origins:
            self.send_header("Access-Control-Allow-Origin", "*")
        elif origin in self.allowed_origins:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")

    def _raw_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > self.max_body_bytes:
            raise ValueError("invalid request body size")
        return self.rfile.read(length)

    def _body(self) -> dict[str, Any]:
        value = json.loads(self._raw_body())
        if not isinstance(value, dict):
            raise ValueError("JSON body must be an object")
        return value

    def _error(self, exc: Exception, *, not_dispatched: bool = False) -> None:
        _gateway_diagnostic(
            "request_error",
            method=self.command,
            path=urlparse(self.path).path,
            error_type=type(exc).__name__,
            message=str(exc)[:300],
        )
        if isinstance(exc, PlasmaError):
            self._json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": {"error_code": exc.code.value, "message": exc.message},
                 **({"submission_state": "not_dispatched"} if not_dispatched else {})},
            )
        else:
            self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"message": str(exc)},
                                                **({"submission_state": "not_dispatched"}
                                                   if not_dispatched else {})})

    def _local_snapshot(self, *, resolve_resources: bool = True) -> dict[str, Any]:
        client = self.client_factory()
        snapshot = _run(client.status() if resolve_resources
                        else client.status(resolve_resources=False))
        if not isinstance(snapshot, dict) or snapshot.get("ok") is not True:
            raise RuntimeError("local Plasma Server is not ready")
        ppu = snapshot.get("ppu")
        if not isinstance(ppu, dict) or not ppu.get("ppu_id"):
            raise RuntimeError("local Plasma Server STATUS is missing canonical PPU identity")
        return snapshot

    def _execution_unavailable(self) -> None:
        self._json(
            HTTPStatus.SERVICE_UNAVAILABLE,
            {
                "ok": False,
                "gateway": "alive",
                "execution": "unavailable",
                "error": {"message": "local Plasma Server is unavailable"},
            },
        )

    def _engineering_unavailable(self) -> None:
        self._json(
            HTTPStatus.SERVICE_UNAVAILABLE,
            {
                "ok": False,
                "provider": "unavailable",
                "error": {"message": "Engineering PPU provider is not enabled"},
            },
        )

    @staticmethod
    def _engineering_target(path: str) -> tuple[str, str, list[str]] | None:
        parts = path.strip("/").split("/")
        if len(parts) < 5 or parts[:3] != ["api", "engineering", "targets"]:
            return None
        return unquote(parts[3]), unquote(parts[4]), [unquote(part) for part in parts[5:]]

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Content-Length", "0")
        self._cors_headers()
        self.end_headers()

    def do_GET(self) -> None:
        try:
            parsed = urlparse(self.path)
            if parsed.path == "/api/health/live":
                self._json(
                    HTTPStatus.OK,
                    {"ok": True, "service": GATEWAY_SERVICE_NAME, "gateway": "alive"},
                )
                return
            if parsed.path == "/api/health/ready":
                try:
                    snapshot = self._local_snapshot(resolve_resources=False)
                except Exception:
                    self._execution_unavailable()
                    return
                self._json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "service": GATEWAY_SERVICE_NAME,
                        "gateway": "alive",
                        "execution": "ready",
                        "ppu_id": snapshot["ppu"]["ppu_id"],
                    },
                )
                return
            if parsed.path == "/api/node":
                try:
                    snapshot = self._local_snapshot(resolve_resources=False)
                except Exception:
                    self._execution_unavailable()
                    return
                self._json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "contract_version": FLEET_CONTRACT_VERSION,
                        "rest_contract_version": WEB_REST_CONTRACT_VERSION,
                        "node_role": "ppu",
                        "manager_required": False,
                        "ppu": snapshot["ppu"],
                        "links": {
                            "status": "/api/status",
                            "jobs": "/api/jobs",
                            "liveness": "/api/health/live",
                            "readiness": "/api/health/ready",
                        },
                    },
                )
                return
            if parsed.path == "/api/engineering/targets":
                if self.engineering_provider is None:
                    self._engineering_unavailable()
                    return
                self._json(
                    HTTPStatus.OK,
                    _with_rest_version(self.engineering_provider.catalog()),
                )
                return

            engineering = self._engineering_target(parsed.path)
            if engineering is not None:
                if self.engineering_provider is None:
                    self._engineering_unavailable()
                    return
                facility_id, ppu_id, tail = engineering
                query = parse_qs(parsed.query, keep_blank_values=True)
                if tail == ["api", "status"]:
                    _require_declared_keys(query, allowed=set(), label="status query")
                    ppu_level_observation = True
                    started_at = time.monotonic()
                    if ppu_level_observation:
                        _gateway_diagnostic(
                            "engineering_ppu_status_start",
                            facility_id=facility_id,
                            ppu_id=ppu_id,
                        )
                    try:
                        payload = _run(
                            self.engineering_provider.status(
                                facility_id,
                                ppu_id,
                            )
                        )
                    except Exception as exc:
                        if ppu_level_observation:
                            _gateway_diagnostic(
                                "engineering_ppu_status_error",
                                facility_id=facility_id,
                                ppu_id=ppu_id,
                                elapsed_ms=round((time.monotonic() - started_at) * 1000, 3),
                                error_type=type(exc).__name__,
                            )
                        raise
                    if ppu_level_observation:
                        sites = payload.get("sites") if isinstance(payload, dict) else None
                        _gateway_diagnostic(
                            "engineering_ppu_status_ok",
                            facility_id=facility_id,
                            ppu_id=ppu_id,
                            elapsed_ms=round((time.monotonic() - started_at) * 1000, 3),
                            site_count=len(sites) if isinstance(sites, list) else None,
                        )
                    self._json(HTTPStatus.OK, payload)
                    return
                if len(tail) == 5 and tail[:2] == ["api", "jobs"] and tail[3] == "files":
                    job_id = tail[2]
                    filename = tail[4]
                    data = self.engineering_provider.read_output_file(
                        facility_id, ppu_id, job_id, filename
                    )
                    self._binary_data(data, filename)
                    return
                self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": {"message": "not found"}})
                return

            if parsed.path == "/api/status":
                query = parse_qs(parsed.query, keep_blank_values=True)
                _require_declared_keys(query, allowed=set(), label="status query")
                client = self.client_factory()
                observed = os.name == "nt" and getattr(self, "managed_mock_settings", None) is not None
                started = time.monotonic() if observed else None
                fetched = None
                try:
                    status = _run(client.status())
                    if started is not None:
                        fetched = time.monotonic()
                    self._json(HTTPStatus.OK, status)
                finally:
                    if started is not None:
                        ended = time.monotonic()
                        if ended - started >= 0.5:
                            try:
                                _gateway_diagnostic(
                                    "windows_mock_slow_status", runtime_host=client.host,
                                    started_monotonic=started, total_ms=round((ended - started) * 1000, 1),
                                    runtime_tcp_ms=(round((fetched - started) * 1000, 1)
                                                    if fetched is not None else None),
                                    http_write_ms=(round((ended - fetched) * 1000, 1)
                                                   if fetched is not None else None),
                                )
                            except OSError:
                                pass  # A diagnostic cannot alter the Status response.
                return
            parts = parsed.path.split("/")
            if len(parts) == 5 and parts[1:3] == ["api", "jobs"] and parts[4] == "receipt":
                self._receipt(parts[3])
                return
            if len(parts) == 6 and parts[1:3] == ["api", "jobs"] and parts[4] == "files":
                self._download(parts[3], unquote(parts[5]))
                return
            if parsed.path != "/api" and not parsed.path.startswith("/api/"):
                if self._static(parsed.path):
                    return
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": {"message": "not found"}})
        except Exception as exc:
            self._error(exc)

    def _download(self, job_id: str, filename: str) -> None:
        validate_job_id(job_id)
        if not filename or Path(filename).name != filename or filename in {".", ".."}:
            raise ValueError("invalid output filename")
        job_directory = ((self.job_output_root or self.output_root) / job_id).resolve()
        result_path = job_directory / "result.json"
        if not result_path.is_file():
            raise ValueError("job output is not available")
        result = json.loads(result_path.read_text(encoding="utf-8"))
        allowed: set[str] = set()
        for raw_path in result.get("output_files", []):
            output_path = Path(str(raw_path))
            if output_path.resolve().parent == job_directory:
                allowed.add(output_path.name)
        requested = (job_directory / filename).resolve()
        if requested.parent != job_directory or filename not in allowed or not requested.is_file():
            raise ValueError("output file does not belong to this job")
        self._binary(requested)

    def _receipt(self, job_id: str) -> None:
        """Read one persisted terminal Job for explicit recovery or diagnostics."""
        validate_job_id(job_id)
        directory = ((self.job_output_root or self.output_root) / job_id).resolve()
        root = (self.job_output_root or self.output_root).resolve()
        if directory.parent != root:
            raise ValueError("invalid job output path")
        if (directory / "retired-receipt.json").is_file() or replay_expired(root, job_id):
            self._json(HTTPStatus.GONE, {"ok": False, "error": {"code": "receipt_expired"}})
            return
        state_path, result_path = directory / "job_state.json", directory / "result.json"
        if state_path.resolve().parent != directory or result_path.resolve().parent != directory:
            raise ValueError("invalid Job receipt storage path")
        if not state_path.is_file() or not result_path.is_file():
            raise ValueError("terminal Job receipt is unavailable")
        if state_path.stat().st_size > 1024 * 1024 or result_path.stat().st_size > 1024 * 1024:
            raise ValueError("terminal Job receipt exceeds read limit")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        result = json.loads(result_path.read_text(encoding="utf-8"))
        if (not isinstance(state, dict) or not isinstance(result, dict)
                or state.get("job_id") != job_id or result.get("job_id") != job_id
                or state.get("site_id") != result.get("site_id")
                or state.get("operation") != result.get("operation")
                or state.get("state") != result.get("state")
                or not any(state.get("state") == member.value and member.terminal
                           for member in JobState)):
            raise ValueError("terminal Job receipt identity is inconsistent")
        self._json(HTTPStatus.OK, {"ok": True, "job": {
            "job_id": job_id, "site_id": state["site_id"],
            "operation": state["operation"], "state": state["state"],
            "attempt": state.get("attempt"), "job_binding": state.get("job_binding"),
            "original_job_binding": state.get("original_job_binding"),
            "stage": state.get("stage"), "stage_state": state.get("stage_state"),
            "stage_states": state.get("stage_states"),
            "stage_events": state.get("stage_events"),
            "attempt_history": state.get("attempt_history", result.get("attempt_history")),
            "progress_percent": state.get("progress_percent"),
            "bytes_done": state.get("bytes_done"), "bytes_total": state.get("bytes_total"),
            "result": result}})

    @staticmethod
    def _inline_asset(body: dict[str, Any]) -> ProgrammingAsset:
        encoded = body.get("asset_base64")
        if not isinstance(encoded, str) or not encoded:
            raise ValueError("program and verify require asset_base64")
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise ValueError("asset_base64 is invalid") from exc
        asset = ProgrammingAsset.from_upload(
            name=str(body["asset_name"]),
            asset_type=str(body["asset_type"]),
            asset_format=str(body["asset_format"]),
            data=data,
            sha256=str(body["asset_sha256"]),
        )
        declared_size = body["asset_size"]
        if isinstance(declared_size, bool) or not isinstance(declared_size, int) or declared_size != asset.size:
            raise ValueError("asset_size does not match decoded Asset length")
        return asset

    @staticmethod
    def _job_image_request(body: dict[str, Any], operation: Operation, *,
                           client_id: str, default_timeout_s: float,
                           decoded_image: bytes | None = None) -> JobRequest:
        """OFE-1B Job Image source: independent of the Resource Bundle.

        Exclusive with the Bundle reference and the legacy inline Asset. The
        Gateway checks Image SHA256/size/format/payload and the Binding's
        self-consistency; the PPU SiteManager re-derives the Resource Set and
        verifies the complete Binding under the Job lease. ``operation`` is the
        user's; it is never rewritten. No retry, no staging cache.
        """
        programming = operation is Operation.PROGRAMMING
        if programming:
            try:
                operations = bundle_v3.normalize_operations(body.get("operations"))
            except bundle_v3.BundleBuildError as exc:
                raise ValueError(f"operations list is invalid: {exc}") from exc
            image_operation = bundle_v3.operations_take_image(operations)
        else:
            image_operation = operation.value in bundle_v3.IMAGE_OPERATIONS
        selector = "operations" if programming else "operation"
        common = {"site_id", "job_id", selector, "timeout_s", "target", "provider", "profile", "job_binding",
                  "execution_intent", "mock_runtime"}
        required = {"site_id", selector, "target", "provider", "profile", "job_binding",
                    "execution_intent"}
        if image_operation:
            common |= {"image_asset", "asset_base64"}
            required |= {"image_asset", "asset_base64"}
        _require_declared_keys(body, allowed=common, required=required, label="Job Image request")
        site_id = _parse_site_id(body["site_id"])
        binding = body["job_binding"]
        for key in ("target", "provider", "profile"):
            if not isinstance(body[key], str) or not body[key]:
                raise ValueError(f"{key} must be a non-empty string")
        job_range = binding.get("range") if isinstance(binding, dict) else None
        if (not isinstance(binding, dict) or binding.get("schema") != bundle_v3.JOB_BINDING_SCHEMA
                or binding.get("operation") != operation.value
                or (programming and binding.get("operations") != operations)
                or (not programming and "operations" in binding)
                or binding.get("site_id") != site_id
                or binding.get("icpn") != body["target"]
                or binding.get("profile") != body["profile"]
                or not isinstance(job_range, dict)
                or type(job_range.get("address")) is not int
                or type(job_range.get("length")) is not int):
            raise ValueError("job_binding does not match this Job request")
        # Programming Profile v2: the Manager's requested Completion Policy and
        # the Profile / installed-capability digests it planned with. The PPU
        # re-derives all of them and refuses a mismatch before any Site work.
        intent = body["execution_intent"]
        if (not isinstance(intent, dict) or set(intent) != {
                "target_finalization", "profile_snapshot_sha256",
                "provider_capabilities_sha256"}
                or intent["target_finalization"] not in bundle_v3.COMPLETION_POLICIES
                or not all(isinstance(intent[k], str) and bundle_v3.HEX64.fullmatch(intent[k])
                           for k in ("profile_snapshot_sha256",
                                     "provider_capabilities_sha256"))):
            raise ValueError("execution_intent is invalid")
        image = b""
        metadata: dict[str, Any] = {
            "provider": body["provider"], "profile": body["profile"], "job_binding": binding,
            "execution_intent": dict(intent),
        }
        if "mock_runtime" in body:
            if not isinstance(body["mock_runtime"], dict):
                raise ValueError("mock_runtime must be an object")
            metadata["mock_runtime"] = body["mock_runtime"]
        map_data: dict[str, Any] = {}
        if image_operation:
            try:
                declared = bundle_v3.parse_image_asset(body["image_asset"])
            except bundle_v3.BundleBuildError as exc:
                raise ValueError(f"image_asset is invalid: {exc}") from exc
            if binding.get("image_asset_sha256") != bundle_v3.image_asset_sha256(declared):
                raise ValueError("job_binding does not bind this image_asset")
            if binding.get("icpn") != declared["icpn"]:
                raise ValueError("image_asset target does not match job_binding")
            encoded = body["asset_base64"]
            if not isinstance(encoded, str) or not encoded:
                raise ValueError("asset_base64 is required")
            if decoded_image is None:
                try:
                    data = base64.b64decode(encoded, validate=True)
                except ValueError as exc:
                    raise ValueError("asset_base64 is invalid") from exc
            else:
                data = decoded_image
            # Reuse the existing Programming Asset -> Normalized Image path.
            asset = ProgrammingAsset.from_upload(
                name=f"job-image-{declared['sha256'][:16]}.bin", asset_type="image",
                asset_format=declared["format"], data=data, sha256=declared["sha256"])
            if asset.size != declared["size"]:
                raise ValueError("image_asset size does not match decoded Image length")
            normalized = asset.normalize_image()
            if normalized.data != data:
                raise ValueError("Job Image normalization changed the payload")
            image = normalized.data
            metadata.update({
                "job_image_asset": declared,
                "image_name": normalized.name,
                "source_asset_name": asset.name,
                "source_asset_sha256": asset.sha256,
                "source_asset_type": asset.asset_type.value,
                "source_asset_format": asset.asset_format.value,
            })
        else:
            if binding.get("image_asset_sha256") is not None:
                raise ValueError(f"{operation.value} carries no Image")
            if operation is Operation.READ:
                map_data = {"sections": [{"name": "flash", "address": job_range["address"],
                                          "length": job_range["length"]}]}
        return JobRequest(
            site_id=site_id, job_id=body.get("job_id"), operation=operation, image=image, map_data=map_data,
            timeout_s=float(body.get("timeout_s", default_timeout_s)),
            client_id=client_id, target=body["target"], metadata=metadata,
            max_retries=0,
        )

    def _job_request(
        self,
        body: dict[str, Any],
        *,
        client_id: str,
        default_timeout_s: float = 30.0,
        decoded_image: bytes | None = None,
    ) -> JobRequest:
        _require_declared_keys(
            body,
            allowed={
                "site_id",
                "job_id",
                "operation",
                "timeout_s",
                "map_data",
                "offset",
                "length",
                "asset_name",
                "asset_type",
                "asset_format",
                "asset_size",
                "asset_sha256",
                "asset_base64",
                "job_binding",
                "execution_intent",
                "image_asset",
                "operations",
                "target",
                "provider",
                "profile",
                "mock_runtime",
            },
            required={"site_id", "operation"} if "operations" not in body else {"site_id", "operations"},
            label="job request",
        )
        if "operations" in body:
            # Formal model: one programming Job with an ordered operations list.
            if "operation" in body or "job_binding" not in body:
                raise ValueError(
                    "an operations list is one programming Job with a Job Binding and no "
                    "separate operation")
            return self._job_image_request(body, Operation.PROGRAMMING, client_id=client_id,
                                           default_timeout_s=default_timeout_s,
                                           decoded_image=decoded_image)
        operation = Operation(str(body["operation"]))
        if operation not in {
            Operation.ERASE, Operation.PROGRAM, Operation.VERIFY, Operation.READ,
        }:
            raise ValueError("web gateway supports programming operations[] and independent read")
        target = body.get("target")
        if target is not None and (not isinstance(target, str) or not target):
            raise ValueError("target must be a non-empty exact ICPN string")

        if "job_binding" in body or "image_asset" in body:
            return self._job_image_request(body, operation, client_id=client_id,
                                           default_timeout_s=default_timeout_s,
                                           decoded_image=decoded_image)

        common_fields = {"site_id", "job_id", "operation", "timeout_s", "map_data", "target", "provider", "profile"}
        image_operations = {Operation.PROGRAM, Operation.VERIFY}
        if operation is Operation.READ:
            allowed_fields = common_fields | {"offset", "length"}
        elif operation in image_operations:
            asset_fields = {
                "asset_name",
                "asset_type",
                "asset_format",
                "asset_size",
                "asset_sha256",
                "asset_base64",
            }
            allowed_fields = common_fields | asset_fields
            required_fields = {"site_id", "operation"} | asset_fields
            _require_declared_keys(
                body,
                allowed=allowed_fields,
                required=required_fields,
                label="job request",
            )
        else:
            allowed_fields = common_fields

        if operation not in image_operations:
            _require_declared_keys(
                body,
                allowed=allowed_fields,
                required={"site_id", "operation"},
                label="job request",
            )

        map_data = body.get("map_data") or {}
        if operation is Operation.READ:
            map_data = self._read_map(body, map_data)
        site_id = _parse_site_id(body["site_id"])
        image = b""
        metadata: dict[str, Any] = {}
        if "provider" in body or "profile" in body:
            if not all(isinstance(body.get(key), str) and body[key] for key in ("provider", "profile")):
                raise ValueError("provider and profile must both be non-empty strings")
            metadata.update(provider=body["provider"], profile=body["profile"])
        if operation in image_operations:
            asset = self._inline_asset(body)
            normalized = asset.normalize_image()
            image = normalized.data
            metadata.update({
                "image_name": normalized.name,
                "source_asset_name": asset.name,
                "source_asset_sha256": asset.sha256,
                "source_asset_type": asset.asset_type.value,
                "source_asset_format": asset.asset_format.value,
            })
        return JobRequest(
            site_id=site_id,
            job_id=body.get("job_id"),
            operation=operation,
            image=image,
            map_data=map_data,
            timeout_s=float(body.get("timeout_s", default_timeout_s)),
            client_id=client_id,
            target=target,
            metadata=metadata,
        )

    def do_POST(self) -> None:
        job_pre_dispatch = False
        try:
            parsed = urlparse(self.path)
            if parsed.path == "/api/engineering/diagnostics/loopback":
                try:
                    payload = _run(execute_ps_loopback(self._body(), self.client_factory))
                except PlasmaError as exc:
                    if exc.code in {ErrorCode.CONNECTION_FAILED, ErrorCode.CONNECTION_TIMEOUT}:
                        self._execution_unavailable()
                        return
                    raise
                self._json(HTTPStatus.OK, _with_rest_version(payload))
                return

            if parsed.path == "/api/engineering/diagnostics/openocd-control-plane":
                try:
                    payload = _run(
                        execute_openocd_control_plane(
                            self._body(),
                            self._local_snapshot(),
                        )
                    )
                except PlasmaError as exc:
                    status_by_code = {
                        ErrorCode.INVALID_ARGUMENT: HTTPStatus.BAD_REQUEST,
                        ErrorCode.SITE_INVALID: HTTPStatus.BAD_REQUEST,
                        ErrorCode.OPERATION_TIMEOUT: HTTPStatus.GATEWAY_TIMEOUT,
                        ErrorCode.CONNECTION_TIMEOUT: HTTPStatus.GATEWAY_TIMEOUT,
                        ErrorCode.CONNECTION_FAILED: HTTPStatus.SERVICE_UNAVAILABLE,
                        ErrorCode.INTERFACE_NOT_CONFIGURED: HTTPStatus.SERVICE_UNAVAILABLE,
                        ErrorCode.INTERFACE_FAILURE: HTTPStatus.SERVICE_UNAVAILABLE,
                    }
                    self._json(
                        status_by_code.get(exc.code, HTTPStatus.BAD_REQUEST),
                        {
                            "ok": False,
                            "error": {
                                "error_code": exc.code.value,
                                "message": exc.message,
                                "recoverable": exc.recoverable,
                                "context": dict(exc.context),
                            },
                            "execution_capability": "openocd-control-plane-only",
                            "hardware_runtime_ready": False,
                        },
                    )
                    return
                self._json(HTTPStatus.OK, _with_rest_version(payload))
                return

            if parsed.path.startswith("/api/jobs/") and parsed.path.endswith("/evidence-ack"):
                parts = parsed.path.split("/")
                if len(parts) != 5:
                    raise ValueError("invalid terminal evidence ACK path")
                body = self._body()
                fields = {"ppu_id", "site_id", "job_id", "verified_outcome",
                          "safe_off_verified", "debug_evidence_sha256"}
                _require_declared_keys(body, allowed=fields, required=fields, label="evidence ACK")
                if parts[3] != body["job_id"]:
                    raise ValueError("terminal evidence ACK Job mismatch")
                result = _run(self.client_factory().acknowledge_terminal_evidence(
                    body["ppu_id"], body["site_id"], body["job_id"],
                    verified_outcome=body["verified_outcome"],
                    safe_off_verified=body["safe_off_verified"],
                    debug_evidence_sha256=body["debug_evidence_sha256"]))
                self._json(HTTPStatus.OK, result)
                return
            if parsed.path.startswith("/api/jobs/") and parsed.path.endswith("/cancel"):
                job_id = parsed.path.split("/")[3]
                body = self._body()
                _require_declared_keys(body, allowed=set(), label="cancel request")
                self._json(HTTPStatus.OK, _run(self.client_factory().cancel(job_id)))
                return
            if parsed.path != "/api/jobs":
                self._json(
                    HTTPStatus.NOT_FOUND,
                    {"ok": False, "error": {"message": "not found"}},
                )
                return
            job_pre_dispatch = True
            body = self._body()
            _require_declared_keys(body, allowed={"jobs", "image_asset", "asset_base64"},
                                   required={"jobs"}, label="PPU Job command")
            jobs = body["jobs"]
            if not isinstance(jobs, list) or not 1 <= len(jobs) <= 32:
                raise ValueError("jobs must contain 1..32 Site requests")
            if any(not isinstance(job, dict) for job in jobs):
                raise ValueError("each Site Job must be an object")
            shared = {key: body[key] for key in ("image_asset", "asset_base64") if key in body}
            if any(set(job) & set(shared) for job in jobs):
                raise ValueError("Site Job cannot override shared Image")
            decoded_image = None
            if "asset_base64" in shared:
                encoded = shared["asset_base64"]
                if not isinstance(encoded, str) or not encoded:
                    raise ValueError("asset_base64 is required")
                try:
                    decoded_image = base64.b64decode(encoded, validate=True)
                except ValueError as exc:
                    raise ValueError("asset_base64 is invalid") from exc
            requests = [self._job_request({**job, **shared}, client_id="plasma-web",
                                          decoded_image=decoded_image)
                        for job in jobs]
            sites = [request.site_id for request in requests]
            if len(set(sites)) != len(sites):
                raise ValueError("duplicate site_id in PPU Job command")
            if len({request.job_id for request in requests}) != len(requests):
                raise ValueError("duplicate job_id in PPU Job command")
            job_pre_dispatch = False
            self._json(HTTPStatus.ACCEPTED,
                       _run(self.client_factory().start_many(requests)))
        except Exception as exc:
            self._error(exc, not_dispatched=job_pre_dispatch)

    @staticmethod
    def _read_map(body: dict[str, Any], map_data: Any) -> dict[str, Any]:
        if not isinstance(map_data, dict):
            raise ValueError("map_data must be an object")
        sections = map_data.get("sections")
        if sections is None:
            sections = [
                {
                    "name": "flash",
                    "offset": body.get("offset", 0),
                    "length": body.get("length", 256),
                }
            ]
        if not isinstance(sections, list) or not sections:
            raise ValueError("map_data.sections must be a non-empty array")
        normalized = []
        for index, section in enumerate(sections):
            if not isinstance(section, dict):
                raise ValueError(f"map section {index} must be an object")
            offset = section.get("offset", section.get("address"))
            length = section.get("length")
            if type(offset) is not int or type(length) is not int:
                raise ValueError(f"map section {index} range is invalid")
            if offset < 0 or length <= 0:
                raise ValueError(f"map section {index} range is invalid")
            normalized.append(
                {
                    "name": str(section.get("name", f"section{index}")),
                    "address": offset,
                    "length": length,
                }
            )
        return {**map_data, "sections": normalized}


def serve(
    host: str,
    port: int,
    plasma_host: str,
    plasma_port: int,
    cors_origins: tuple[str, ...] = ("*",),
    output_root: Path = Path("output"),
    engineering_provider: EngineeringPPUProvider | None = None,
    static_root: Path | None = None,
) -> None:
    PlasmaWebHandler.client_factory = staticmethod(lambda: PlasmaClient(plasma_host, plasma_port))
    PlasmaWebHandler.engineering_provider = engineering_provider
    PlasmaWebHandler.allowed_origins = frozenset(cors_origins)
    PlasmaWebHandler.output_root = output_root.resolve()
    PlasmaWebHandler.static_root = static_root.resolve() if static_root is not None else None
    server = ThreadingHTTPServer((host, port), PlasmaWebHandler)
    print(f"Plasma Web REST Gateway listening on http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Plasma browser REST gateway")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--plasma-host", default="127.0.0.1")
    parser.add_argument("--plasma-port", type=int, default=9900)
    parser.add_argument("--output-root", type=Path, default=Path("output"))
    parser.add_argument(
        "--static-root",
        type=Path,
        help="Serve a built Plasma Web Console and SPA routes from the Gateway origin",
    )
    parser.add_argument(
        "--cors-origin",
        action="append",
        dest="cors_origins",
        help="Allowed Web origin; repeat for multiple origins (prototype default: *)",
    )
    parser.add_argument(
        "--engineering-mock",
        action="store_true",
        help="Enable the server-side Engineering mock Facility/PPU provider",
    )
    parser.add_argument(
        "--engineering-mock-root",
        type=Path,
        default=Path("engineering-mock"),
        help="Output/log root for Engineering mock PPU runtimes",
    )
    parser.add_argument(
        "--engineering-mock-flash-size",
        type=int,
        default=4 * 1024 * 1024,
        help="Mock Flash bytes per Engineering Site (default: 4 MiB)",
    )
    args = parser.parse_args()

    if args.static_root is not None and not (args.static_root / "index.html").is_file():
        parser.error(f"static root must contain index.html: {args.static_root}")

    provider: MockEngineeringPPUProvider | None = None
    try:
        if args.engineering_mock:
            provider = MockEngineeringPPUProvider(
                args.engineering_mock_root,
                flash_size_bytes=args.engineering_mock_flash_size,
            )
            provider.start()
            catalog = provider.catalog()
            print(
                "Engineering mock PPU provider ready: "
                f"{catalog['facility_count']} facilities / {catalog['ppu_count']} PPUs / "
                f"{catalog['site_count']} Sites"
            )
        serve(
            args.host,
            args.port,
            args.plasma_host,
            args.plasma_port,
            tuple(args.cors_origins or ["*"]),
            args.output_root,
            provider,
            args.static_root,
        )
    finally:
        if provider is not None:
            provider.close()


if __name__ == "__main__":
    main()
