#!/usr/bin/env python3
"""Stage C-3 Hardware Adapter: Z2 ABI-v5 SWD via the existing PS-local OpenOCD.

Single hardware ownership is preserved: this adapter never maps MMIO, never
takes the ADR-0007 fence / Site lock and never drives SWD itself. Per
operation it composes ONLY existing, reviewed owners:

  root Site admission (plasma_swd_site_admission.py admit <site>; Root G5 live
  admission, record schema v4, ``voltage_source: NOT_MEASURED``)  ->  PS-local
  OpenOCD ``plasma_swd`` (its ps_owner takes the fence + Site lock, requires a
  loaded PL Image on this boot, uses the native word port and ARMv7 barriers;
  it reads no admission record and no electrical attestation)  ->  revoke.
  When the Root receipt reports this Site's Pin Router (Universal Image), the
  Root-policy ``swd_route`` is passed as ``plasma_swd route``; ``none`` (the
  fixed-pin SWD Image) passes nothing, and any other receipt is refused.

Operations (allowlist): ``probe`` = OpenOCD ``dap init`` + ``dpreg 0`` with a
fixed argv (no target, flash, erase, program or reset); ``programming`` runs
exactly the session's ordered list in ONE OpenOCD session, with the existing
preamble (``reset halt`` -> ``poll off`` -> ``flash probe 0``) and the Job's
Completion Policy before ``shutdown`` (Programming Profile v2): ``NO_RESET``
(default) adds nothing -- no ``reset run``, ``reset halt`` or ``resume``;
an explicit ``RESET_HALT`` / ``RESET_RUN`` adds ``reset halt`` / ``reset run``
after every listed step succeeded, gated by an OpenOCD-side ``verify_image``
of the expected bytes so a mismatch stops the command chain before it. In that
session: ``erase`` = erase the Image's erase window (erase-only: the bound
range + full blank readback); ``program`` = write the bound Image, never an
erase; ``verify`` = read back the Image range and compare, never a write.
``read`` = read back the bound range, always ``NO_RESET``. No receipt claims
the target state after the session: it is ``NOT_OBSERVED``. Sites: 1 and 2 only (the ABI-v5 two-Site
geometry with a real hardware baseline; deriving Sites from the loaded PL is a
separate Root/FPGA change).

Every result carries the safe release this adapter actually observed. One
place proves it -- ``_session``, which refuses to return unless the native
ps_owner reported ``SAFE_OFF_MODE_OFF_VERIFIED`` -- and that one observation
is what each receipt reports. No operation writes ``safe_off`` itself.

The OpenOCD install is the deployment-selected engine (see
``ppu_site_worker_service.load_engine``), never a versioned constant here.
"""
from __future__ import annotations

import base64
import calendar
import contextlib
import fcntl
import hashlib
import itertools
import json
import os
import re
import signal
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from ppu_site_engine import EngineSelection
from ppu_site_worker import (PROGRAMMING, FlashImage, FlashProfile, FlashRange,
                             SiteWorkerDenied, TransportDenied, TransportFailed,
                             TransportUnknown, parse_operations, require_image_unchanged)

DPIDR = re.compile(r"SWD DPIDR (0x[0-9a-fA-F]{8})")
# OpenOCD's own observation of the executed Flash range (command_print output).
ERASED = re.compile(r"erased address (0x[0-9a-fA-F]+) \(length (\d+)\)")
WROTE = re.compile(r"\bwrote (\d+) bytes\b")
VERIFIED = re.compile(r"\bverified (\d+) bytes\b")
_ERASE_CMD = re.compile(r"flash erase_address (0x[0-9a-f]{8}) (0x[0-9a-f]{8})\Z")
_WRITE_CMD = re.compile(r"flash write_image \{[^{}]+\} (0x[0-9a-f]{8}) bin\Z")
_VERIFY_CMD = re.compile(r"flash verify_image \{[^{}]+\} (0x[0-9a-f]{8}) bin\Z")
_DUMP_CMD = re.compile(r"dump_image \{[^{}]+\} (0x[0-9a-f]{8}) (0x[0-9a-f]{8})\Z")
DPREG0 = re.compile(r"PLASMA_DPREG0=(0x[0-9a-fA-F]+)")
NO_RESET = "NO_RESET"
#: Completion Policy -> the one OpenOCD command it adds (None: nothing).
FINALIZATION_COMMANDS = {NO_RESET: None, "RESET_HALT": "reset halt", "RESET_RUN": "reset run"}
_FINAL_MARK = re.compile(
    r"^(?:User : |Info : )?PLASMA_FINALIZATION_(STARTED|COMPLETED)\r?$", re.MULTILINE)
SAFE_OFF = "SAFE_OFF_MODE_OFF_VERIFIED"
ADMIT_TIMEOUT_S = 120
# PLASMA extensions carry the plasma_ prefix (never shadow an upstream file).
XL_TARGET_CONFIG = "target/plasma_stm32f103xl.cfg"
# Pre-#1584 name, still accepted from existing Bundles/Profiles and engines.
LEGACY_XL_TARGET_CONFIG = "target/stm32f103xl.cfg"
XL_TARGET_CONFIGS = frozenset({XL_TARGET_CONFIG, LEGACY_XL_TARGET_CONFIG})

#: A Root denial code: one upper-case token, optionally followed by up to six
#: ``:``-separated fields of letters, digits or ``_`` (e.g. the /proc census
#: ``PROC_SCAN_INCOMPLETE:<status>:<pid>:<phase>:<exception type>``).
_DENIAL_TOKEN = re.compile(r"[A-Z][A-Z0-9_]{0,95}")
_DENIAL_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,95}(?::[A-Za-z0-9_]{1,40}){0,6}")
_EXCEPTION_TYPE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


_HEX_RECORD = re.compile(rb":(?:[0-9A-Fa-f]{2}){5,260}")
_HEX_LENGTHS = {1: 0, 2: 2, 3: 4, 4: 2, 5: 4}  # record type -> its only data length
_PADDED = re.compile(r"\bPadding (?:image section \d+ at 0x[0-9a-f]+ with )?(\d+) bytes\b")
_HEX_SECTION = re.compile(r"address (0x[0-9a-f]{8}) length (0x[0-9a-f]{8})")


def hex_sections(payload: bytes) -> list[tuple[int, bytes]]:
    """Sorted, merged, disjoint (address, bytes) of one strict Intel HEX file.

    The guard in front of OpenOCD's own parser, which trusts the length field
    of a record, reads past the EOF record and accepts overlapping data. Any
    doubt refuses the whole file; OpenOCD must then agree (``_decode``).
    """
    def need(ok: bool, code: str) -> None:
        if not ok:
            raise TransportDenied("IMAGE_HEX_REFUSED:" + code)

    base, ended, records = 0, False, []
    for line in payload.replace(b"\r\n", b"\n").split(b"\n"):
        if not line:
            continue
        need(not ended, "DATA_AFTER_EOF")
        need(_HEX_RECORD.fullmatch(line) is not None, "MALFORMED_RECORD")
        record = bytes.fromhex(line[1:].decode("ascii"))
        size, offset, kind, data = record[0], int.from_bytes(record[1:3], "big"), record[3], record[4:-1]
        need(len(data) == size and kind <= 5 and _HEX_LENGTHS.get(kind, size) == size,
             "MALFORMED_RECORD")
        need(sum(record) & 0xFF == 0, "CHECKSUM")
        if kind == 0:
            need(size > 0 and offset + size <= 0x10000, "MALFORMED_RECORD")
            records.append((base + offset, data))
        elif kind == 1:
            ended = True
        elif kind in (2, 4):
            base = int.from_bytes(data, "big") << (4 if kind == 2 else 16)
    need(ended, "EOF_MISSING")
    need(bool(records), "EMPTY")
    merged: list[tuple[int, list[bytes]]] = []
    end = -1
    for address, data in sorted(records):
        need(address >= end, "OVERLAP")
        if address == end:
            merged[-1][1].append(data)
        else:
            merged.append((address, [data]))
        end = address + len(data)
    need(end <= 1 << 32, "MALFORMED_RECORD")
    return [(address, b"".join(parts)) for address, parts in merged]


def hex_file(sections: list[tuple[int, bytes]]) -> bytes:
    """Intel HEX text of exactly these sections (the approved retained bytes)."""
    def record(offset: int, kind: int, data: bytes) -> bytes:
        raw = bytes((len(data), *offset.to_bytes(2, "big"), kind)) + data
        return b":" + (raw + bytes((-sum(raw) & 0xFF,))).hex().upper().encode() + b"\n"

    lines, upper = [], None
    for start, data in sections:
        at = 0
        while at < len(data):
            address = start + at
            if address >> 16 != upper:
                upper = address >> 16
                lines.append(record(0, 4, upper.to_bytes(2, "big")))
            size = min(16, len(data) - at, 0x10000 - (address & 0xFFFF))
            lines.append(record(address & 0xFFFF, 0, data[at:at + size]))
            at += size
    return b"".join(lines) + record(0, 1, b"")


def admission_denial_detail(payload: Mapping[str, Any]) -> str:
    """The bounded, attributable suffix of a Root admission denial.

    Never free text: a structured code is kept whole; a code whose fields are
    not structured keeps only its leading token; with no usable code at all,
    only the exception TYPE name Root reported (never its message) is kept.
    Paths, command lines, values and stderr stay private.
    """
    code = payload.get("code")
    if type(code) is str and len(code) <= 240 and _DENIAL_CODE.fullmatch(code):
        return ":" + code
    if type(code) is str:
        head = code.split(":", 1)[0]
        if _DENIAL_TOKEN.fullmatch(head):
            return ":" + head + ":DETAIL_WITHHELD"
    error = payload.get("error")
    if type(error) is str and _EXCEPTION_TYPE.fullmatch(error):
        return ":UNSTRUCTURED:" + error
    return ""
OPENOCD_MAX_S = 45
#: One programming session of any Programmer. The longest Job Timeout
#: (plasma_opf/profile_v2.py) is the same, so the Job deadline always comes first.
PROGRAMMING_SESSION_MAX_S = 300
CLEANUP_PROBE_MAX_S = 5
_ROUTE_TEXT = re.compile(r"0x[0-9A-F]{12}")


def admitted_route(stdout: str, site: int) -> str | None:
    """The Root receipt's SWD route of ``site`` (None: fixed-pin SWD Image).

    The route and base come from the protected Root resource policy; the
    only accepted base is this Site's fixed Pin Router window, which is the
    window the native owner maps. Anything else is refused, never guessed."""
    receipts = [line.split("=", 1)[1] for line in stdout.splitlines()
                if line.startswith("PLASMA_SWD_SITE_ADMISSION=")]
    try:
        payload = json.loads(receipts[0]) if len(receipts) == 1 else None
    except (ValueError, TypeError):
        payload = None
    if not isinstance(payload, dict):
        raise TransportDenied("ADMISSION_RECEIPT_ROUTE_INVALID")
    base, route = payload.get("pin_router_base"), payload.get("swd_route")
    if base == "none" and route == "none":
        return None
    if (base != "0x%08X" % (0x43400000 + (site - 1) * 0x10000) or
            type(route) is not str or _ROUTE_TEXT.fullmatch(route) is None):
        raise TransportDenied("ADMISSION_RECEIPT_ROUTE_INVALID")
    return route


def with_route(argv: list[str], driver: str, site: int, route: str | None) -> list[str]:
    """``argv`` with ``<driver> route <route>`` right after its Site selection."""
    if route is None:
        return list(argv)
    marker = f"{driver} site {site}"
    if argv.count(marker) != 1 or argv[argv.index(marker) - 1] != "-c":
        raise TransportDenied("OPENOCD_SITE_SELECTION_INVALID")
    at = argv.index(marker) + 1
    return [*argv[:at], "-c", f"{driver} route {route}", *argv[at:]]


def _unix_ms() -> float:
    return round(time.time() * 1000.0, 1)


def _admission_root_timing(stdout: str) -> dict[str, float]:
    """Root admission's own phase timing (observation only, best effort)."""
    for line in stdout.splitlines():
        if not line.startswith("PLASMA_SWD_SITE_ADMISSION="):
            continue
        try:
            phases = json.loads(line.split("=", 1)[1]).get("timing_ms")
        except (ValueError, AttributeError):
            return {}
        if not isinstance(phases, dict):
            return {}
        return {"admission_root_" + str(key): float(value)
                for key, value in phases.items()
                if re.fullmatch(r"[a-z][a-z0-9_]{0,47}", str(key))
                and type(value) in (int, float)}
    return {}


@dataclass(frozen=True, slots=True)
class SafeOff:
    """What one OpenOCD session observed about leaving the Site safe.

    No operation writes ``safe_off`` as a literal. Every receipt reports this
    observation, so a session that stops proving a safe release stops claiming
    one: the claim and its evidence cannot drift apart.

    ``verified`` is the condition the root evidence record already kept
    privately -- the native ps_owner marker AND the root admission actually
    revoked AND no cancellation or timeout -- which is strictly stronger than
    the marker alone.
    """

    marker_present: bool
    admission_revoked: bool
    termination_reason: str | None

    @property
    def verified(self) -> bool:
        return (self.marker_present and self.admission_revoked
                and self.termination_reason is None)

    def receipt(self) -> dict[str, Any]:
        """The safe-release fields every Adapter result carries."""
        return {"safe_off": self.verified,
                "safe_off_evidence": {"marker_present": self.marker_present,
                                      "admission_revoked": self.admission_revoked,
                                      "termination_reason": self.termination_reason}}


#: Limits of acknowledged PASS evidence (#1870, Owner 2026-12-30, provisional):
#: 30 days of 8 Sites. The free space stays for Jobs, Receipts and updates.
EVIDENCE_DAYS = 30
EVIDENCE_MAX_BYTES = 12 * 1024 ** 3
EVIDENCE_FREE_BYTES = 5 * 1024 ** 3
#: Records closed, and files removed, in one pass. Its time has a limit too.
EVIDENCE_STEPS = 512
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_JOB_TIME = re.compile(r"job-(\d{8}-\d{6})-[0-9a-f]{8}")
_ACK_FILE = re.compile(_DAY.pattern + r"\.log")
_ACK_LINE = re.compile(rb"PASS ([1-9]\d{0,2}) ([A-Za-z0-9][A-Za-z0-9._-]{0,127}) [0-9a-f]{64} (\d{1,20})\n")
_CLOSED_FILE = re.compile(r"site\d+-.+-r\d+\.(json|stdout)")


def _job_time(job_id: str) -> int | None:
    """Seconds: when the Controller named this Job."""
    match = _JOB_TIME.fullmatch(job_id)
    with contextlib.suppress(ValueError, OverflowError):
        if match is not None:
            return max(0, calendar.timegm(time.strptime(match[1], "%Y%m%d-%H%M%S")))
    return None


def _disk_bytes(info: os.stat_result) -> int:
    return info.st_blocks * 512


class Abi5OpenocdAdapter:
    name = "z2-abi5-swd-openocd5088"
    #: The program of this adapter, in evidence and error names.
    tool = "openocd"
    supports_stage_events = True
    supported_sites = frozenset({1, 2})
    # ``programming`` runs any
    # legal ordered erase / program / verify list; ``read`` is independent.
    operations = frozenset({"probe", PROGRAMMING, "read"})
    # Completion Policies a programming Job may request (read: NO_RESET only).
    finalizations = tuple(FINALIZATION_COMMANDS)

    def __init__(self, *, openocd_root: Path, python: Path, adapter_khz: int,
                 adapter_driver: str = "plasma_swd",
                 verified_engine: EngineSelection | None = None,
                 journal: Path = Path("/var/lib/plasma-privileged/fpga-deployment-state.json"),
                 record_dir: Path = Path("/run/plasma-z2-swd05"),
                 run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                 popen: Callable[..., Any] = subprocess.Popen,
                 openocd_running: Callable[[], bool] | None = None,
                 poll_s: float = 0.05,
                 reload_fence: Path = Path("/run/lock/plasma-mmio.lock"),
                 evidence_dir: Path | None = None) -> None:
        self.openocd_root = Path(openocd_root)
        self.python = Path(python)
        if type(adapter_khz) is not int or not 0 < adapter_khz <= 100_000:
            raise ValueError("adapter_khz invalid")
        if re.fullmatch(r"[a-z][a-z0-9_]{0,31}", adapter_driver) is None:
            raise ValueError("adapter_driver invalid")
        self.adapter_khz = adapter_khz
        self.adapter_driver = adapter_driver
        # The root Worker service supplies this only after load_engine() has
        # verified the selection record and installed executable/admission SHA.
        # A directly constructed adapter has no trusted OPF Engine receipt.
        if verified_engine is not None and (
            self.openocd_root != verified_engine.openocd_root
            or adapter_khz != verified_engine.adapter_khz
            or adapter_driver != verified_engine.adapter_driver
        ):
            raise ValueError("verified engine does not match adapter")
        self.engine_selection_sha256 = (
            verified_engine.record_sha256 if verified_engine is not None else None
        )
        self.journal = Path(journal)
        self.record_dir = Path(record_dir)
        self._run = run
        self._popen = popen
        self._openocd_running = openocd_running or self._pgrep_openocd
        self.poll_s = poll_s
        self.reload_fence = Path(reload_fence)
        # systemd StateDirectory is root-owned and writable despite ProtectSystem=strict.
        state_root = Path(os.environ.get("STATE_DIRECTORY") or "/var/lib/plasma-site-worker")
        self.evidence_dir = Path(evidence_dir) if evidence_dir is not None else state_root / f"{self.tool}-evidence"
        # Site -> Job that runs there (set by the Worker), and its last record.
        self.evidence_job: dict[int, str] = {}
        self._evidence_last: dict[int, tuple[Path, dict[str, Any]]] = {}
        #: {"read": ACK file -> bytes used, "closed": UTC day -> bytes on disk,
        #: "clock": when the Controller named the last acknowledged Job}
        self._evidence_state: dict[str, dict[str, int]] | None = None
        # Observation only: the last admitted session's timing per Site.
        self._session_timing: dict[int, dict[str, Any]] = {}

    @property
    def openocd(self) -> Path:
        return self.openocd_root / "bin" / "openocd"

    @property
    def admission(self) -> Path:
        return self.openocd_root / "libexec" / "plasma_swd_site_admission.py"

    @property
    def scripts_root(self) -> Path:
        return self.openocd_root / "share" / "openocd" / "scripts"

    # --- identity (FPGA reload detection; change detection, not a version pin) ---
    # This installed adapter is the Z2 ABI5 reference implementation. Bundle
    # declarations cannot choose its physical platform; native admission checks
    # the live PL identity and ABI on every session.
    platform = {"platform": "linux-armv7", "board": "pynq-z2",
                "fpga_part": "xc7z020clg400-1"}

    def identity(self) -> Mapping[str, Any]:
        try:
            raw = self.journal.read_bytes()
            state = json.loads(raw)
        except (OSError, ValueError):
            return {"state": "UNREADABLE"}
        if not isinstance(state, dict):
            return {"state": "UNREADABLE"}
        return {"journal_sha256": hashlib.sha256(raw).hexdigest(),
                "status": state.get("status"), "image_id": state.get("image_id"),
                "session_id": state.get("session_id"), "boot_id": state.get("boot_id"),
                "firmware_sha256": state.get("firmware_sha256")}

    @staticmethod
    def _pgrep_openocd() -> bool:
        out = subprocess.run(["pgrep", "-x", "openocd|plasma-stm32f1"], capture_output=True, text=True,
                             env={"PATH": "/usr/bin:/bin"})
        return bool(out.stdout.split())

    def _record(self, site: int) -> Path:
        return self.record_dir / f"swd-site{site}-admission"

    def startup_sealed_sites(self) -> set[int]:
        """Current per-Site root admission records, checked afresh by Worker."""
        return {site for site in self.supported_sites if os.path.lexists(self._record(site))}

    # --- operations ---------------------------------------------------------------
    def _base_argv(self, site: int) -> list[str]:
        return [str(self.openocd), "-s", str(self.scripts_root), "-d2",
                "-c", f"adapter driver {self.adapter_driver}",
                "-c", f"{self.adapter_driver} site {site}",
                "-c", "transport select swd", "-c", "gdb port disabled",
                "-c", "tcl port disabled", "-c", "telnet port disabled"]

    def _argv(self, site: int) -> list[str]:
        return [*self._base_argv(site),
                "-c", "swd newdap bp cpu", "-c", "dap create bp.dap -chain-position bp.cpu",
                "-c", "init", "-c", "echo PLASMA_DPREG0=[bp.dap dpreg 0]", "-c", "shutdown"]

    def _routed(self, argv: list[str], site: int, route: str | None) -> list[str]:
        return with_route(argv, self.adapter_driver, site, route)

    def _target_config(self, bound: FlashImage | FlashRange) -> str:
        """The bound target config must be a regular file inside this engine's
        scripts root (no symlink escape); the name was shape-checked at bind."""
        root = self.scripts_root.resolve()
        requested = bound.profile.target_config
        # Either XL name resolves to whichever of the two this engine ships.
        candidates = ([XL_TARGET_CONFIG, LEGACY_XL_TARGET_CONFIG]
                      if requested in XL_TARGET_CONFIGS else [requested])
        for name in candidates:
            path = (root / name).resolve()
            if root in path.parents and path.is_file():
                return name
        raise TransportDenied("TARGET_CONFIG_NOT_FOUND")

    @staticmethod
    def _tcl_path(path: Path) -> str:
        raw = path.resolve().as_posix()
        if "{" in raw or "}" in raw or any(ord(ch) < 32 for ch in raw):
            raise TransportDenied("IMAGE_PATH_INVALID")
        return "{" + raw + "}"

    def _clock_khz(self, profile: FlashProfile) -> int:
        # An admitted Bundle Profile owns the Job speed; Engine selection is
        # the default for Profiles without transport_settings.
        return self.adapter_khz if profile.clock_hz is None else profile.clock_hz // 1000

    def _clock_evidence(self, profile: FlashProfile) -> dict[str, int]:
        khz = self._clock_khz(profile)
        evidence = {"adapter_khz": khz}
        # Preserve the exact legacy receipt when the selected Bundle Profile
        # has no transport_settings; only explicit Profile clocks add evidence.
        if profile.clock_hz is not None:
            # Match native plasma_swd_khz's ceil division and FPGA bounds.
            half_period = min(65535, max(4, (50000 + khz - 1) // khz))
            evidence.update(swclk_requested_hz=khz * 1000,
                            swclk_half_period=half_period,
                            swclk_nominal_hz=50_000_000 // half_period)
        return evidence

    def _operation_argv(self, site: int, bound: FlashImage | FlashRange,
                        actions: list[str], finalization: str = NO_RESET) -> list[str]:
        """The qualified programming preamble, exactly the given actions, the
        Completion Policy command (none for NO_RESET) and ``shutdown``; no
        caller-supplied Tcl. OpenOCD stops at the first failing ``-c``
        command, so the finalization runs only after every action succeeded."""
        command = FINALIZATION_COMMANDS[finalization]
        target_config = self._target_config(bound)
        xl_route = target_config in XL_TARGET_CONFIGS
        if xl_route and (bound.profile.flash_base != 0x08000000
                         or bound.profile.flash_size not in (768 * 1024, 1024 * 1024)
                         or bound.profile.erase_granularity != 2048):
            raise TransportDenied("FLASH_PROFILE_TARGET_MISMATCH")
        config = (["-f", "target/stm32f1x.cfg", "-f", target_config]
                  if xl_route else ["-f", target_config])
        guard = (["-c", f"plasma_flash_capacity_guard {bound.profile.flash_size // 1024}"]
                 if xl_route else [])
        return [
            *self._base_argv(site),
            *config,
            "-c", f"adapter speed {self._clock_khz(bound.profile)}",
            "-c", "init",
            "-c", "reset halt",
            "-c", "poll off",
            *guard,
            "-c", "flash probe 0",
            *(["-c", "flash probe 1"] if xl_route else []),
            *[part for action in actions for part in ("-c", action)],
            *([] if command is None else [
                "-c", "echo PLASMA_FINALIZATION_STARTED", "-c", command,
                "-c", "echo PLASMA_FINALIZATION_COMPLETED"]),
            "-c", "shutdown",
        ]

    @staticmethod
    def _commands(argv: list[str], pattern: re.Pattern[str]) -> list[tuple[str, ...]]:
        commands = [argv[i + 1] for i, part in enumerate(argv[:-1]) if part == "-c"]
        return [m.groups() for m in map(pattern.match, commands) if m]

    @staticmethod
    def _erase_segments(profile: FlashProfile, address: int, length: int) -> list[tuple[int, int]]:
        """Keep a two-bank XL erase page based, including whole-bank ranges."""
        if profile.target_config not in XL_TARGET_CONFIGS:
            return [(address, length)]
        if ((address - profile.flash_base) % profile.erase_granularity
                or length % profile.erase_granularity):
            raise TransportDenied("FLASH_RANGE_INVALID")
        start, end = address, address + length
        bank_2 = profile.flash_base + 512 * 1024
        points = [start] + ([bank_2] if start < bank_2 < end else []) + [end]
        result: list[tuple[int, int]] = []
        for first, last in zip(points, points[1:]):
            bank_start = profile.flash_base if first < bank_2 else bank_2
            bank_end = bank_2 if first < bank_2 else profile.flash_base + profile.flash_size
            if first == bank_start and last == bank_end:
                split = last - profile.erase_granularity
                result.extend(((first, split - first), (split, last - split)))
            else:
                result.append((first, last - first))
        return result

    def _decode(self, path: Path) -> list[tuple[int, bytes]]:
        """The sections of a staged HEX file on which the strict walk and this
        engine's OpenOCD agree. No adapter, Site or target is opened."""
        sections = hex_sections(path.read_bytes())
        try:
            done = self._run(
                [str(self.openocd), "-s", str(self.scripts_root), "-d1",
                 "-c", "gdb port disabled", "-c", "tcl port disabled",
                 "-c", "telnet port disabled", "-c", "adapter driver dummy",
                 "-c", "transport select jtag", "-c", "jtag newtap parse cpu -irlen 4",
                 "-c", "target create parse.cpu testee -chain-position parse.cpu",
                 "-c", "init", "-c", f"puts [test_image {self._tcl_path(path)} 0 ihex]",
                 "-c", "shutdown"],
                capture_output=True, text=True, timeout=60)
        except Exception as exc:
            raise TransportDenied("IMAGE_PARSER_FAILED:" + type(exc).__name__) from None
        seen: list[list[int]] = []
        for start, size in sorted((int(a, 16), int(n, 16))
                                  for a, n in _HEX_SECTION.findall(done.stdout + done.stderr)):
            if seen and seen[-1][0] + seen[-1][1] == start:
                seen[-1][1] += size
            else:
                seen.append([start, size])
        if done.returncode != 0 or seen != [[a, len(data)] for a, data in sections]:
            raise TransportDenied("IMAGE_HEX_REFUSED:OPENOCD_DISAGREES")
        return sections

    def _stage_hex(self, image: FlashImage, staged: Path) -> tuple[
            dict[str, Any], list[tuple[int, bytes]], list[tuple[int, int]]]:
        """(plan, retained sections, touched pages) of a HEX Image, and the one
        file OpenOCD may write in ``staged``; refused before any Site access."""
        try:
            from plasma_opf import bundle_v3
        except ImportError:
            raise TransportDenied("IMAGE_FORMAT_UNSUPPORTED") from None
        staged.write_bytes(image.payload)
        staged.chmod(0o600)
        profile, bound = image.profile, image.hex_image
        plan, kept = bundle_v3.image_plan(
            self._decode(staged), image_sha256=image.sha256, icpn=image.icpn,
            resource_set_sha256=bound["resource_set_sha256"],
            window=(image.load_address, bound["window"]), erase_unit=profile.erase_granularity)
        if not kept:
            raise TransportDenied("IMAGE_HEX_REFUSED:OUTSIDE_FLASH_WINDOW")
        if max(len(kept), len(plan["dropped"])) > bundle_v3.MAX_IMAGE_SECTIONS:
            raise TransportDenied("IMAGE_HEX_REFUSED:TOO_MANY_SECTIONS")
        pages = [tuple(item) for item in
                 bundle_v3.image_plan_steps(plan, ("erase",))["erase"]["erase_ranges"]]
        if sum(pages[-1]) > image.load_address + bound["window"]:
            raise TransportDenied("IMAGE_HEX_REFUSED:PAGE_OUTSIDE_FLASH_WINDOW")
        approved = bound["truncation_approval"]
        if plan["dropped"]:
            digest = hashlib.sha256(bundle_v3.canonical_json(plan)).hexdigest()
            if approved != digest:
                raise TransportDenied("TRUNCATION_REQUIRED", image_plan=plan)
            # OpenOCD never sees a dropped byte, so it can skip nothing.
            staged.write_bytes(hex_file(kept))
            if self._decode(staged) != kept:
                raise TransportDenied("IMAGE_HEX_REFUSED:RETAINED_FILE_DIFFERS")
        elif approved is not None:
            raise TransportDenied("TRUNCATION_APPROVAL_UNEXPECTED")
        return plan, kept, pages

    @staticmethod
    def _bound(operations: tuple[str, ...], image: FlashImage | None,
               flash_range: FlashRange | None,
               ) -> tuple[FlashImage | FlashRange, int, int, int, int]:
        """(bound, address, length, erase address, erase length) of one Job, re-proven."""
        if image is not None:
            if (flash_range is not None
                    or not (0 < image.span <= image.profile.flash_size)
                    or hashlib.sha256(image.payload).hexdigest() != image.sha256):
                raise TransportDenied("FLASH_IMAGE_NOT_BOUND")
            try:
                erase_address, erase_length = image.erase_range
            except SiteWorkerDenied:
                raise TransportDenied("FLASH_RANGE_INVALID") from None
            bound: FlashImage | FlashRange = image
            address, length = image.load_address, image.span
        else:
            if (flash_range is None or operations != (flash_range.operation,)
                    or not isinstance(flash_range.profile, FlashProfile)):
                raise TransportDenied("FLASH_RANGE_NOT_BOUND")
            try:
                FlashRange(flash_range.profile, flash_range.operation,
                           flash_range.address, flash_range.length)
            except SiteWorkerDenied:
                raise TransportDenied("FLASH_RANGE_INVALID") from None
            bound = flash_range
            address, length = flash_range.address, flash_range.length
            erase_address, erase_length = address, length
        return bound, address, length, erase_address, erase_length

    def _run_operations(self, site: int, operations: tuple[str, ...], *, deadline: float,
                        cancel: threading.Event, image: FlashImage | None,
                        flash_range: FlashRange | None,
                        stage_event: Callable[[str, str], None] | None = None,
                        finalization: str = NO_RESET,
                        expected_identity: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        """``programming`` (ordered erase / program / verify list) or ``read``.

        One admitted OpenOCD session runs exactly the listed steps in order;
        every step's evidence comes from what actually ran. With an Image the
        erase range is the Image's erase window; erase-only and read act on
        the bound range.
        """
        bound, address, length, erase_address, erase_length = self._bound(
            operations, image, flash_range)
        if bound.profile.programming_settings is not None:
            # The loader of OpenOCD keeps its own time; never ignore a setting.
            raise TransportDenied("PROGRAMMING_SETTINGS_UNSUPPORTED")
        base = {"icpn": bound.icpn, "target_config": bound.profile.target_config,
                **self._clock_evidence(bound.profile)}
        def emit(stage: str, event: str) -> None:
            if stage_event is not None:
                try:
                    stage_event(stage, event)
                except Exception:
                    pass  # Observation cannot alter a completed Flash operation.

        with tempfile.TemporaryDirectory(prefix="plasma-c3-op-") as directory:
            staged = Path(directory) / "normalized-image.bin"
            readback = Path(directory) / "readback.bin"
            plan, kept, pages = None, [], [(erase_address, erase_length)]
            dumps = [(readback, address, length)]
            if image is not None and image.hex_image is not None:
                staged = staged.with_suffix(".hex")
                plan, kept, pages = self._stage_hex(image, staged)
                base["image_plan"] = plan
                # Every touched page is read back, never the untouched rest.
                dumps = [(readback.with_name(f"readback-{index}.bin"), *page)
                         for index, page in enumerate(pages)]
            # A readback closes the list: Verify compares the Image range,
            # erase-only proves the range blank, Read returns it.
            reads_back = operations[-1] in ("verify", "erase", "read")
            actions: list[str] = []
            def action(stage: str, command: str, *, final: bool = False) -> None:
                actions.extend((f"echo PLASMA_STAGE_STARTED_{stage}", command))
                if not final:
                    actions.append(f"echo PLASMA_STAGE_COMPLETED_{stage}")
            if "erase" in operations:
                erase_segments = [part for page in pages
                                  for part in self._erase_segments(bound.profile, *page)]
                actions.append("echo PLASMA_STAGE_STARTED_erase")
                actions.extend(f"flash erase_address 0x{start:08x} 0x{size:08x}"
                               for start, size in erase_segments)
                if operations[-1] != "erase":
                    actions.append("echo PLASMA_STAGE_COMPLETED_erase")
            if "program" in operations:
                if plan is None:
                    staged.write_bytes(image.payload)
                    staged.chmod(0o600)
                # No ``erase`` keyword: Program never erases by itself.
                action("program", f"flash write_image {self._tcl_path(staged)} " + (
                       f"0x{address:08x} bin" if plan is None else "0 ihex"),
                       final=operations[-1] == "program")
            if reads_back:
                if "verify" in operations:
                    actions.append("echo PLASMA_STAGE_STARTED_verify")
                actions.extend(f"dump_image {self._tcl_path(path)} 0x{start:08x} 0x{size:08x}"
                               for path, start, size in dumps)
            if finalization != NO_RESET and reads_back and plan is not None:
                actions.append(f"verify_image {self._tcl_path(staged)} 0 ihex")
            elif finalization != NO_RESET and reads_back:
                # The Python readback check below runs after the session; an
                # explicit reset must not precede it, so OpenOCD itself
                # compares the expected bytes first and a mismatch stops the
                # chain before the finalization command.
                expected = Path(directory) / "expected.bin"
                expected.write_bytes(image.payload if "verify" in operations
                                     else b"\xff" * length)
                expected.chmod(0o600)
                actions.append(f"verify_image {self._tcl_path(expected)} 0x{address:08x} bin")
            argv = self._operation_argv(site, bound, actions, finalization)
            log, rc, safe_off = self._session(site, deadline=deadline, cancel=cancel,
                                              argv=argv,
                                              max_duration_s=PROGRAMMING_SESSION_MAX_S,
                                              stage_event=emit,
                                              expected_identity=expected_identity)
            timing = self._session_timing.pop(site, None)
            if timing is not None:
                base["timing_ms"] = timing
            marks = set(_FINAL_MARK.findall(log))
            # Requested vs executed; the end state after ``shutdown`` is never
            # observed by this adapter, whatever the command reported.
            final = {"requested": finalization, "observed_target_state": "NOT_OBSERVED",
                     "execution": ("NOT_REQUESTED" if finalization == NO_RESET
                                   else "SUCCEEDED" if marks == {"STARTED", "COMPLETED"}
                                   else "FAILED" if marks == {"STARTED"}
                                   else "NOT_EXECUTED")}
            # Every listed step ran before the failing finalization command:
            # keep their evidence, never report the Job as a PASS.
            finalization_failed = final["execution"] == "FAILED"

            def failed(code: str, rc: Any, **extra: Any) -> dict[str, Any]:
                if extra.get("failed_step") in operations:
                    emit(extra["failed_step"], "failed")
                return {"result": "FAIL", "code": code, "openocd_rc": rc,
                        **({"timing_ms": timing} if timing is not None else {}),
                        **({} if plan is None else {"image_plan": plan}),
                        "finalization": final, **safe_off.receipt(), **extra}

            erased, wrote = ERASED.findall(log), WROTE.findall(log)
            if rc != 0 and not finalization_failed:
                if bound.profile.target_config in XL_TARGET_CONFIGS and any(
                    marker in log for marker in (
                        "PLASMA_FLASH_CAPACITY_UNSUPPORTED",
                        "PLASMA_FLASH_DEVICE_ID_MISMATCH",
                        "PLASMA_FLASH_CAPACITY_MISMATCH",
                    )
                ):
                    return failed("FLASH_CAPACITY_ADMISSION_FAILED", rc)
                # OpenOCD stops at the first failing command.
                step = ("erase" if "erase" in operations and len(erased) < len(erase_segments)
                        else "program" if "program" in operations and not wrote
                        else operations[-1])
                return failed(f"OPENOCD_{step.upper()}_FAILED", rc, failed_step=step)
            steps: dict[str, dict[str, Any]] = {}
            if "erase" in operations:
                commanded = self._commands(argv, _ERASE_CMD)
                expected_segments = erase_segments
                if ([(int(a, 16), int(n, 16)) for a, n in commanded] != expected_segments
                        or [(int(a, 16), int(n)) for a, n in erased] != expected_segments):
                    return failed("ERASE_RANGE_NOT_OBSERVED", rc, failed_step="erase")
                steps["erase"] = {"erase_address": erase_address, "erase_length": erase_length}
            if plan is not None:
                error = self._hex_error(operations, log, kept, dumps,
                                        checked=finalization != NO_RESET and reads_back)
                if error is not None:
                    return failed(error[1], rc, failed_step=error[0])
                from plasma_opf import bundle_v3
                steps = bundle_v3.image_plan_steps(plan, operations)
            elif "program" in operations:
                written = self._commands(argv, _WRITE_CMD)
                if (len(written) != 1 or int(written[0][0], 16) != address
                        or not self._wrote_exactly(log, length)):
                    return failed("PROGRAM_RANGE_NOT_OBSERVED", rc, failed_step="program")
                steps["program"] = {"write_address": address, "bytes_written": length,
                                    "image_sha256": image.sha256}
            if reads_back and plan is None:
                dumped = self._commands(argv, _DUMP_CMD)
                if (not readback.is_file() or len(dumped) != 1
                        or (int(dumped[0][0], 16), int(dumped[0][1], 16)) != (address, length)):
                    return failed("READBACK_MISSING", rc, failed_step=operations[-1])
                observed = readback.read_bytes()
                observed_sha = hashlib.sha256(observed).hexdigest()
                if len(observed) != length:
                    return failed("READBACK_LENGTH_MISMATCH", rc, failed_step=operations[-1])
                if operations == ("read",):
                    return {"result": "PASS", **base, "read_address": address,
                            "read_length": length, "bytes_read": length, "sha256": observed_sha,
                            "data_base64": base64.b64encode(observed).decode("ascii"),
                            "openocd_rc": 0, "finalization": final, **safe_off.receipt()}
                if operations[-1] == "verify":
                    if observed != image.payload:
                        return failed("VERIFY_MISMATCH", rc, failed_step="verify",
                                      expected_sha256=image.sha256,
                                      readback_sha256=observed_sha)
                    steps["verify"] = {"verify_address": address, "bytes_verified": length,
                                       "readback_sha256": observed_sha}
                else:
                    if observed != b"\xff" * length:
                        return failed("ERASE_NOT_BLANK", rc, failed_step="erase",
                                      readback_sha256=observed_sha)
                    steps["erase"].update(blank_verified=True, bytes_verified=length,
                                          readback_sha256=observed_sha)
            if operations[-1] in ("erase", "program", "verify"):
                emit(operations[-1], "completed")
            if finalization_failed:
                # Flash evidence stays; the requested Completion Policy failed.
                return failed("FINALIZATION_FAILED", rc, operations=list(operations),
                              steps=steps, load_address=address, flash_steps_passed=True)
            return {"result": "PASS", **base, "operations": list(operations), "steps": steps,
                    "load_address": address, "openocd_rc": 0, "finalization": final,
                    **safe_off.receipt()}



    @staticmethod
    def _wrote_exactly(log: str, length: int) -> bool:
        """OpenOCD skips bytes the real IC has no Flash for and says so only at
        debug level: its count must be the Image plus the padding it reports."""
        return ([int(n) for n in WROTE.findall(log)]
                == [length + sum(map(int, _PADDED.findall(log)))])

    @staticmethod
    def _hex_error(operations: tuple[str, ...], log: str, kept: list[tuple[int, bytes]],
                   dumps: list[tuple[Path, int, int]], *, checked: bool) -> tuple[str, str] | None:
        """(step, code) of the first HEX step not proven by what OpenOCD did."""
        total = sum(len(data) for _, data in kept)
        if "program" in operations:
            if not Abi5OpenocdAdapter._wrote_exactly(log, total):
                return "program", "PROGRAM_RANGE_NOT_OBSERVED"
        if operations[-1] != "verify":
            return None
        if checked and VERIFIED.findall(log) != [str(total)]:
            return "verify", "VERIFY_RANGE_NOT_OBSERVED"
        for path, start, size in dumps:
            if not path.is_file() or path.stat().st_size != size:
                return "verify", "READBACK_MISSING"
            observed = path.read_bytes()
            expected = bytearray(b"\xff" * size if "erase" in operations else observed)
            for address, data in kept:
                if start <= address < start + size:
                    expected[address - start:address - start + len(data)] = data
            if observed != expected:
                return "verify", "VERIFY_MISMATCH"
        return None

    def _revoke(self, site: int) -> bool:
        try:
            r = self._run([str(self.python), "-I", "-B", str(self.admission), "revoke", str(site)],
                          capture_output=True, text=True, timeout=60)
        except Exception:
            return False
        return r.returncode == 0 and not os.path.lexists(self._record(site))

    def revoke_leftover(self, site: int) -> bool:
        """Drop the record of a session that a crash ended. Only this Site's own
        SWD record, and only while no OpenOCD runs and nobody holds the native
        Site lock (``fpga_image_guard.site_lock_path``)."""
        if self._openocd_running():
            return False
        try:
            fd = os.open(f"{self.reload_fence}.site-{site}", os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return self._revoke(site)  # never locked in this boot
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self._revoke(site)
        except BlockingIOError:
            return False
        finally:
            os.close(fd)

    def _save_openocd_evidence(self, site: int, raw: bytes, rc: int | None,
                               safe_off: SafeOff) -> None:
        """Persist raw child output before any unknown-outcome error is raised.

        Never return these root-private paths or raw text to the Runtime/API.
        An untrusted directory or failed write must not produce a Flash PASS.
        """
        directory = self.evidence_dir
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077):
            raise OSError("OPENOCD_EVIDENCE_DIR_UNTRUSTED")

        job_id = self.evidence_job.get(site)
        self._evidence_last.pop(site, None)
        if job_id is None:
            fd, filename = tempfile.mkstemp(prefix=f"site{site}-", suffix=".stdout", dir=directory)
        else:  # found again by its name: retention never lists this directory
            number = 1
            while any(os.path.lexists(self._record_path(site, job_id, number).with_suffix(suffix))
                      for suffix in (".json", ".stdout")):
                number += 1
            filename = str(self._record_path(site, job_id, number).with_suffix(".stdout"))
            fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
                         | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())

        record = {
            "schema": self._evidence_schema(),
            "site": site,
            "job_id": job_id,
            # Known only after the whole operation was judged: ``record_result``.
            "result": "UNKNOWN",
            "captured_unix_ns": time.time_ns(),
            "stdout_file": Path(filename).name,
            "stdout_bytes": len(raw),
            "stdout_sha256": hashlib.sha256(raw).hexdigest(),
            f"{self.tool}_rc": rc,
            "safe_off_marker_present": safe_off.marker_present,
            "safe_off_verified": safe_off.verified,
            "admission_revoked": safe_off.admission_revoked,
            "termination_reason": safe_off.termination_reason,
        }
        metadata = Path(filename).with_suffix(".json")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
        meta_fd = os.open(metadata, flags, 0o600)
        with os.fdopen(meta_fd, "w", encoding="utf-8") as output:
            json.dump(record, output, sort_keys=True, separators=(",", ":"))
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        self._evidence_last[site] = (metadata, record)

    def record_result(self, site: int, result: object) -> None:
        """The Worker's final PASS or FAIL of the operation that just ended.
        On any failure the record stays UNKNOWN, and is therefore never removed."""
        path, record = self._evidence_last.pop(site, (None, None))
        if path is None or result not in ("PASS", "FAIL"):
            return
        staged = path.with_suffix(".tmp")
        try:
            fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump({**record, "result": result}, output, sort_keys=True, separators=(",", ":"))
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(staged, path)
        except OSError:
            with contextlib.suppress(OSError):
                staged.unlink(missing_ok=True)

    # --- retention (#1870) -----------------------------------------------------------
    # A record moves to ``closed/<UTC day>`` only when it is a complete PASS and
    # the Runtime wrote a line for the verified ACK of exactly this Job. Only
    # files in ``closed`` are ever removed. FAIL, UNKNOWN, no ACK, damaged,
    # unknown and older records stay where they are. The Worker calls
    # ``maintain_evidence`` only while no Site can run (``SiteWorkerCore``).
    def _evidence_schema(self) -> str:
        return f"plasma.ppu.{self.tool}-evidence.v2"  # v1 named neither Job nor result

    def _record_path(self, site: int, job_id: str, number: int) -> Path:
        return self.evidence_dir / f"site{site}-{job_id}-r{number}.json"

    def _retention(self) -> dict[str, dict[str, int]]:
        if self._evidence_state is None:
            state: dict[str, dict[str, int]] = {"read": {}, "closed": {}, "clock": {}}
            try:
                raw = json.loads((self.evidence_dir / "retention.json").read_bytes())
                if set(raw) == set(state) and all(
                        type(raw[part]) is dict and all(type(n) is int and n >= 0
                                                        for n in raw[part].values())
                        for part in raw) and all(map(_DAY.fullmatch, raw["closed"])):
                    state = raw
                else:
                    raise ValueError
            except (OSError, ValueError, TypeError, AttributeError):
                # Sizes unknown: such days leave by age or for free space only.
                with contextlib.suppress(OSError):
                    state["closed"] = {name: 0 for name in os.listdir(self.evidence_dir / "closed")
                                       if _DAY.fullmatch(name)}
            self._evidence_state = state
        return self._evidence_state

    def _closed_folder(self, day: str) -> Path | None:
        """None: not a real folder of this store. Nothing goes in or out there."""
        folder = self.evidence_dir / "closed" / day
        with contextlib.suppress(OSError):
            if _DAY.fullmatch(day) and all(stat.S_ISDIR(path.lstat().st_mode)
                                           for path in (folder.parent, folder)):
                return folder
        return None

    def _save_retention(self) -> None:
        """A lost or old file only repeats work or misjudges a size."""
        staged = self.evidence_dir / "retention.tmp"
        with contextlib.suppress(OSError):
            staged.unlink(missing_ok=True)
            fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump(self._evidence_state, output, sort_keys=True)
            os.replace(staged, self.evidence_dir / "retention.json")

    def evidence_due(self, acks: Path) -> bool:
        """Is there anything to do? Looks only, so that no Job is refused for nothing."""
        if not self.evidence_dir.is_dir():
            return False
        read = self._retention()["read"]
        return (any(size > read.get(name, 0) for name, size in self._ack_files(acks).items())
                or next(self._days_to_remove(), None) is not None)

    def evidence_storage(self) -> tuple[int, int, int]:
        """Free bytes, and files and bytes that no limit may remove. Slow with
        many files: only for the report of a disk that runs low."""
        disk = os.statvfs(self.evidence_dir)
        with os.scandir(self.evidence_dir) as entries:
            sizes = [_disk_bytes(entry.stat(follow_symlinks=False))
                     for entry in entries if entry.name.startswith("site")]
        return disk.f_bavail * disk.f_frsize, len(sizes), sum(sizes)

    def evidence_low(self) -> bool:
        if not self.evidence_dir.is_dir():
            return False
        disk = os.statvfs(self.evidence_dir)
        return disk.f_bavail * disk.f_frsize < EVIDENCE_FREE_BYTES

    def maintain_evidence(self, acks: Path, may_go_on: Callable[[], bool]) -> dict[str, int]:
        """One bounded pass; all 0: it did not get on. ``may_go_on`` is asked
        before every single step."""
        def go_on(done: int) -> bool:
            return done < EVIDENCE_STEPS and may_go_on()
        before = dict(self._retention()["read"])
        try:
            return {"closed": self._close_evidence(acks, go_on),
                    "removed": self._remove_evidence(go_on),
                    "read": int(self._retention()["read"] != before)}
        finally:
            self._save_retention()

    @staticmethod
    def _ack_files(acks: Path) -> dict[str, int]:
        out: dict[str, int] = {}
        with contextlib.suppress(FileNotFoundError), os.scandir(acks) as entries:
            for entry in entries:
                if _ACK_FILE.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                    out[entry.name] = entry.stat(follow_symlinks=False).st_size
        return out

    def _close_evidence(self, acks: Path, go_on: Callable[[int], bool]) -> int:
        state, ends = self._retention(), self._ack_files(acks)
        state["read"] = {name: at for name, at in state["read"].items() if name in ends}
        closed = 0
        for name in sorted(ends):
            at = state["read"].get(name, 0)
            if at >= ends[name]:
                continue
            fd = os.open(acks / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            with os.fdopen(fd, "rb") as stream:
                stream.seek(at)
                while at < ends[name] and go_on(closed):
                    line = stream.readline(1024)
                    if not line.endswith(b"\n") and len(line) < 1024:
                        # Still being written, or torn by a power cut. Nothing
                        # is added to an older day: do not come back for it.
                        if name != max(ends):
                            state["read"][name] = ends[name]
                        break
                    ack = _ACK_LINE.fullmatch(line)
                    if ack is not None:
                        job_id = ack[2].decode("ascii")
                        closed += self._close_job(int(ack[1]), job_id, int(ack[3]))
                        named = _job_time(job_id)
                        if named is not None:
                            state["clock"]["job"] = named
                    at += len(line)
                    state["read"][name] = at
        return closed

    def _close_job(self, site: int, job_id: str, acked_unix_ns: int) -> int:
        """Every attempt of the Job on its own; the last one first, so that a
        crash leaves no gap in the numbers."""
        last = 0
        while os.path.lexists(self._record_path(site, job_id, last + 1)):
            last += 1
        return sum(self._close_record(self._record_path(site, job_id, number), site, job_id,
                                      acked_unix_ns) for number in range(last, 0, -1))

    def _close_record(self, path: Path, site: int, job_id: str, acked_unix_ns: int) -> int:
        raw_path = path.with_suffix(".stdout")
        try:
            if not (stat.S_ISREG(path.lstat().st_mode) and stat.S_ISREG(raw_path.lstat().st_mode)):
                return 0
            record = json.loads(path.read_bytes())
            raw = raw_path.read_bytes()
            captured = record["captured_unix_ns"]
            if not (record["schema"] == self._evidence_schema() and record["result"] == "PASS"
                    and record["site"] == site and record["job_id"] == job_id
                    and record[f"{self.tool}_rc"] == 0 and record["safe_off_verified"] is True
                    and record["termination_reason"] is None
                    and record["stdout_file"] == raw_path.name
                    and record["stdout_sha256"] == hashlib.sha256(raw).hexdigest()
                    and type(captured) is int and 0 < captured <= acked_unix_ns):
                return 0
            # The later of two clocks: a slow PPU clock makes nothing look old.
            day = time.strftime("%Y-%m-%d", time.gmtime(
                max(captured // 10**9, _job_time(job_id) or 0)))
            folder = self.evidence_dir / "closed" / day
            folder.parent.mkdir(mode=0o700, exist_ok=True)
            folder.mkdir(mode=0o700, exist_ok=True)
            if self._closed_folder(day) is None:
                return 0
            if any(os.path.lexists(folder / item.name) for item in (path, raw_path)):
                return 0
            size = _disk_bytes(path.lstat()) + _disk_bytes(raw_path.lstat())
            os.rename(path, folder / path.name)  # first: a crash here keeps the raw output
            os.rename(raw_path, folder / raw_path.name)
        except (OSError, ValueError, KeyError, TypeError):
            return 0
        sizes = self._retention()["closed"]
        sizes[day] = sizes.get(day, 0) + size
        return 1

    def _days_to_remove(self) -> Iterator[str]:
        """Oldest first: past its age, past the limit, or for the free space that
        the rest of the PPU needs. Looks again after every step. Age counts up to
        the last acknowledged Job of the Controller, so that a PPU clock that
        runs ahead removes nothing early; without one no age is judged."""
        sizes = self._retention()["closed"]
        named = self._retention()["clock"].get("job")
        oldest = "" if named is None else time.strftime(
            "%Y-%m-%d", time.gmtime(max(0, min(time.time(), named) - EVIDENCE_DAYS * 86400)))
        if not sizes:
            return
        disk = os.statvfs(self.evidence_dir)
        limit = min(EVIDENCE_MAX_BYTES,
                    sum(sizes.values()) + disk.f_bavail * disk.f_frsize - EVIDENCE_FREE_BYTES)
        while sizes and (min(sizes) < oldest or sum(sizes.values()) > limit):
            yield min(sizes)

    def _remove_evidence(self, go_on: Callable[[int], bool]) -> int:
        sizes = self._retention()["closed"]
        removed = 0
        files: list[tuple[str, int]] = []
        listed = ""
        for day in self._days_to_remove():
            if not go_on(removed):
                break
            folder = self._closed_folder(day)
            if folder is None:  # a link, a file or gone: leave it, and do not look again
                del sizes[day]
                continue
            if day != listed:
                files, listed = [], day
                with contextlib.suppress(FileNotFoundError), os.scandir(folder) as entries:
                    files = [(entry.path, _disk_bytes(entry.stat(follow_symlinks=False)))
                             for entry in itertools.islice(
                                 (item for item in entries if _CLOSED_FILE.fullmatch(item.name)
                                  and item.is_file(follow_symlinks=False)), EVIDENCE_STEPS + 1)]
            if files:
                path, size = files.pop()
                os.unlink(path)
                removed += 1
                sizes[day] = max(0, sizes[day] - size)
            else:  # a file of unknown origin keeps the folder, but is not looked for again
                del sizes[day]
                with contextlib.suppress(OSError):
                    folder.rmdir()
        return removed

    def run(self, site: int, operation: str, *, deadline: float,
            cancel: threading.Event, image: FlashImage | None = None,
            flash_range: FlashRange | None = None,
            operations: tuple[str, ...] | None = None,
            stage_event: Callable[[str, str], None] | None = None,
            finalization: str = NO_RESET,
            expected_identity: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        if site not in self.supported_sites or operation not in self.operations:
            raise TransportDenied("OPERATION_OR_SITE_NOT_SUPPORTED")
        if finalization not in FINALIZATION_COMMANDS or (
                operation != PROGRAMMING and finalization != NO_RESET):
            # Read and probe never reset or start the target.
            raise TransportDenied("FINALIZATION_UNSUPPORTED")
        if operation == PROGRAMMING:
            try:
                steps = parse_operations(operations)
            except SiteWorkerDenied:
                raise TransportDenied("OPERATIONS_INVALID") from None
            return self._run_operations(site, steps, deadline=deadline, cancel=cancel,
                                        image=image, flash_range=flash_range,
                                        stage_event=stage_event, finalization=finalization,
                                        expected_identity=expected_identity)
        if operation == "read":
            return self._run_operations(site, ("read",), deadline=deadline, cancel=cancel,
                                        image=None, flash_range=flash_range,
                                        expected_identity=expected_identity)
        log, rc, safe_off = self._session(site, deadline=deadline, cancel=cancel,
                                          expected_identity=expected_identity)
        connect, dpreg = DPIDR.findall(log), DPREG0.findall(log)
        values = {int(v, 16) for v in connect + dpreg}
        if rc == 0 and connect and dpreg and len(values) == 1:
            return {"result": "PASS", "dpidr": "0x%08x" % values.pop(),
                    **safe_off.receipt()}
        return {"result": "FAIL", "code": "DPIDR_NOT_READ", "openocd_rc": rc,
                **safe_off.receipt()}

    def verify_safe_off(self, site: int, *, deadline: float,
                        expected_identity: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        """Seal recovery evidence: one admitted OpenOCD session (read-only
        ``dap init``) that ends with the ps_owner SAFE_OFF verification.
        Raises TransportDenied / TransportUnknown exactly like ``run``."""
        if site not in self.supported_sites:
            raise TransportDenied("OPERATION_OR_SITE_NOT_SUPPORTED")
        log, rc, safe_off = self._session(site, deadline=deadline,
                                          cancel=threading.Event(), cleanup_probe=False,
                                          expected_identity=expected_identity)
        return {"result": "SAFE_OFF_VERIFIED", "openocd_rc": rc,
                "log_sha256": hashlib.sha256(log.encode()).hexdigest(),
                **safe_off.receipt()}

    def _session(self, site: int, *, deadline: float, cancel: threading.Event,
                 argv: list[str] | None = None,
                 max_duration_s: float = OPENOCD_MAX_S,
                 cleanup_probe: bool = True,
                 stage_event: Callable[[str, str], None] | None = None,
                 expected_identity: Mapping[str, Any] | None = None) -> tuple[str, Any, SafeOff]:
        """Run one admitted OpenOCD session and observe its safe release.

        Returns only on a session that proved SAFE_OFF; the returned
        observation is the single source every receipt reports."""

        # The admission record and native ps_owner lock protect this Site.
        # A different Site's OpenOCD process does not block this Site.
        if os.path.lexists(self._record(site)):
            raise TransportDenied("EXTERNAL_SITE_OWNER_PRESENT")
        timing: dict[str, Any] = {"admission_start_unix_ms": _unix_ms()}
        self._session_timing[site] = timing
        clock = time.monotonic()
        try:
            a = self._run([str(self.python), "-I", "-B", str(self.admission), "admit", str(site)],
                          capture_output=True, text=True, timeout=ADMIT_TIMEOUT_S)
        except Exception:
            # Admission writes only a root-private record; revoke and refuse.
            if not self._revoke(site):
                raise TransportUnknown("ADMISSION_OUTCOME_UNKNOWN")
            raise TransportDenied("ADMISSION_FAILED")
        if a.returncode != 0 or "SITE_ADMISSION_RECORD_ISSUED" not in a.stdout:
            if not self._revoke(site):
                raise TransportUnknown("ADMISSION_REVOKE_FAILED")
            # Expose only an explicitly structured, bounded Root denial code.
            # Arbitrary stderr, paths and exception strings stay private.
            denial = "ADMISSION_DENIED"
            receipts = [line.split("=", 1)[1] for line in a.stdout.splitlines()
                        if line.startswith("PLASMA_SWD_SITE_ADMISSION=")]
            if len(receipts) == 1 and len(receipts[0]) <= 4096:
                try:
                    payload = json.loads(receipts[0])
                except (ValueError, TypeError):
                    payload = None
                if isinstance(payload, dict) and payload.get("result") == "DENIED":
                    denial += admission_denial_detail(payload)
            raise TransportDenied(denial)
        try:
            tool_argv = self._routed(self._argv(site) if argv is None else argv, site,
                                     admitted_route(a.stdout, site))
            require_image_unchanged(self.identity, expected_identity)
        except TransportDenied:
            if not self._revoke(site):
                raise TransportUnknown("ADMISSION_REVOKE_FAILED")
            raise
        now = time.monotonic()
        timing["admission_ms"] = round((now - clock) * 1000.0, 1)
        timing.update(_admission_root_timing(a.stdout))
        timing[f"{self.tool}_start_unix_ms"] = _unix_ms()
        clock = now
        log, raw, reason, rc = "", b"", None, None
        child = None
        operation_error = None
        cleanup_error = False
        output: list[bytes] = []
        reader: threading.Thread | None = None
        def drain() -> None:
            if child is None or child.stdout is None:
                return
            for line in iter(child.stdout.readline, b""):
                raw_line = line if isinstance(line, bytes) else line.encode("utf-8", "replace")
                output.append(raw_line)
                if stage_event is not None:
                    marker = re.fullmatch(
                        rb"(?:User : |Info : )?PLASMA_STAGE_(STARTED|COMPLETED)_(erase|program|verify)\r?\n?",
                        raw_line)
                    if marker:
                        try:
                            stage_event(marker[2].decode(), marker[1].decode().lower())
                        except Exception:
                            pass  # Status delivery cannot interrupt the OpenOCD pipe.
        try:
            child = self._popen(tool_argv,
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                start_new_session=True, close_fds=True)
            reader = threading.Thread(target=drain, daemon=True)
            reader.start()
            limit = min(deadline, time.monotonic() + max_duration_s)
            while child.poll() is None:
                if cancel.is_set():
                    reason = "CANCELLED_DURING_OPERATION"
                elif time.monotonic() >= limit:
                    reason = "OPERATION_TIMEOUT"
                if reason:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.wait()
                    break
                time.sleep(self.poll_s)
            reader.join()
            raw = b"".join(output)
            log = raw.decode("utf-8", "replace")
            rc = child.returncode
        except Exception as exc:
            operation_error = type(exc).__name__
            try:
                if child is not None and child.poll() is None:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.wait()
                if child is not None:
                    rc = child.returncode
            except Exception:
                cleanup_error = True
        finally:
            now = time.monotonic()
            timing[f"{self.tool}_ms"] = round((now - clock) * 1000.0, 1)
            revoked = self._revoke(site)
            timing["revoke_ms"] = round((time.monotonic() - now) * 1000.0, 1)
        safe_off = SafeOff(marker_present=SAFE_OFF.encode("ascii") in raw,
                           admission_revoked=revoked, termination_reason=reason)
        try:
            self._save_openocd_evidence(site, raw, rc, safe_off)
        except Exception:
            raise TransportUnknown(self.tool.upper() + "_EVIDENCE_WRITE_FAILED") from None
        if not revoked:
            raise TransportUnknown("ADMISSION_REVOKE_FAILED")
        if cleanup_error:
            raise TransportUnknown(self.tool.upper() + "_CHILD_NOT_REAPED")
        if reason or operation_error:
            if not cleanup_probe:
                raise TransportUnknown(reason or self.tool.upper() + "_EXCEPTION:" + operation_error)
            # A killed or crashed child may have been in a SWD transaction.
            # A new bounded native-owner session must prove SAFE_OFF before
            # this failure may be offered to the Runtime for retry.
            if child is None:
                raise TransportDenied(self.tool.upper() + "_START_FAILED:" + operation_error)
            try:
                self.verify_safe_off(site, deadline=time.monotonic() + CLEANUP_PROBE_MAX_S,
                                     expected_identity=expected_identity)
            except Exception as exc:
                raise TransportUnknown((reason or operation_error) + ":CLEANUP_UNVERIFIED:" +
                                       getattr(exc, "code", type(exc).__name__)) from None
            raise TransportFailed(reason or self.tool.upper() + "_EXCEPTION:" + operation_error)
        if not safe_off.marker_present:
            # Native ps_owner reports these before any MMIO or SWD access.
            # Another process may legitimately hold the Site lock; that is
            # current ownership, not a permanent fault in this Job's Site.
            for denied in ("PS_OWNER_SITE_LOCK_UNAVAILABLE", "PS_OWNER_PL_IMAGE_NOT_LOADED"):
                if "plasma_swd: " + denied in log:
                    raise TransportDenied(denied)
            raise TransportUnknown("SAFE_OFF_NOT_VERIFIED")
        # Reached only with the marker observed, the admission revoked and no
        # termination reason, so ``safe_off.verified`` is an observation here,
        # never an assumption.
        return log, rc, safe_off
