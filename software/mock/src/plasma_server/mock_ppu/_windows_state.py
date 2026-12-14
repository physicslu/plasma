"""Native Windows state primitives for the explicitly opted-in Mock process.

No physical PPU permission is granted. Protected roots contain only the
supervisor token SID; reparse points and foreign ACLs fail closed.
"""
from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import re
import sys

if sys.platform != "win32":
    raise ImportError("Windows Mock state requires native Windows")

kernel = c.WinDLL("kernel32", use_last_error=True)
security = c.WinDLL("advapi32", use_last_error=True)
for library, name, args, result in (
    (kernel, "GetCurrentProcess", [], w.HANDLE),
    (kernel, "CloseHandle", [w.HANDLE], w.BOOL),
    (kernel, "LocalFree", [c.c_void_p], c.c_void_p),
    (security, "OpenProcessToken", [w.HANDLE, w.DWORD, c.POINTER(w.HANDLE)], w.BOOL),
    (security, "GetTokenInformation", [w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.POINTER(w.DWORD)], w.BOOL),
    (security, "ConvertSidToStringSidW", [c.c_void_p, c.POINTER(w.LPWSTR)], w.BOOL),
    (security, "ConvertStringSecurityDescriptorToSecurityDescriptorW", [w.LPCWSTR, w.DWORD, c.POINTER(c.c_void_p), c.POINTER(w.DWORD)], w.BOOL),
    (security, "GetSecurityDescriptorDacl", [c.c_void_p, c.POINTER(w.BOOL), c.POINTER(c.c_void_p), c.POINTER(w.BOOL)], w.BOOL),
    (security, "SetNamedSecurityInfoW", [w.LPWSTR, c.c_int, w.DWORD, c.c_void_p, c.c_void_p, c.c_void_p, c.c_void_p], w.DWORD),
    (security, "GetSecurityInfo", [w.HANDLE, c.c_int, w.DWORD, c.POINTER(c.c_void_p), c.c_void_p, c.POINTER(c.c_void_p), c.c_void_p, c.POINTER(c.c_void_p)], w.DWORD),
    (security, "ConvertSecurityDescriptorToStringSecurityDescriptorW", [c.c_void_p, w.DWORD, w.DWORD, c.POINTER(w.LPWSTR), c.POINTER(w.DWORD)], w.BOOL),
):
    fn = getattr(library, name)
    fn.argtypes, fn.restype = args, result


def _sid_string(sid: c.c_void_p) -> str:
    result = w.LPWSTR()
    if not security.ConvertSidToStringSidW(sid, c.byref(result)):
        raise c.WinError(c.get_last_error())
    try:
        return result.value
    finally:
        kernel.LocalFree(c.cast(result, c.c_void_p))


def current_sid() -> str:
    token = w.HANDLE()
    if not security.OpenProcessToken(kernel.GetCurrentProcess(), 8, c.byref(token)):
        raise c.WinError(c.get_last_error())
    try:
        size = w.DWORD()
        security.GetTokenInformation(token, 1, None, 0, c.byref(size))
        if c.get_last_error() != 122:
            raise c.WinError(c.get_last_error())
        info = c.create_string_buffer(size.value)
        if not security.GetTokenInformation(token, 1, info, size, c.byref(size)):
            raise c.WinError(c.get_last_error())
        return _sid_string(c.c_void_p.from_buffer(info))
    finally:
        kernel.CloseHandle(token)


def instance() -> str:
    value = os.environ.get("PLASMA_MOCK_WINDOWS_INSTANCE", "")
    if re.fullmatch(r"[0-9a-f]{32}", value) is None:
        raise OSError("native Windows state requires the dedicated Mock supervisor")
    return value


def protect_new_directory(path: Path) -> None:
    """Set a private inheritable DACL only on a newly created directory."""
    instance()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = c.c_void_p()
    sid = current_sid()
    if not security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            f"D:P(A;OICI;FA;;;{sid})", 1, c.byref(descriptor), None):
        raise c.WinError(c.get_last_error())
    try:
        present, defaulted, acl = w.BOOL(), w.BOOL(), c.c_void_p()
        if not security.GetSecurityDescriptorDacl(descriptor, c.byref(present), c.byref(acl), c.byref(defaulted)):
            raise c.WinError(c.get_last_error())
        class Attributes(c.Structure):
            _fields_ = [("nLength", w.DWORD), ("lpSecurityDescriptor", c.c_void_p), ("bInheritHandle", w.BOOL)]
        attributes = Attributes(c.sizeof(Attributes), descriptor, False)
        kernel.CreateDirectoryW.argtypes = [w.LPCWSTR, c.POINTER(Attributes)]
        kernel.CreateDirectoryW.restype = w.BOOL
        if not kernel.CreateDirectoryW(str(path), c.byref(attributes)):
            raise c.WinError(c.get_last_error())
    finally:
        kernel.LocalFree(descriptor)
    validate_path(path)


def validate_fd(fd: int) -> None:
    import msvcrt
    owner, acl, descriptor = c.c_void_p(), c.c_void_p(), c.c_void_p()
    error = security.GetSecurityInfo(msvcrt.get_osfhandle(fd), 1, 5, c.byref(owner), None,
                                     c.byref(acl), None, c.byref(descriptor))
    if error:
        raise c.WinError(error)
    output = w.LPWSTR()
    try:
        if not acl or not security.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                descriptor, 1, 4, c.byref(output), None):
            raise OSError("Windows Mock state has no restricted DACL")
        # Windows may render well-known SIDs using aliases. Normalize the
        # service SID via ConvertSidToStringSid; SYSTEM is the installed token.
        expected = {current_sid()}
        if "S-1-5-18" in expected:
            expected.add("SY")
        aces = re.findall(r"\(([^()]*)\)", output.value)
        if not aces or any(len(parts := ace.split(";")) != 6 or parts[0] != "A"
                           or parts[5] not in expected for ace in aces):
            raise OSError("Windows Mock state grants access outside its service identity")
        meta = os.fstat(fd)
        if getattr(meta, "st_file_attributes", 0) & 0x400:
            raise OSError("Windows Mock state reparse point denied")
    finally:
        if output:
            kernel.LocalFree(c.cast(output, c.c_void_p))
        kernel.LocalFree(descriptor)


def open_private(path: Path, flags: int, mode: int = 0o600) -> int:
    instance()
    import msvcrt
    create = kernel.CreateFileW
    create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
    create.restype = w.HANDLE
    access = 0x80000000 | (0x40000000 if flags & (os.O_WRONLY | os.O_RDWR) else 0)
    disposition = 2 if flags & os.O_TRUNC else 4 if flags & os.O_CREAT else 3
    handle = create(str(path), access, 7, None, disposition, 0x02200000, None)
    if handle == c.c_void_p(-1).value:
        raise c.WinError(c.get_last_error())
    fd = msvcrt.open_osfhandle(handle, flags & (os.O_RDONLY | os.O_WRONLY | os.O_RDWR) | os.O_BINARY)
    try:
        validate_fd(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def validate_path(path: Path) -> None:
    fd = open_private(path, os.O_RDONLY)
    os.close(fd)


def replace(source: Path, destination: Path) -> None:
    move = kernel.MoveFileExW
    move.argtypes, move.restype = [w.LPCWSTR, w.LPCWSTR, w.DWORD], w.BOOL
    if not move(str(source), str(destination), 1 | 8):
        raise c.WinError(c.get_last_error())


LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8


class _Overlapped(c.Structure):
    _fields_ = [("Internal", c.c_size_t), ("InternalHigh", c.c_size_t),
                ("Offset", w.DWORD), ("OffsetHigh", w.DWORD), ("hEvent", w.HANDLE)]


def flock(fd: int, operation: int) -> None:
    instance()
    import msvcrt
    handle = msvcrt.get_osfhandle(fd)
    overlap = _Overlapped()
    if operation == LOCK_UN:
        fn = kernel.UnlockFileEx
        fn.argtypes, fn.restype = [w.HANDLE, w.DWORD, w.DWORD, w.DWORD, c.POINTER(_Overlapped)], w.BOOL
        ok = fn(handle, 0, 1, 0, c.byref(overlap))
    else:
        fn = kernel.LockFileEx
        fn.argtypes, fn.restype = [w.HANDLE, w.DWORD, w.DWORD, w.DWORD, w.DWORD, c.POINTER(_Overlapped)], w.BOOL
        flags = (2 if operation & LOCK_EX else 0) | (1 if operation & LOCK_NB else 0)
        ok = fn(handle, flags, 0, 1, 0, c.byref(overlap))
    if not ok:
        error = c.get_last_error()
        if error == 33:
            raise BlockingIOError("Windows Mock state lock held")
        raise c.WinError(error)


def runtime_call(request: dict) -> dict:
    from ._windows_pipe import MockPipeConnection
    connection = MockPipeConnection(instance(), "runtime", timeout_s=5)
    try:
        return json.loads(connection.exchange(json.dumps(request).encode() + b"\n", 65536))
    finally:
        connection.close()


def process_start(pid: int) -> str | None:
    kernel.OpenProcess.argtypes, kernel.OpenProcess.restype = [w.DWORD, w.BOOL, w.DWORD], w.HANDLE
    kernel.GetProcessTimes.argtypes = [w.HANDLE, *([c.POINTER(w.FILETIME)] * 4)]
    kernel.GetProcessTimes.restype = w.BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        created, ended, kern, user = (w.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, c.byref(created), c.byref(ended), c.byref(kern), c.byref(user)):
            return None
        if ended.dwHighDateTime or ended.dwLowDateTime:
            return None
        return str((created.dwHighDateTime << 32) | created.dwLowDateTime)
    finally:
        kernel.CloseHandle(handle)
