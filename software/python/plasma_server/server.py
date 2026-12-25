from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import math
from pathlib import Path
from typing import Any

from plasma_core.config import PlasmaConfig, load_config
from plasma_core.diagnostics import (
    DIAGNOSTIC_PROTOCOL_VERSION,
    DIAGNOSTIC_REQUEST_MESSAGE_TYPE,
    DIAGNOSTIC_RESPONSE_MESSAGE_TYPE,
    ECHO_TRANSFORM,
    LOOPBACK_DIAGNOSTIC_TYPE,
    PS_LOOPBACK_ENDPOINT,
    crc32_hex,
    require_crc32,
    require_nonnegative_int,
    require_positive_int,
    require_test_id,
)
from plasma_core.enums import Operation
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.mock_image_store import default_mock_image_store
from plasma_core.models import (
    LOCAL_MOCK_BLOB_SCHEME,
    ErrorDetail,
    ExecutionImageRef,
    JobRequest,
    new_job_id,
)
from plasma_core.protocol import (
    PROTOCOL_VERSION,
    Frame,
    ProtocolLimits,
    encode_frame,
    read_frame,
)

from .site_manager import ReceiptScan, SiteManager


class PlasmaServer:
    _time_sync: asyncio.Task[Any] | None = None

    def __init__(self, config: PlasmaConfig, manager: SiteManager | None = None) -> None:
        self.config = config
        self.manager = manager or SiteManager(config)
        self._server: asyncio.Server | None = None
        self.limits = ProtocolLimits(
            metadata=config.server.max_metadata_bytes,
            map_data=config.server.max_map_bytes,
            binary=config.server.max_binary_bytes,
        )

    @property
    def address(self) -> tuple[str, int]:
        if self._server is None or not self._server.sockets:
            raise RuntimeError("server is not started")
        host, port = self._server.sockets[0].getsockname()[:2]
        return str(host), int(port)

    async def start(self) -> None:
        await self.manager.start()
        self._server = await asyncio.start_server(
            self._handle_connection,
            host=self.config.server.host,
            port=self.config.server.port,
        )
        self.manager.server_log.event(
            "INFO",
            "server_started",
            ppu_id=self.config.ppu.id,
            facility_id=self.config.ppu.facility_id,
            protocol_version=PROTOCOL_VERSION,
            host=self.address[0],
            port=self.address[1],
        )

    async def close(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        await self.manager.shutdown()

    async def serve_forever(self) -> None:
        if self._server is None:
            await self.start()
        assert self._server is not None
        async with self._server:
            await self._server.serve_forever()

    @staticmethod
    def _site_id_from_wire(metadata: dict[str, Any], *, required: bool) -> int | None:
        version = metadata.get("protocol_version")
        if version != PROTOCOL_VERSION:
            raise PlasmaError(
                ErrorCode.PROTOCOL_VERSION_UNSUPPORTED,
                f"unsupported protocol version: {version!r}",
            )
        raw = metadata.get("site_id")
        if raw is None and not required:
            return None
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "site_id must be a JSON integer")
        if raw < 1:
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "site_id must start at 1")
        return raw

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer = writer.get_extra_info("peername")
        job_id: str | None = None
        site_id: int | None = None
        operation: str | None = None
        try:
            frame = await read_frame(reader, self.limits)
            job_id = frame.metadata.get("job_id")
            site_id = self._site_id_from_wire(frame.metadata, required=False)
            operation = frame.metadata.get("operation")
            response = await self._dispatch(frame, peer)
        except PlasmaError as exc:
            detail = ErrorDetail.from_exception(
                exc,
                site_id=site_id,
                job_id=job_id,
                operation=operation,
            )
            response = Frame(
                metadata={
                    "protocol_version": PROTOCOL_VERSION,
                    "message_type": "response",
                    "ok": False,
                    "error": detail.to_dict(),
                }
            )
            self.manager.server_log.event(
                "ERROR",
                "request_failed",
                peer=peer,
                job_id=job_id,
                site_id=site_id,
                operation=operation,
                error_code=exc.code.value,
                message=exc.message,
            )
        except Exception as exc:
            error = PlasmaError(
                ErrorCode.INTERNAL_ERROR,
                "unexpected server error",
                original_exception=exc,
            )
            response = Frame(
                metadata={
                    "protocol_version": PROTOCOL_VERSION,
                    "message_type": "response",
                    "ok": False,
                    "error": ErrorDetail.from_exception(error).to_dict(),
                }
            )
            self.manager.server_log.event("ERROR", "server_exception", peer=peer, error=str(exc))

        try:
            writer.write(encode_frame(response, self.limits))
            await writer.drain()
        except (ConnectionError, BrokenPipeError):
            self.manager.server_log.event("WARNING", "response_connection_lost", peer=peer, job_id=job_id)
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    def _dispatch_diagnostic(self, frame: Frame, peer: Any) -> Frame:
        metadata = frame.metadata
        allowed = {
            "protocol_version",
            "message_type",
            "diagnostic_type",
            "diagnostic_version",
            "endpoint",
            "test_id",
            "sequence",
            "transform",
            "payload_length",
            "tx_crc32",
            "pattern",
            "seed",
        }
        unknown = sorted(set(metadata) - allowed)
        if unknown:
            raise PlasmaError(
                ErrorCode.INVALID_ARGUMENT,
                f"diagnostic request contains unexpected fields: {', '.join(unknown)}",
            )
        if metadata.get("diagnostic_type") != LOOPBACK_DIAGNOSTIC_TYPE:
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED, "unsupported diagnostic_type")
        if metadata.get("diagnostic_version") != DIAGNOSTIC_PROTOCOL_VERSION:
            raise PlasmaError(
                ErrorCode.PROTOCOL_VERSION_UNSUPPORTED,
                f"unsupported diagnostic version: {metadata.get('diagnostic_version')!r}",
            )
        endpoint = metadata.get("endpoint")
        if endpoint != PS_LOOPBACK_ENDPOINT:
            raise PlasmaError(
                ErrorCode.OPERATION_UNSUPPORTED,
                f"real-path loopback endpoint is not implemented: {endpoint!r}",
            )
        if metadata.get("transform") != ECHO_TRANSFORM:
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "PS loopback requires echo transform")

        test_id = require_test_id(metadata.get("test_id"))
        sequence = require_nonnegative_int(metadata.get("sequence"), "sequence")
        payload_length = require_positive_int(metadata.get("payload_length"), "payload_length")
        if payload_length != len(frame.binary):
            raise PlasmaError(
                ErrorCode.PROTOCOL_INCOMPLETE,
                "payload_length does not match diagnostic binary payload",
                context={"declared": payload_length, "actual": len(frame.binary)},
            )
        tx_crc32 = require_crc32(metadata.get("tx_crc32"), "tx_crc32")
        actual_crc32 = crc32_hex(frame.binary)
        if tx_crc32 != actual_crc32:
            raise PlasmaError(
                ErrorCode.PROTOCOL_CHECKSUM_MISMATCH,
                "tx_crc32 does not match diagnostic binary payload",
                context={"expected": tx_crc32, "actual": actual_crc32},
            )

        for field in ("pattern", "seed"):
            value = metadata.get(field)
            if value is not None and (not isinstance(value, str) or len(value) > 128):
                raise PlasmaError(ErrorCode.INVALID_ARGUMENT, f"{field} must be a string of at most 128 characters")

        self.manager.server_log.event(
            "INFO",
            "diagnostic_loopback_ps",
            peer=peer,
            ppu_id=self.config.ppu.id,
            facility_id=self.config.ppu.facility_id,
            test_id=test_id,
            sequence=sequence,
            payload_length=payload_length,
            crc32=actual_crc32,
        )
        return Frame(
            metadata={
                "protocol_version": PROTOCOL_VERSION,
                "message_type": DIAGNOSTIC_RESPONSE_MESSAGE_TYPE,
                "ok": True,
                "diagnostic_type": LOOPBACK_DIAGNOSTIC_TYPE,
                "diagnostic_version": DIAGNOSTIC_PROTOCOL_VERSION,
                "endpoint": PS_LOOPBACK_ENDPOINT,
                "source": PS_LOOPBACK_ENDPOINT,
                "test_id": test_id,
                "sequence": sequence,
                "transform": ECHO_TRANSFORM,
                "payload_length": payload_length,
                "tx_crc32": actual_crc32,
                "rx_crc32": actual_crc32,
                **({"pattern": metadata["pattern"]} if "pattern" in metadata else {}),
                **({"seed": metadata["seed"]} if "seed" in metadata else {}),
            },
            binary=frame.binary,
        )

    async def _time_sync_ended(self) -> None:
        """A Batch request behind a clock correction waits; it is not refused.
        So does a question about one Job, or its cancel: that Job may be
        waiting here, not yet registered, and "not found" would be untrue."""
        while self._time_sync is not None and not self._time_sync.done():
            await asyncio.wait({self._time_sync})

    async def _dispatch(self, frame: Frame, peer: Any, *,
                        scan: ReceiptScan | None = None) -> Frame:
        metadata = frame.metadata
        protocol_version = str(metadata["protocol_version"])
        if protocol_version != PROTOCOL_VERSION:
            raise PlasmaError(
                ErrorCode.PROTOCOL_VERSION_UNSUPPORTED,
                f"unsupported protocol version: {protocol_version!r}",
            )

        if metadata.get("message_type") == DIAGNOSTIC_REQUEST_MESSAGE_TYPE:
            return self._dispatch_diagnostic(frame, peer)

        if metadata.get("message_type") == "terminal_evidence_ack":
            if (frame.binary or frame.map_data or set(metadata) != {
                    "protocol_version", "message_type", "ppu_id", "site_id", "job_id",
                    "verified_outcome", "safe_off_verified", "debug_evidence_sha256"}):
                raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "invalid terminal evidence ACK")
            if metadata["ppu_id"] != self.config.ppu.id:
                raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "PPU ACK identity mismatch")
            try:
                ack = await self.manager.acknowledge_evidence(
                    metadata["ppu_id"], metadata["site_id"], metadata["job_id"],
                    verified_outcome=metadata["verified_outcome"],
                    safe_off_verified=metadata["safe_off_verified"],
                    debug_evidence_sha256=metadata["debug_evidence_sha256"])
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "invalid evidence ACK") from exc
            return self._success({"evidence_ack": ack})

        if metadata.get("message_type") == "resource_reservation":
            if (frame.binary or frame.map_data
                    or set(metadata) != {"protocol_version", "message_type", "action",
                                        "owner_id", "token", "expected"}):
                raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "reservation request is invalid")
            await self._time_sync_ended()
            return self._success(await asyncio.to_thread(
                self.manager.resource_reservation,
                metadata["action"], owner_id=metadata["owner_id"],
                token=metadata["token"], expected=metadata["expected"]))

        if metadata.get("message_type") == "pre_start_time_sync":
            if (frame.binary or frame.map_data
                    or set(metadata) != {"protocol_version", "message_type", "owner_id",
                                        "token", "threshold_ms", "budget_ms"}):
                raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "time sync request is invalid")
            await self._time_sync_ended()
            self._time_sync = asyncio.create_task(asyncio.to_thread(
                self.manager.pre_start_time_sync, owner_id=metadata["owner_id"],
                token=metadata["token"], threshold_ms=metadata["threshold_ms"],
                budget_ms=metadata["budget_ms"]))
            return self._success(await asyncio.shield(self._time_sync))

        if metadata.get("operation") == "jobs":
            jobs = frame.map_data.get("jobs")
            if (set(metadata) != {"protocol_version", "message_type", "operation"}
                    or metadata.get("message_type") != "request"
                    or set(frame.map_data) != {"jobs"}
                    or not isinstance(jobs, list) or not 1 <= len(jobs) <= 32):
                raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "jobs must contain 1..32 Site requests")
            if any(not isinstance(item, dict) or set(item) != {"metadata", "map_data"}
                   or not isinstance(item["metadata"], dict)
                   or not isinstance(item["map_data"], dict)
                   or item["metadata"].get("operation") == "jobs"
                   or item["metadata"].get("wait_for_completion") is not False
                   for item in jobs):
                raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "Job envelope is invalid")
            sites = [item["metadata"].get("site_id") for item in jobs]
            if (any(type(site) is not int or site < 1 for site in sites)
                    or len(set(sites)) != len(sites)):
                raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "jobs contain invalid or duplicate site_id")
            job_ids = [item["metadata"].get("job_id") for item in jobs]
            if (any(type(job_id) is not str or not job_id for job_id in job_ids)
                    or len(set(job_ids)) != len(job_ids)):
                raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "jobs contain missing or duplicate job_id")
            admissions = []
            scan = self.manager.scan_receipts()  # one look for every Job of this command
            for site, item in zip(sites, jobs, strict=True):
                nested = item.get("metadata")
                map_data = item.get("map_data")
                job_id = nested.get("job_id")
                try:
                    result = await self._dispatch(Frame(metadata=nested, map_data=map_data,
                                                        binary=frame.binary), peer, scan=scan)
                    accepted = result.metadata["job"]
                    admissions.append({"site_id": site, "job_id": job_id,
                                       "accepted": True, "job": {
                                           "site_id": accepted["site_id"],
                                           "job_id": accepted["job_id"],
                                           "state": accepted["state"]}})
                except PlasmaError as exc:
                    if exc.code is not ErrorCode.DUPLICATE_JOB:
                        try:
                            runtime = self.manager.registry.get(job_id)
                            if runtime.admission is not None:  # still undecided: not accepted yet
                                await asyncio.wait({runtime.admission})
                                runtime = self.manager.registry.get(job_id)
                        except PlasmaError:
                            runtime = None
                        if runtime is not None and runtime.request.site_id == site:
                            accepted = runtime.snapshot(protocol_version)
                            admissions.append({"site_id": site, "job_id": job_id,
                                               "accepted": True, "job": {
                                                   "site_id": accepted["site_id"],
                                                   "job_id": accepted["job_id"],
                                                   "state": accepted["state"]}})
                            continue
                    admissions.append({"site_id": site, "job_id": job_id,
                                       "accepted": False,
                                       "not_enqueued": exc.code is not ErrorCode.DUPLICATE_JOB,
                                       "error": ErrorDetail.from_exception(exc, site_id=site,
                                                                           job_id=job_id).to_dict()})
            return self._success({"admissions": admissions})

        try:
            operation = Operation(str(metadata["operation"]))
        except (KeyError, ValueError) as exc:
            raise PlasmaError(
                ErrorCode.OPERATION_UNSUPPORTED,
                f"invalid operation: {metadata.get('operation')!r}",
                original_exception=exc,
            ) from exc

        if operation is Operation.STATUS:
            site_id = self._site_id_from_wire(metadata, required=False)
            if metadata.get("target_job_id") is not None:
                await self._time_sync_ended()
            full = metadata.get("resolve_resources") is not False
            result = self.manager.status(
                site_id=site_id,
                job_id=metadata.get("target_job_id"),
                protocol_version=protocol_version,
                resolve_resources=full,
                observed=(await asyncio.to_thread(
                    self.manager.observe_storage, site_id, protocol_version)
                    if full and not metadata.get("target_job_id") else None),
            )
            self.manager.save_isolation_soon()
            terminal = result.pop("terminal_evidence", None)
            if terminal is None:
                return self._success(result)
            response = self._success(result)
            response.map_data = {"terminal_evidence": terminal}
            return response

        if operation is Operation.CANCEL:
            target_job_id = metadata.get("target_job_id")
            if not target_job_id:
                raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "cancel requires target_job_id")
            await self._time_sync_ended()
            return self._success(self.manager.cancel(str(target_job_id)))

        site_id = self._site_id_from_wire(metadata, required=True)
        assert site_id is not None
        site_config = self.manager._site_configs.get(site_id)
        try:
            timeout_raw = metadata.get(
                "timeout_s", site_config.operation_timeout_s if site_config else 30.0
            )
            retries_raw = metadata.get(
                "max_retries", site_config.max_retries if site_config else 0
            )
            backoff_raw = metadata.get(
                "retry_backoff_s", site_config.retry_backoff_s if site_config else 0.05
            )
            if any(isinstance(value, bool) for value in (timeout_raw, retries_raw, backoff_raw)):
                raise ValueError("boolean is not a numeric retry setting")
            timeout_s = float(timeout_raw)
            max_retries = int(retries_raw)
            retry_backoff_s = float(backoff_raw)
            if float(max_retries) != float(retries_raw):
                raise ValueError("max_retries must be an integer")
        except (TypeError, ValueError, OverflowError) as exc:
            raise PlasmaError(
                ErrorCode.INVALID_ARGUMENT,
                "invalid timeout or retry settings",
                original_exception=exc,
            ) from exc
        if (
            not math.isfinite(timeout_s)
            or not math.isfinite(retry_backoff_s)
            or timeout_s <= 0
            or max_retries < 0
            or retry_backoff_s < 0
        ):
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "invalid timeout or retry settings")

        image_ref_raw = metadata.get("execution_image_ref")
        image_ref = ExecutionImageRef.from_dict(image_ref_raw) if image_ref_raw is not None else None
        if image_ref is not None:
            if operation not in {Operation.PROGRAM, Operation.VERIFY}:
                raise PlasmaError(
                    ErrorCode.INVALID_ARGUMENT,
                    "execution image reference is only valid for program or verify",
                )
            if frame.binary:
                raise PlasmaError(
                    ErrorCode.INVALID_ARGUMENT,
                    "execution image reference cannot be combined with inline binary",
                )
            if site_config is None or site_config.interface != "mock":
                raise PlasmaError(
                    ErrorCode.OPERATION_UNSUPPORTED,
                    "execution image references are only supported by the local Mock interface",
                )

        expected_size = metadata.get("image_size")
        if expected_size is not None:
            if isinstance(expected_size, bool):
                raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "image_size must be an integer")
            try:
                parsed_size = int(expected_size)
            except (TypeError, ValueError, OverflowError) as exc:
                raise PlasmaError(
                    ErrorCode.INVALID_ARGUMENT,
                    "image_size must be an integer",
                    original_exception=exc,
                ) from exc
            actual_size = image_ref.size_bytes if image_ref is not None else len(frame.binary)
            if parsed_size != actual_size:
                raise PlasmaError(
                    ErrorCode.PROTOCOL_INCOMPLETE,
                    "image_size does not match execution image payload",
                    context={"image_size": expected_size, "actual_size": actual_size},
                )

        expected_sha256 = metadata.get("image_sha256")
        if expected_sha256 is not None:
            if not isinstance(expected_sha256, str):
                raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "image_sha256 must be a string")
            actual_sha256 = (
                image_ref.sha256
                if image_ref is not None
                else hashlib.sha256(frame.binary).hexdigest()
            )
            if expected_sha256 != actual_sha256:
                raise PlasmaError(
                    ErrorCode.PROTOCOL_CHECKSUM_MISMATCH,
                    "image_sha256 does not match execution image payload",
                    context={"expected": expected_sha256, "actual": actual_sha256},
                )

        inline_image = frame.binary
        if (
            image_ref is None
            and frame.binary
            and operation in {Operation.PROGRAM, Operation.VERIFY}
            and site_config is not None
            and site_config.interface == "mock"
        ):
            shared = await asyncio.to_thread(default_mock_image_store().put, frame.binary)
            image_ref = ExecutionImageRef(
                scheme=LOCAL_MOCK_BLOB_SCHEME,
                sha256=shared.sha256,
                size_bytes=shared.size_bytes,
            )
            inline_image = b""

        known = {
            "protocol_version",
            "message_type",
            "job_id",
            "site_id",
            "operation",
            "timeout_s",
            "max_retries",
            "retry_backoff_s",
            "client_id",
            "target",
            "image_size",
            "image_sha256",
            "execution_image_ref",
            "wait_for_completion",
        }
        # Exact ICPN is selected per Job, never inherited from a physical Site.
        # Mock Jobs may omit it; real-hardware Jobs are admitted only with one.
        target = metadata.get("target")
        if target is not None and not isinstance(target, str):
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "target must be a string")
        job_id_raw = metadata.get("job_id")
        if job_id_raw is not None and not isinstance(job_id_raw, str):
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "job_id must be a string")
        wait_for_completion = metadata.get("wait_for_completion", True)
        if not isinstance(wait_for_completion, bool):
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "wait_for_completion must be boolean")
        request = JobRequest(
            site_id=site_id,
            operation=operation,
            image=inline_image,
            image_ref=image_ref,
            map_data=frame.map_data,
            job_id=job_id_raw or new_job_id(),
            timeout_s=timeout_s,
            max_retries=max_retries,
            retry_backoff_s=retry_backoff_s,
            client_id=str(metadata.get("client_id") or peer),
            target=target,
            metadata={key: value for key, value in metadata.items() if key not in known},
        )
        await self._time_sync_ended()
        try:
            future = self.manager.enqueue(request, scan=scan)
        except Exception as exc:
            try:
                if isinstance(exc, PlasmaError) and exc.code in (
                        ErrorCode.PPU_BUSY, ErrorCode.SITE_BUSY):
                    await self.manager.refused_by_receipts(request, scan)
            finally:  # damage found by this admission: saved before the refusal
                await asyncio.to_thread(self.manager.save_isolation)
            raise
        if not wait_for_completion:
            runtime = self.manager.registry.get(request.job_id)
            await asyncio.wait({runtime.admission})  # accepted means durable
            if future.done():
                future.result()  # raises the reason of a refused admission
            return self._success({"accepted": True, "job": runtime.snapshot(protocol_version)})
        result = await future
        return self._success({"result": result.to_dict(protocol_version)})

    @staticmethod
    def _success(payload: dict[str, Any]) -> Frame:
        return Frame(
            metadata={
                "protocol_version": PROTOCOL_VERSION,
                "message_type": "response",
                "ok": True,
                **payload,
            }
        )


async def _run_server(config_path: Path) -> None:
    server = PlasmaServer(load_config(config_path))
    await server.start()
    print(
        f"Plasma Server v{PROTOCOL_VERSION} listening on "
        f"{server.address[0]}:{server.address[1]}"
    )
    try:
        await server.serve_forever()
    finally:
        await server.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Plasma multi-site programming server")
    parser.add_argument("--config", type=Path, default=Path("config/plasma.yaml"))
    args = parser.parse_args()
    try:
        asyncio.run(_run_server(args.config))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
