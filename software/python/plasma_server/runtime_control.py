from __future__ import annotations

import asyncio
import json
import os
import socket
import struct
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from plasma_core.errors import ErrorCode, PlasmaError


DEFAULT_QUIESCE_TTL_S = 20
MIN_QUIESCE_TTL_S = 2
MAX_QUIESCE_TTL_S = 60
MAX_CONTROL_REQUEST_BYTES = 64 * 1024


class RuntimeControlError(RuntimeError):
    pass


class RuntimeQuiesceGate:
    """Server-authoritative gate used to make restart admission race-free.

    The gate is checked under the SiteManager execution lock. A bounded lease
    prevents a failed/crashed activation client from permanently blocking Jobs.
    """

    def __init__(self) -> None:
        self._token: str | None = None
        self._deadline_monotonic: float | None = None
        #: Set only while retention (#1870) holds the gate: asks it to stop.
        self.on_wait: Callable[[], None] | None = None

    def _expire_if_needed(self) -> None:
        if self._token is None or self._deadline_monotonic is None:
            return
        if time.monotonic() >= self._deadline_monotonic:
            self._token = None
            self._deadline_monotonic = None

    def active(self) -> bool:
        self._expire_if_needed()
        return self._token is not None

    def acquire(self, ttl_s: int) -> dict[str, Any]:
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, int):
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "quiesce ttl_s must be an integer")
        if ttl_s < MIN_QUIESCE_TTL_S or ttl_s > MAX_QUIESCE_TTL_S:
            raise PlasmaError(
                ErrorCode.INVALID_ARGUMENT,
                f"quiesce ttl_s must be {MIN_QUIESCE_TTL_S}..{MAX_QUIESCE_TTL_S}",
            )
        self._expire_if_needed()
        if self._token is not None:
            raise PlasmaError(
                ErrorCode.PPU_BUSY,
                "PPU runtime activation quiesce is already active",
                recoverable=True,
            )
        token = f"quiesce-{uuid.uuid4().hex}"
        self._token = token
        self._deadline_monotonic = time.monotonic() + ttl_s
        return {"token": token, "ttl_s": ttl_s}

    def acquire_held(self, on_wait: Callable[[], None] | None = None) -> dict[str, Any]:
        """Connection-lifetime exclusive lease: released only on socket EOF.

        Unlike a TTL lease, this cannot expire during a partially completed
        atomic Asset Set switch; a crashed caller closes its connection and
        the server releases the lease. This does not authorize FPGA loading.
        """
        self._expire_if_needed()
        if self._token is not None:
            raise PlasmaError(
                ErrorCode.PPU_BUSY,
                "PPU runtime already has an exclusive quiescence owner",
                recoverable=True,
            )
        self._token = f"asset-set-{uuid.uuid4().hex}"
        self._deadline_monotonic = None
        self.on_wait = on_wait
        return {"token": self._token, "lease_kind": "connection_held"}

    def release(self, token: str) -> None:
        self._expire_if_needed()
        if self._token is None:
            return
        if token != self._token:
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "quiesce token does not match active lease")
        self._token = None
        self._deadline_monotonic = None
        self.on_wait = None

    def snapshot(self) -> dict[str, Any]:
        self._expire_if_needed()
        remaining = None
        if self._deadline_monotonic is not None:
            remaining = max(0.0, self._deadline_monotonic - time.monotonic())
        return {
            # Retention gives way to whoever comes: for a reader the PPU is free.
            "active": self._token is not None and self.on_wait is None,
            "ttl_remaining_s": remaining,
        }


class PackageActionFailed(RuntimeError):
    pass


def _peer_uid(writer: asyncio.StreamWriter) -> int | None:
    sock = writer.get_extra_info("socket")
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    except (AttributeError, OSError):
        return None
    return struct.unpack("3i", raw)[1]


class RuntimeControlServer:
    """Local Runtime authority; Windows transport is available only to Mock."""

    def __init__(self, manager: Any, socket_path: Path | None, package_actions: Any | None = None,
                 *, mock_windows_instance: str | None = None) -> None:
        self.manager = manager
        # Optional Stage C PackageActionRuntime; None keeps the op disabled.
        self.package_actions = package_actions
        self.socket_path = socket_path.expanduser().resolve() if socket_path is not None else None
        self._server: asyncio.AbstractServer | None = None
        self._windows_pipe = None
        if mock_windows_instance is not None:
            if socket_path is not None or package_actions is not None:
                raise RuntimeControlError("Windows Mock control cannot expose Unix control or package actions")
            if not manager.config.sites or any(site.interface != "mock" for site in manager.config.sites):
                raise RuntimeControlError("Windows Mock control requires only Mock Sites")
            from .mock_ppu._windows_pipe import MockControlPipe
            self._windows_pipe = MockControlPipe(mock_windows_instance, "runtime")
        elif self.socket_path is None:
            raise RuntimeControlError("the Unix Runtime control endpoint needs a socket path")

    async def start(self) -> None:
        if self._windows_pipe is not None:
            await self._windows_pipe.start(self._handle)
            return
        assert self.socket_path is not None
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.socket_path.unlink()
        except FileNotFoundError:
            pass
        self._server = await asyncio.start_unix_server(self._handle, path=str(self.socket_path))
        os.chmod(self.socket_path, 0o600)

    async def close(self) -> None:
        if self._windows_pipe is not None:
            await self._windows_pipe.close()
            return
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        assert self.socket_path is not None
        try:
            self.socket_path.unlink()
        except FileNotFoundError:
            pass

    async def wait_transport_terminated(self) -> None:
        if self._windows_pipe is None:
            raise RuntimeControlError("Windows Mock control is not configured")
        await self._windows_pipe.wait_terminated()

    async def _package_action(self, request: dict, reader: asyncio.StreamReader,
                              writer: asyncio.StreamWriter) -> Any:
        """Stage C: run ONE Package Action for a local ROOT operator.

        Only a root peer (SO_PEERCRED uid 0; the root operator CLI that
        already verified the owner asset.execute authorization with the
        Bootstrap credential) may call this. The Runtime receives a one-time
        credential bound to this job, never the Bootstrap token. Closing the
        connection cancels the action.
        """
        if self.package_actions is None:
            raise RuntimeControlError("package actions are not enabled on this Runtime")
        if _peer_uid(writer) != 0:
            raise RuntimeControlError("package_action requires the local root operator")
        if set(request) != {"operation", "request", "authorization", "ephemeral_credential", "device_id"}:
            raise RuntimeControlError("package_action request fields are invalid")
        cancel = threading.Event()
        loop = asyncio.get_running_loop()
        if (isinstance(request["request"], dict)
                and "programming" in request["request"]):
            # Same root-only Package Action entry, but executed by a real
            # SiteManager Programming Job; no second engine or Root endpoint.
            work = asyncio.create_task(self.package_actions.run_programming_control(
                request["request"], request["authorization"],
                request["ephemeral_credential"], request["device_id"], cancel))
        else:
            work = loop.run_in_executor(None, self.package_actions.run_control,
                                        request["request"], request["authorization"],
                                        request["ephemeral_credential"], request["device_id"], cancel)
        eof = asyncio.ensure_future(reader.read(1))
        done, _ = await asyncio.wait({work, eof}, return_when=asyncio.FIRST_COMPLETED)
        if work not in done:
            cancel.set()          # operator disconnected: cancel, then report
        if not eof.done():
            eof.cancel()
        try:
            return await work
        except Exception as exc:  # deny / launch errors become a structured failure
            raise PackageActionFailed(str(exc)[:200] or type(exc).__name__) from None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        held_token: str | None = None
        try:
            try:
                raw = await reader.readline()
                if not raw or len(raw) > MAX_CONTROL_REQUEST_BYTES:
                    raise RuntimeControlError("runtime control request is empty or too large")
                request = json.loads(raw.decode("utf-8"))
                if not isinstance(request, dict):
                    raise RuntimeControlError("runtime control request must be a JSON object")
                operation = request.get("operation")
                if (operation in ("quiesce", "package_action")
                        or operation == "hold_asset_activation" and "purpose" not in request):
                    await asyncio.to_thread(self.manager.end_retention)
                if operation == "quiesce":
                    if set(request) != {"operation", "ttl_s"}:
                        raise RuntimeControlError("quiesce request fields are invalid")
                    result = self.manager.acquire_runtime_quiesce(request["ttl_s"])
                elif operation == "hold_asset_activation":
                    # This private Unix socket is owned by the Runtime and
                    # mode 0600. Never expose this operation over public HTTP.
                    if request == {"operation": operation, "purpose": "retention"}:
                        loop = asyncio.get_running_loop()
                        # One line asks the holder to stop; it then closes.
                        result = self.manager.hold_for_retention(
                            lambda: loop.call_soon_threadsafe(writer.write, b"\n"))
                    elif set(request) != {"operation"}:
                        raise RuntimeControlError("asset lease request fields are invalid")
                    else:
                        result = self.manager.acquire_asset_set_quiesce()
                    held_token = result["token"]
                elif operation == "status":
                    if set(request) != {"operation"}:
                        raise RuntimeControlError("status request fields are invalid")
                    # Bootstrap POST/admission observation uses the same
                    # authorities as Gateway status, not a second Runtime state.
                    # The Bootstrap owns the Operation State file: never read here.
                    snapshot = self.manager.admission_snapshot()
                    result = {**snapshot["runtime_activation"],
                              "execution": snapshot["execution"],
                              "resource_reservation": snapshot["resource_reservation"]}
                elif operation == "execution_lease":
                    # Read-only C-1 lease snapshot for the local Site Worker
                    # (Stage C-3) to confirm a Package Action Job holds it.
                    if set(request) != {"operation"}:
                        raise RuntimeControlError("execution_lease request fields are invalid")
                    result = self.manager.execution_lease_snapshot()
                elif operation == "recover_resource_reservation":
                    # Local, explicit recovery of a RECOVERY_REQUIRED Batch
                    # Resource Reservation. Never exposed over public HTTP.
                    if set(request) != {"operation", "recovery_id"}:
                        raise RuntimeControlError("recovery request fields are invalid")
                    result = await asyncio.to_thread(
                        self.manager.recover_resource_reservation, request["recovery_id"])
                elif operation == "package_action":
                    result = await self._package_action(request, reader, writer)
                elif operation == "release":
                    if set(request) != {"operation", "token"} or not isinstance(request.get("token"), str):
                        raise RuntimeControlError("release request fields are invalid")
                    self.manager.release_runtime_quiesce(request["token"])
                    result = self.manager.runtime_quiesce_snapshot()
                else:
                    raise RuntimeControlError("unsupported runtime control operation")
                payload = {"ok": True, "result": result}
            except (UnicodeDecodeError, json.JSONDecodeError, RuntimeControlError, PlasmaError,
                    PackageActionFailed) as exc:
                payload = {
                    "ok": False,
                    "error": {
                        "message": str(exc),
                        "code": exc.code.value if isinstance(exc, PlasmaError) else "runtime_control_error",
                    },
                }
            writer.write((json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8"))
            await writer.drain()
            if held_token is not None:
                # Hold the SiteManager admission gate until the client closes
                # or crashes. Neither a status snapshot nor a timeout is an
                # authority to release a still-running atomic switch.
                while await reader.read(4096):
                    pass
        finally:
            if held_token is not None:
                self.manager.release_runtime_quiesce(held_token)
            writer.close()
            await writer.wait_closed()
