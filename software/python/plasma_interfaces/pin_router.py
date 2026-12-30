"""ctypes binding of the native Site Pin Router core (software/native/pin_router).

The register algorithm lives only in C; this module injects word callbacks
(Cocotb AXI BFM or the Z2 LinuxMMIO backend) and maps result codes. It grants
no authority: callers bring their own Root admitted aperture and lease.
"""
from __future__ import annotations

import ctypes
import shutil
import subprocess
from ctypes import CFUNCTYPE, POINTER, Structure, byref, c_int, c_uint, c_uint8, c_uint32, c_uint64, c_void_p
from pathlib import Path
from typing import Callable, Optional

# Repository-relative C source; callers pass the resolved path explicitly.
SOURCE_RELATIVE = "software/native/pin_router/plasma_pin_router.c"

READ_CB = CFUNCTYPE(c_int, c_void_p, c_uint32, POINTER(c_uint32))
WRITE_CB = CFUNCTYPE(c_int, c_void_p, c_uint32, c_uint32)

RESULTS = {
    0: "OK", -1: "BAD_ARG", -2: "IO_UNCERTAIN", -3: "IDENTITY", -4: "ABI",
    -5: "CAPABILITY", -6: "NOT_ADMITTED", -7: "INVALID_SELECTOR",
    -8: "DUPLICATE_ENDPOINT", -9: "ENDPOINT_DISABLED", -10: "BUSY",
    -11: "REJECTED", -12: "TIMEOUT", -13: "LEASE_STATE", -14: "READBACK",
    -15: "SAFETY",
}
PADS = 12


class PinRouterError(RuntimeError):
    def __init__(self, op: str, rc: int):
        self.op, self.rc, self.code = op, rc, RESULTS.get(rc, f"RC_{rc}")
        super().__init__(f"{op}: {self.code}")


class _IO(Structure):
    _fields_ = [("context", c_void_p), ("read32", READ_CB), ("write32", WRITE_CB)]


class _Router(Structure):
    _fields_ = [("io", _IO), ("base", c_uint32), ("site_id", c_uint32),
                ("max_polls", c_uint32), ("version", c_uint32),
                ("capability", c_uint32), ("reads", c_uint32),
                ("writes", c_uint32), ("admitted", c_int), ("poisoned", c_int),
                ("seq", c_uint32), ("last_result", c_uint32), ("commit_status", c_uint32),
                ("staged", c_uint64)]


class Cleanup(Structure):
    _fields_ = [("writes", c_uint32), ("native_lock", c_uint32),
                ("gpio_dir", c_uint32), ("shadow", c_uint64),
                ("active", c_uint64), ("pad_oe", c_uint32), ("status", c_uint32)]

    def as_dict(self) -> dict:
        return {name: int(getattr(self, name)) for name, _ in self._fields_}


def build_library(output: Path, source: Path, compiler: Optional[str] = None) -> Path:
    """Compile the unmodified C core as a shared object (host or Z2 gcc)."""
    cc = compiler or shutil.which("cc") or shutil.which("gcc")
    if cc is None:
        raise RuntimeError("C compiler unavailable")
    output = Path(output)
    subprocess.run([cc, "-std=c11", "-Wall", "-Wextra", "-Werror", "-pedantic",
                    "-O1", "-fPIC", "-shared", str(source), "-o", str(output)],
                   check=True)
    return output


def validate_armv7_library(path: Path, kind: int = 3) -> None:
    """Static ARM EABI check (kind 3: shared object, 2: static program); loading/layout proof stays separate."""
    import struct

    with Path(path).open("rb") as stream:
        header = stream.read(52)
    if (len(header) != 52 or header[:7] != b"\x7fELF\x01\x01\x01"
            or struct.unpack_from("<HHI", header, 16) != (kind, 40, 1)):
        raise ValueError("PIN_ROUTER_ARM_ELF_INVALID")
    flags = struct.unpack_from("<I", header, 36)[0]
    # EABI v5, hard-float ABI (not soft-float).
    if flags & 0xFF000000 != 0x05000000 or flags & 0x600 != 0x400:
        raise ValueError("PIN_ROUTER_ARM_ABI_INVALID")


def load_library(path: Path) -> ctypes.CDLL:
    lib = ctypes.CDLL(str(path))
    lib.plasma_pin_router_layout.restype = c_uint
    lib.plasma_pin_router_layout.argtypes = [c_uint]
    actual = (lib.plasma_pin_router_layout(0), lib.plasma_pin_router_layout(1))
    expected = (ctypes.sizeof(_Router), ctypes.sizeof(Cleanup))
    if actual != expected:
        raise RuntimeError(f"pin router ctypes layout drift {actual} != {expected}")
    router_p = POINTER(_Router)
    signatures = {
        "plasma_pin_router_init": [router_p, POINTER(_IO), c_uint32, c_uint32, c_uint32],
        "plasma_pin_router_admit": [router_p],
        "plasma_pin_router_encode_route": [POINTER(c_uint8), c_uint32, POINTER(c_uint64)],
        "plasma_pin_router_validate_route": [c_uint64, c_uint32],
        "plasma_pin_router_read_status": [router_p, POINTER(c_uint32)],
        "plasma_pin_router_read_shadow": [router_p, POINTER(c_uint64)],
        "plasma_pin_router_read_active": [router_p, POINTER(c_uint64)],
        "plasma_pin_router_read_pad_oe": [router_p, POINTER(c_uint32)],
        "plasma_pin_router_read_native_lock": [router_p, POINTER(c_uint32)],
        "plasma_pin_router_gpio_read": [router_p, POINTER(c_uint32)],
        "plasma_pin_router_gpio_state": [router_p, POINTER(c_uint32), POINTER(c_uint32), POINTER(c_uint32)],
        "plasma_pin_router_stage_route": [router_p, c_uint64],
        "plasma_pin_router_commit": [router_p, POINTER(c_uint32)],
        "plasma_pin_router_gpio_configure": [router_p, c_uint32, c_uint32, c_uint32],
        "plasma_pin_router_lease_acquire": [router_p],
        "plasma_pin_router_lease_release": [router_p],
        "plasma_pin_router_safe_cleanup": [router_p, POINTER(Cleanup)],
    }
    for name, argtypes in signatures.items():
        fn = getattr(lib, name)
        fn.argtypes = argtypes
        fn.restype = c_int
    return lib


class PinRouter:
    """One Site Pin Router window driven through injected word callbacks.

    ``read32(address) -> int`` and ``write32(address, value)`` raise on a
    transport error (AXI SLVERR/DECERR, uncertain access); the C core then
    poisons itself. ABI 2.0 functional rejections arrive as AXI OKAY and are
    reported from the RESULT receipt (SAFETY / BUSY / LEASE_STATE).
    """

    def __init__(self, lib: ctypes.CDLL, read32: Callable[[int], int],
                 write32: Callable[[int, int], None], *, site_id: int,
                 base: int, max_polls: int = 64):
        self.lib = lib
        self._read32, self._write32 = read32, write32
        self.errors: list[BaseException] = []
        # Keep the CFUNCTYPE objects alive while C holds their pointers.
        self._rcb, self._wcb = READ_CB(self._c_read), WRITE_CB(self._c_write)
        self._io = _IO(None, self._rcb, self._wcb)
        self._r = _Router()
        self._call("init", lib.plasma_pin_router_init, byref(self._r), byref(self._io),
                   site_id, base, max_polls)

    def _c_read(self, _ctx, address, value_p):
        try:
            value_p[0] = int(self._read32(int(address))) & 0xFFFFFFFF
            return 0
        except BaseException as exc:  # ctypes must never swallow a failure
            self.errors.append(exc)
            return -1

    def _c_write(self, _ctx, address, value):
        try:
            self._write32(int(address), int(value))
            return 0
        except BaseException as exc:
            self.errors.append(exc)
            return -1

    def _call(self, op, fn, *args):
        rc = fn(*args)
        if rc != 0:
            raise PinRouterError(op, rc)

    @property
    def capability(self) -> int:
        return int(self._r.capability)

    @property
    def site_id(self) -> int:
        return int(self._r.site_id)

    @property
    def base(self) -> int:
        return int(self._r.base)

    @property
    def version(self) -> int:
        return int(self._r.version)

    @property
    def counters(self) -> dict:
        return {"reads": int(self._r.reads), "writes": int(self._r.writes),
                "poisoned": bool(self._r.poisoned)}

    @property
    def last_result(self) -> int:
        """RESULT receipt of this context's last write (ABI 2.0)."""
        return int(self._r.last_result)

    @property
    def commit_status(self) -> int:
        """STATUS observed at the last proven DONE commit (tag + SAFETY_GEN)."""
        return int(self._r.commit_status)

    def admit(self) -> None:
        self._call("admit", self.lib.plasma_pin_router_admit, byref(self._r))

    def encode_route(self, selectors) -> int:
        if len(selectors) != PADS:
            raise ValueError("12 selectors required")
        arr = (c_uint8 * PADS)(*selectors)
        out = c_uint64()
        self._call("encode_route", self.lib.plasma_pin_router_encode_route, arr,
                   self.capability, byref(out))
        return int(out.value)

    def _u32(self, op, fn):
        out = c_uint32()
        self._call(op, fn, byref(self._r), byref(out))
        return int(out.value)

    def _u64(self, op, fn):
        out = c_uint64()
        self._call(op, fn, byref(self._r), byref(out))
        return int(out.value)

    def status(self) -> int:
        return self._u32("read_status", self.lib.plasma_pin_router_read_status)

    def shadow(self) -> int:
        return self._u64("read_shadow", self.lib.plasma_pin_router_read_shadow)

    def active(self) -> int:
        return self._u64("read_active", self.lib.plasma_pin_router_read_active)

    def pad_oe(self) -> int:
        return self._u32("read_pad_oe", self.lib.plasma_pin_router_read_pad_oe)

    def native_lock(self) -> int:
        return self._u32("read_native_lock", self.lib.plasma_pin_router_read_native_lock)

    def gpio_in(self) -> int:
        return self._u32("gpio_read", self.lib.plasma_pin_router_gpio_read)

    def gpio_state(self) -> tuple[int, int, int]:
        d, o, od = c_uint32(), c_uint32(), c_uint32()
        self._call("gpio_state", self.lib.plasma_pin_router_gpio_state, byref(self._r),
                   byref(d), byref(o), byref(od))
        return int(d.value), int(o.value), int(od.value)

    def stage_route(self, packed: int) -> None:
        self._call("stage_route", self.lib.plasma_pin_router_stage_route, byref(self._r), packed)

    def commit(self) -> int:
        return self._u32("commit", self.lib.plasma_pin_router_commit)

    def gpio_configure(self, direction: int, out: int, od: int) -> None:
        self._call("gpio_configure", self.lib.plasma_pin_router_gpio_configure,
                   byref(self._r), direction, out, od)

    def lease_acquire(self) -> None:
        self._call("lease_acquire", self.lib.plasma_pin_router_lease_acquire, byref(self._r))

    def lease_release(self) -> None:
        self._call("lease_release", self.lib.plasma_pin_router_lease_release, byref(self._r))

    def safe_cleanup(self) -> dict:
        report = Cleanup()
        self._call("safe_cleanup", self.lib.plasma_pin_router_safe_cleanup,
                   byref(self._r), byref(report))
        return report.as_dict()
