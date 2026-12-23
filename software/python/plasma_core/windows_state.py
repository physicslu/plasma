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
import stat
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


def _allowed_aces(acl) -> list[tuple[str, int, int]]:
    """Return simple allow ACEs only; deny/unknown ACE types fail closed."""
    class AclSize(c.Structure):
        _fields_ = [("AceCount", w.DWORD), ("AclBytesInUse", w.DWORD), ("AclBytesFree", w.DWORD)]
    security.GetAclInformation.argtypes = [c.c_void_p, c.c_void_p, w.DWORD, c.c_int]
    security.GetAclInformation.restype = w.BOOL
    security.GetAce.argtypes = [c.c_void_p, w.DWORD, c.POINTER(c.c_void_p)]
    security.GetAce.restype = w.BOOL
    info = AclSize()
    if not acl or not security.GetAclInformation(acl, c.byref(info), c.sizeof(info), 2) or not info.AceCount:
        raise OSError("Windows private state has no restricted DACL")
    entries = []
    for index in range(info.AceCount):
        ace = c.c_void_p()
        if not security.GetAce(acl, index, c.byref(ace)):
            raise c.WinError(c.get_last_error())
        # ACCESS_ALLOWED_ACE: BYTE type, BYTE flags, WORD size, DWORD mask, SID.
        if c.c_ubyte.from_address(ace.value).value != 0:
            raise OSError("Windows private state contains an unsupported ACE")
        entries.append((_sid_string(ace.value + 8),
                        c.c_ubyte.from_address(ace.value + 1).value,
                        w.DWORD.from_address(ace.value + 4).value))
    return entries


def validate_dacl(acl) -> None:
    """Compare actual ACE SIDs; SDDL aliases such as LA are host dependent."""
    expected = current_sid()
    if any(sid != expected for sid, _, _ in _allowed_aces(acl)):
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


# File-object specific access rights from WinNT.h. Only normalize generic
# READ/EXECUTE. Preserve every other bit, including generic WRITE/ALL and
# unknown bits, so they cannot be silently discarded by normalization.
_FILE_GENERIC_READ = 0x120089
_FILE_GENERIC_EXECUTE = 0x1200A0
_FILE_READ_EXECUTE = _FILE_GENERIC_READ | _FILE_GENERIC_EXECUTE


def _file_read_execute_only(mask: int) -> bool:
    for generic, specific in ((0x80000000, _FILE_GENERIC_READ),
                              (0x20000000, _FILE_GENERIC_EXECUTE)):
        if mask & generic:
            mask = (mask & ~generic) | specific
    return not bool(mask & ~_FILE_READ_EXECUTE)


def restrict_inherited_credential_acl(path: Path) -> bool:
    """Tighten the known older installer ACL on one existing credential file.

    Invoked only at the installed service boundary, not as a fallback in
    generic private-state reads. Never change owner, content, or directory
    permissions. Foreign explicit grants, unknown owners, writable Users
    grants, hard links and reparse points are not eligible for repair.
    """
    import msvcrt

    path = path.absolute()
    if not os.path.lexists(path):
        return False
    # CPython can return a partial lstat result for a Windows ancestor.
    # Query the actual attributes, including for the volume root; never
    # interpret missing attributes as evidence that a path is safe.
    get_attributes = kernel.GetFileAttributesW
    get_attributes.argtypes, get_attributes.restype = [w.LPCWSTR], w.DWORD
    for parent in reversed(path.parents):
        attributes = get_attributes(str(parent))
        if attributes == 0xFFFFFFFF:  # INVALID_FILE_ATTRIBUTES
            raise c.WinError(c.get_last_error())
        if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError("credential ACL repair refuses a reparse ancestor")
    create = kernel.CreateFileW
    create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
    create.restype = w.HANDLE
    # GENERIC_READ | WRITE_DAC; no write-data, delete or replacement access.
    # Deny concurrent writes/replacement during this handle-bound operation.
    handle = create(str(path), 0x80040000, 1, None, 3, 0x02200000, None)
    if handle == c.c_void_p(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    owner, acl, descriptor = c.c_void_p(), c.c_void_p(), c.c_void_p()
    new_descriptor = c.c_void_p()
    try:
        metadata = os.fstat(fd)
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                or getattr(metadata, "st_file_attributes", 0) & 0x400):
            raise OSError("credential ACL repair requires a private regular non-linked file")
        error = security.GetSecurityInfo(handle, 1, 5, c.byref(owner), None,
                                         c.byref(acl), None, c.byref(descriptor))
        if error:
            raise c.WinError(error)
        sid = current_sid()
        if not owner or _sid_string(owner) not in {sid, "S-1-5-32-544"}:
            raise OSError("credential ACL repair refuses an untrusted owner")
        entries = _allowed_aces(acl)
        if all(ace_sid == sid for ace_sid, _, _ in entries):
            validate_fd(fd)
            return False
        if not any(ace_sid == sid for ace_sid, _, _ in entries):
            raise OSError("credential ACL repair requires an existing service grant")
        for ace_sid, flags, mask in entries:
            if ace_sid == sid:
                continue
            # Match only inherited Administrators and read/execute Users
            # grants from the prior ProgramData installation. No write-data,
            # WRITE_DAC, WRITE_OWNER or DELETE rights for ordinary Users.
            role = {"S-1-5-32-544": "administrators",
                    "S-1-5-32-545": "users"}.get(ace_sid, "foreign")
            if not flags & 0x10 or not (
                role == "administrators"
                or (role == "users" and _file_read_execute_only(mask))
            ):
                # No SID, credentials or path contents in the diagnostic.
                raise OSError("credential ACL repair refuses unexpected access grants "
                              f"(role={role}, flags=0x{flags:02x}, mask=0x{mask:08x})")
        if not security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                f"D:P(A;;FA;;;{sid})", 1, c.byref(new_descriptor), None):
            raise c.WinError(c.get_last_error())
        present, defaulted, new_acl = w.BOOL(), w.BOOL(), c.c_void_p()
        if not security.GetSecurityDescriptorDacl(
                new_descriptor, c.byref(present), c.byref(new_acl), c.byref(defaulted)):
            raise c.WinError(c.get_last_error())
        setter = security.SetSecurityInfo
        setter.argtypes = [w.HANDLE, c.c_int, w.DWORD, c.c_void_p,
                           c.c_void_p, c.c_void_p, c.c_void_p]
        setter.restype = w.DWORD
        # DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION.
        error = setter(handle, 1, 0x80000004, None, None, new_acl, None)
        if error:
            raise c.WinError(error)
        validate_fd(fd)
        return True
    finally:
        if new_descriptor:
            kernel.LocalFree(new_descriptor)
        if descriptor:
            kernel.LocalFree(descriptor)
        os.close(fd)


class _RenameInfo(c.Structure):  # FILE_RENAME_INFO; the name follows it
    _fields_ = [("Flags", w.DWORD), ("RootDirectory", w.HANDLE), ("FileNameLength", w.DWORD)]


def _replace_open_file(source: Path, destination: Path) -> None:
    """Rename over a file that share-delete readers (``open_private``) still hold.

    MoveFileExW refuses with ERROR_ACCESS_DENIED while ANY handle to the
    destination is open, whatever its sharing mode.
    """
    create = kernel.CreateFileW
    create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
    create.restype = w.HANDLE
    # DELETE | SYNCHRONIZE; WRITE_THROUGH | BACKUP_SEMANTICS (directories) | OPEN_REPARSE_POINT.
    handle = create(str(source), 0x00110000, 7, None, 3, 0x82200000, None)
    if handle == c.c_void_p(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        name = os.path.abspath(destination).encode("utf-16-le")
        offset = _RenameInfo.FileNameLength.offset + c.sizeof(w.DWORD)
        buffer = c.create_string_buffer(offset + len(name) + 2)
        # FILE_RENAME_FLAG_REPLACE_IF_EXISTS | FILE_RENAME_FLAG_POSIX_SEMANTICS
        header = _RenameInfo(3, None, len(name))
        c.memmove(buffer, c.byref(header), offset)
        c.memmove(c.addressof(buffer) + offset, name, len(name))
        rename = kernel.SetFileInformationByHandle
        rename.argtypes, rename.restype = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD], w.BOOL
        if not rename(handle, 22, buffer, len(buffer)):  # FileRenameInfoEx
            raise c.WinError(c.get_last_error())
    finally:
        kernel.CloseHandle(handle)


def replace(source: Path, destination: Path, *, replace_existing: bool = True) -> None:
    if replace_existing:
        try:
            return _replace_open_file(source, destination)
        except OSError as exc:
            # INVALID_FUNCTION, NOT_SUPPORTED, INVALID_PARAMETER: not an NTFS volume.
            if exc.winerror not in (1, 50, 87):
                raise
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
