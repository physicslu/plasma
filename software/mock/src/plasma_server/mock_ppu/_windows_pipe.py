"""Local Windows Mock IPC with an explicit service-token-only DACL.

This module allocates a native duplex pipe handle; it does not implement
enrollment or authorize any operation. The caller must run the existing Mock
protocol on it and retain the real Controller and Runtime admission gates.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
import contextlib
import ctypes as c
from ctypes import wintypes as w
import re
import sys
from weakref import WeakSet

from plasma_core import idle_loops


class SecurityAttributes(c.Structure):
    # One class per process: ctypes keeps every class given to POINTER() forever.
    _fields_ = [("nLength", w.DWORD), ("lpSecurityDescriptor", c.c_void_p),
                ("bInheritHandle", w.BOOL)]


def native_mock_host(host: str) -> bool:
    """Fixed local addresses; keep the first installed PPU's existing endpoint."""
    return host == "127.0.0.1" or host in {f"127.0.80.{i}" for i in range(1, 9)}


def pipe_address(instance: str, role: str) -> str:
    if (not isinstance(instance, str) or re.fullmatch(r"[0-9a-f]{32}", instance) is None
            or role not in {"runtime", "admission"}):
        raise ValueError("invalid Windows Mock pipe identity")
    return f"\\\\.\\pipe\\plasma-mock-{instance}-{role}"


def open_server_handle(instance: str, role: str, *, first: bool) -> int:
    """Create a non-inheritable, asynchronous, current-service-only endpoint.

    The supervisor supplies a fresh instance ID to the three children. Checking
    the first instance at creation makes a name conflict a startup failure,
    rather than silently attaching to an unrelated process's named pipe.
    """
    address = pipe_address(instance, role)
    if sys.platform != "win32":
        raise OSError("Windows Mock pipes require native Windows")

    class TokenUser(c.Structure):
        _fields_ = [("Sid", c.c_void_p), ("Attributes", w.DWORD)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    security = c.WinDLL("advapi32", use_last_error=True)

    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.CloseHandle.restype = w.BOOL
    kernel.LocalFree.argtypes = [c.c_void_p]
    kernel.LocalFree.restype = c.c_void_p
    security.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, c.POINTER(w.HANDLE)]
    security.OpenProcessToken.restype = w.BOOL
    security.GetTokenInformation.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.POINTER(w.DWORD)]
    security.GetTokenInformation.restype = w.BOOL
    security.ConvertSidToStringSidW.argtypes = [c.c_void_p, c.POINTER(w.LPWSTR)]
    security.ConvertSidToStringSidW.restype = w.BOOL
    security.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        w.LPCWSTR, w.DWORD, c.POINTER(c.c_void_p), c.POINTER(w.DWORD),
    ]
    security.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = w.BOOL
    kernel.CreateNamedPipeW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.DWORD, w.DWORD,
                                        w.DWORD, w.DWORD, c.POINTER(SecurityAttributes)]
    kernel.CreateNamedPipeW.restype = w.HANDLE

    token = w.HANDLE()
    if not security.OpenProcessToken(kernel.GetCurrentProcess(), 0x8, c.byref(token)):  # TOKEN_QUERY
        raise c.WinError(c.get_last_error())
    sid = w.LPWSTR()
    try:
        size = w.DWORD()
        if (security.GetTokenInformation(token, 1, None, 0, c.byref(size))
                or c.get_last_error() != 122 or size.value < c.sizeof(TokenUser)):
            raise OSError("cannot determine Windows Mock service-token SID size")
        info = c.create_string_buffer(size.value)
        if not security.GetTokenInformation(token, 1, info, size, c.byref(size)):
            raise c.WinError(c.get_last_error())
        if not security.ConvertSidToStringSidW(TokenUser.from_buffer(info).Sid, c.byref(sid)):
            raise c.WinError(c.get_last_error())
        service_sid = sid.value
    finally:
        if sid:
            kernel.LocalFree(c.cast(sid, c.c_void_p))
        kernel.CloseHandle(token)

    if not service_sid or re.fullmatch(r"S-[0-9]+(?:-[0-9]+)+", service_sid) is None:
        raise OSError("unrecognized Windows Mock service-token SID")
    descriptor = c.c_void_p()
    # SDDL revision 1. One allow ACE for the non-impersonated process token
    # owner; no default inherited Users/Network or broad Administrators ACE.
    sddl = f"D:P(A;;GA;;;{service_sid})"
    if not security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, c.byref(descriptor), None):
        raise c.WinError(c.get_last_error())
    try:
        attributes = SecurityAttributes(c.sizeof(SecurityAttributes), descriptor, False)
        open_mode = 0x3 | 0x40000000  # PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED
        if first:
            open_mode |= 0x00080000  # FILE_FLAG_FIRST_PIPE_INSTANCE
        pipe_mode = 0x8  # Byte stream, blocking; PIPE_REJECT_REMOTE_CLIENTS
        handle = kernel.CreateNamedPipeW(address, open_mode, pipe_mode, 255,
                                        65536, 65536, 0, c.byref(attributes))
        if handle == c.c_void_p(-1).value:
            raise c.WinError(c.get_last_error())
        return handle
    finally:
        kernel.LocalFree(descriptor)


class MockControlPipe:
    """Stream adapter for the existing line protocol on restricted Mock pipes."""

    def __init__(self, instance: str, role: str) -> None:
        self.address = pipe_address(instance, role)
        self.instance = instance
        self.role = role
        self._task: asyncio.Task[None] | None = None
        self._transports: WeakSet = WeakSet()

    async def start(self, handler: Callable[[asyncio.StreamReader, asyncio.StreamWriter],
                                             Awaitable[None]]) -> None:
        if sys.platform != "win32" or self._task is not None:
            raise OSError("Windows Mock control pipe requires one native Windows server")
        from asyncio.windows_events import ProactorEventLoop
        from asyncio.windows_utils import PipeHandle

        loop = asyncio.get_running_loop()
        if not isinstance(loop, ProactorEventLoop):
            raise OSError("Windows Mock control pipe requires the installed Proactor event loop")

        ready: asyncio.Future[None] = loop.create_future()

        async def accept() -> None:
            waiting = None
            try:
                waiting = PipeHandle(open_server_handle(self.instance, self.role, first=True))
                # The public start_serving_pipe allocates a default-ACL pipe.
                # Reuse its native IOCP accept/duplex transport on restricted
                # Win32 handles instead of creating any default-ACL instance.
                pending = loop._proactor.accept_pipe(waiting)
                ready.set_result(None)
                while True:
                    connected = await pending
                    try:
                        # Keep a listening instance before handing off the
                        # connected handle, so exclusive ownership is continuous.
                        waiting = PipeHandle(open_server_handle(self.instance, self.role, first=False))
                        pending = loop._proactor.accept_pipe(waiting)
                        reader = asyncio.StreamReader()
                        protocol = asyncio.StreamReaderProtocol(reader, handler)
                        transport = loop._make_duplex_pipe_transport(connected, protocol)
                        self._transports.add(transport)
                    except BaseException:
                        connected.close()
                        raise
            except BaseException as exc:
                if not ready.done():
                    ready.set_exception(exc)
                raise
            finally:
                if waiting is not None:
                    waiting.close()

        self._task = loop.create_task(accept(), name=f"Mock Windows {self.role} admission")
        try:
            await ready
        except BaseException:
            # If creation failed, collect the task exception and close the
            # listener here rather than leaving a partially active service.
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
            raise

    async def wait_terminated(self) -> None:
        if self._task is None:
            raise OSError("Windows Mock control pipe was not started")
        await asyncio.shield(self._task)

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                with contextlib.suppress(asyncio.CancelledError):
                    await self._task
            finally:
                self._task = None
                for transport in list(self._transports):
                    transport.abort()


class MockPipeConnection:
    """Blocking caller adapter for one owned request/lease connection."""

    def __init__(self, instance: str, role: str, *, timeout_s: float) -> None:
        self.address = pipe_address(instance, role)
        self.timeout_s = timeout_s
        if sys.platform != "win32":
            raise OSError("Windows Mock pipes require native Windows")
        # Owned by this connection alone until close(); see plasma_core.idle_loops.
        self._loop: asyncio.AbstractEventLoop | None = idle_loops.take()
        self._reusable = True
        try:
            self._reader, self._writer = self._run(self._open())
        except BaseException:
            self._release()
            raise

    def _run(self, coro):
        try:
            return self._loop.run_until_complete(coro)
        except BaseException:
            self._reusable = False  # the connection may still be active on this loop
            raise

    def _release(self) -> None:
        loop, self._loop = self._loop, None
        if loop is not None:
            idle_loops.give_back(loop, reusable=self._reusable)

    async def _open(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        from asyncio.windows_events import ProactorEventLoop

        loop = asyncio.get_running_loop()
        if not isinstance(loop, ProactorEventLoop):
            raise OSError("Windows Mock control pipe requires the installed Proactor event loop")
        reader = asyncio.StreamReader()
        protocol = asyncio.StreamReaderProtocol(reader)
        transport, _ = await asyncio.wait_for(
            loop.create_pipe_connection(lambda: protocol, self.address), self.timeout_s,
        )
        return reader, asyncio.StreamWriter(transport, protocol, reader, loop)

    def exchange(self, message: bytes, limit: int) -> bytes:
        if self._loop is None:
            raise OSError("Windows Mock pipe connection is closed")

        async def run() -> bytes:
            self._writer.write(message)
            await self._writer.drain()
            data = await self._reader.readline()
            if len(data) > limit or (data and not data.endswith(b"\n")):
                raise OSError("malformed Windows Mock pipe response")
            return data

        return self._run(asyncio.wait_for(run(), self.timeout_s))

    def close(self) -> None:
        async def close_writer() -> None:
            self._writer.close()
            try:
                await asyncio.wait_for(self._writer.wait_closed(), self.timeout_s)
            except OSError:  # includes TimeoutError: it may not be closed yet
                self._reusable = False

        if self._loop is None:
            return
        try:
            self._run(close_writer())
        finally:
            self._release()


def runtime_call(instance: str, request: dict) -> dict:
    connection = MockPipeConnection(instance, "runtime", timeout_s=5)
    try:
        return json.loads(connection.exchange(json.dumps(request).encode() + b"\n", 65536))
    finally:
        connection.close()
