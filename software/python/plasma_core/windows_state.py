"""Windows private-state primitives shared by Controller and PPU callers.

OS permission checks grant no PPU operation authority. Callers retain their
own admission, target and lifecycle guards; foreign ACLs fail closed.
"""
from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import re
import sys

if sys.platform != "win32":
    raise ImportError("Windows private state requires native Windows")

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
    (security, "GetSecurityInfo", [w.HANDLE, c.c_int, w.DWORD, c.POINTER(c.c_void_p), c.c_void_p, c.POINTER(c.c_void_p), c.c_void_p, c.POINTER(c.c_void_p)], w.DWORD),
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


def protect_new_directory(path: Path) -> None:
    """Set a private inheritable DACL only on a newly created directory."""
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


def validate_dacl(acl) -> None:
    """Compare actual ACE SIDs; SDDL aliases such as LA are host dependent."""
    class AclSize(c.Structure):
        _fields_ = [("AceCount", w.DWORD), ("AclBytesInUse", w.DWORD), ("AclBytesFree", w.DWORD)]
    security.GetAclInformation.argtypes = [c.c_void_p, c.c_void_p, w.DWORD, c.c_int]
    security.GetAclInformation.restype = w.BOOL
    security.GetAce.argtypes = [c.c_void_p, w.DWORD, c.POINTER(c.c_void_p)]
    security.GetAce.restype = w.BOOL
    info = AclSize()
    if not acl or not security.GetAclInformation(acl, c.byref(info), c.sizeof(info), 2) or not info.AceCount:
        raise OSError("Windows private state has no restricted DACL")
    expected = current_sid()
    for index in range(info.AceCount):
        ace = c.c_void_p()
        if not security.GetAce(acl, index, c.byref(ace)):
            raise c.WinError(c.get_last_error())
        # ACCESS_ALLOWED_ACE: BYTE type, BYTE flags, WORD size, DWORD mask, SID.
        if c.c_ubyte.from_address(ace.value).value != 0 or _sid_string(ace.value + 8) != expected:
            raise OSError("Windows private state grants access outside its service identity")


def validate_fd(fd: int) -> None:
    import msvcrt
    owner, acl, descriptor = c.c_void_p(), c.c_void_p(), c.c_void_p()
    error = security.GetSecurityInfo(msvcrt.get_osfhandle(fd), 1, 5, c.byref(owner), None,
                                     c.byref(acl), None, c.byref(descriptor))
    if error:
        raise c.WinError(error)
    try:
        # Local Administrators already have OS takeover authority. Reject
        # records owned by any other account even with a service-only DACL.
        if not owner or _sid_string(owner) not in {current_sid(), "S-1-5-32-544"}:
            raise OSError("Windows private state owner differs from its service identity")
        validate_dacl(acl)
        meta = os.fstat(fd)
        if getattr(meta, "st_file_attributes", 0) & 0x400:
            raise OSError("Windows private state reparse point denied")
    finally:
        kernel.LocalFree(descriptor)


def open_private(path: Path, flags: int, mode: int = 0o600) -> int:
    import msvcrt
    create = kernel.CreateFileW
    create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
    create.restype = w.HANDLE
    access = 0x80000000 | (0x40000000 if flags & (os.O_WRONLY | os.O_RDWR) else 0)
    disposition = 4 if flags & os.O_CREAT else 3
    if flags & os.O_EXCL:
        disposition = 1  # CREATE_NEW
    descriptor = c.c_void_p()
    class Attributes(c.Structure):
        _fields_ = [("nLength", w.DWORD), ("lpSecurityDescriptor", c.c_void_p), ("bInheritHandle", w.BOOL)]
    attributes = None
    if flags & os.O_CREAT:
        if not security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                f"D:P(A;;FA;;;{current_sid()})", 1, c.byref(descriptor), None):
            raise c.WinError(c.get_last_error())
        attributes = Attributes(c.sizeof(Attributes), descriptor, False)
    try:
        handle = create(str(path), access, 7, c.byref(attributes) if attributes else None,
                        disposition, 0x02200000, None)
    finally:
        if descriptor:
            kernel.LocalFree(descriptor)
    if handle == c.c_void_p(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, flags & (os.O_RDONLY | os.O_WRONLY | os.O_RDWR) | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    try:
        validate_fd(fd)
        # An untrusted existing file must be rejected before any truncation.
        if flags & os.O_TRUNC:
            os.ftruncate(fd, 0)
    except BaseException:
        os.close(fd)
        raise
    return fd


def validate_path(path: Path) -> None:
    fd = open_private(path, os.O_RDONLY)
    os.close(fd)


def replace(source: Path, destination: Path, *, replace_existing: bool = True) -> None:
    move = kernel.MoveFileExW
    move.argtypes, move.restype = [w.LPCWSTR, w.LPCWSTR, w.DWORD], w.BOOL
    flags = 8 | int(replace_existing)  # MOVEFILE_WRITE_THROUGH | optional REPLACE_EXISTING
    if not move(str(source), str(destination), flags):
        raise c.WinError(c.get_last_error())


LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8


class _Overlapped(c.Structure):
    _fields_ = [("Internal", c.c_size_t), ("InternalHigh", c.c_size_t),
                ("Offset", w.DWORD), ("OffsetHigh", w.DWORD), ("hEvent", w.HANDLE)]


def flock(fd: int, operation: int) -> None:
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
            raise BlockingIOError("Windows private state lock held")
        raise c.WinError(error)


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
