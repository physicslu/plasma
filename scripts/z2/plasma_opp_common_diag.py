#!/usr/bin/env python3
"""Z2 OPP Common identity, SCRATCH and LT02 Data Buffer physical diagnostic.

Root-only, bounded and read-mostly. Runs ONLY when the protected Root holds a
same-boot IMAGE journal for the promoted Manifest, that Manifest declares the
Root-policy ``opp-common-v1`` (and, for data, ``lt02-diag-v1``) resources and
no Runtime Resource Reservation is ACTIVE. MMIO uses the existing LinuxMMIO
backend with the canonical PPU reload fence held LOCK_EX (a PPU-exclusive
lease: it fails if any Site worker holds its shared lease and blocks Root
reloads). Register access goes through the existing OPPCommonRegisters and
LT02 LoopTestDriver APIs; this file only adds admission and evidence.

Never loads FPGA, touches Site windows, Golden, OpenOCD or a DUT.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
# The installed Runtime release's reviewed plasma_interfaces package.
sys.path.insert(0, str(HERE.parents[2] / "software/python"))
import plasma_swd_site_admission as site_admission  # noqa: E402

COMMON_IMAGE_ID = 0x7a322d7377642d6f70702d76352d3031  # verify_hwh.IMAGE_ID
SCRATCH = 0x40
LT02_CASES = (1, 4, 5, 1023, 1024, 1025, 2048, 2049, 4097, 8193)


class DiagnosticDenied(RuntimeError):
    pass


def need(ok: bool, code: str) -> None:
    if not ok:
        raise DiagnosticDenied(code)


class RecordingPort:
    """Pass-through word port that records every access for evidence."""

    def __init__(self, mmio, log: list) -> None:
        self._mmio, self.log = mmio, log

    def read32(self, address: int) -> int:
        value = self._mmio.read32(address)
        self.log.append(["R", f"0x{address:08X}", f"0x{value:08X}"])
        return value

    def write32(self, address: int, value: int) -> None:
        self._mmio.write32(address, value)
        self.log.append(["W", f"0x{address:08X}", f"0x{value:08X}"])

    def write_barrier(self) -> None:
        # Python mmap has no DSB; a read of the same AXI-Lite slave cannot
        # complete before the earlier write to it (single in-order slave).
        self.read32(self._barrier)

    def bind_barrier(self, address: int) -> "RecordingPort":
        self._barrier = address
        return self


def payload(length: int, case: int) -> bytes:
    patterns = (b"\x00", b"\xff", b"\xaa", b"\x55")
    if case < len(patterns):
        return patterns[case] * length
    return bytes((i * 131 + case * 7 + (i >> 8)) & 0xFF for i in range(length))


def admit(*, protected_root: Path):
    """Facts from the protected Root only; returns (release, state, resources)."""
    need(os.geteuid() == 0, "ROOT_REQUIRED")
    code_sha = site_admission.verify_protected_tree(protected_root)
    sys.path.insert(0, str(protected_root))
    from pl.hil import fpga_image_guard as guard  # noqa: E402
    from pl.hil import fpga_image_root as root  # noqa: E402
    need(Path(root.__file__).resolve() == protected_root / "pl/hil/fpga_image_root.py",
         "ROOT_MODULE_NOT_PROTECTED")
    root.trusted_local()
    release = root.read_image_manifest()
    resources = guard.devmem_resources(release)
    need("opp-common-v1" in resources, "IMAGE_HAS_NO_OPP_COMMON_RESOURCE")
    state = root.read_state(release)
    boot = (guard.PROC / "sys/kernel/random/boot_id").read_text().strip()
    need(state is not None and state["status"] == "IMAGE" and
         state["image"] == release.firmware_name and
         state["manifest_sha256"] == root.manifest_sha256() and
         state["firmware_sha256"] == release.firmware_sha256 and
         state["boot_id"] == boot, "ROOT_JOURNAL_NOT_HELD_IMAGE")
    root.refuse_while_runtime_reserved()
    return release, state, resources, code_sha


def run(*, build_sha: str, data: bool, protected_root: Path) -> dict:
    from plasma_interfaces.linux_mmio import LinuxMMIO, MMIOAperture
    from plasma_interfaces.mmio_loop_test import LoopTestDriver, loopback_aperture
    from plasma_interfaces.opp_common_registers import (
        OPPCommonRegisters, READ_OFFSETS, WRITE_OFFSETS)
    release, state, resources, code_sha = admit(protected_root=protected_root)
    common = resources["opp-common-v1"][2]
    apertures = [MMIOAperture(common, READ_OFFSETS, WRITE_OFFSETS)]
    if data:
        need("lt02-diag-v1" in resources, "IMAGE_HAS_NO_LT02_RESOURCE")
        lt02 = resources["lt02-diag-v1"][2]
        apertures.append(loopback_aperture(lt02))
    report = {"schema": "plasma.opp-common.physical-diagnostic.v1",
              "image_id": release.image_id, "firmware_sha256": release.firmware_sha256,
              "root_session_id": state["session_id"], "boot_id": state["boot_id"],
              "privileged_code_manifest_sha256": code_sha,
              "lease": "LinuxMMIO /run/lock/plasma-mmio.lock LOCK_EX",
              "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    # LinuxMMIO default (no site_owner) = PPU-exclusive LOCK_EX, non-blocking.
    with LinuxMMIO(tuple(apertures)) as mmio:
        log: list = []
        port = RecordingPort(mmio, log).bind_barrier(common)
        regs = OPPCommonRegisters(port, base=common)
        info = regs.get_fpga_info()
        report["common"] = {
            "base": f"0x{common:08X}",
            "image_id": f"0x{info.image_id:032x}", "build_id": f"0x{info.build_id:032x}",
            "capabilities": info.capabilities, "site_present": info.site_present,
            "site_ready": info.site_ready, "ppu_status": info.ppu_status,
            "hw_revision": info.hw_revision,
            "checks": {
                "image_id": info.image_id == COMMON_IMAGE_ID,
                "build_id": f"{info.build_id:032x}" == build_sha[:32],
                "site_present": info.site_present == 3,
                "site_ready": info.site_ready == 0}}
        log.clear()
        error = None
        try:
            regs.register_self_test()
        except Exception as exc:  # recorded, never retried
            error = f"{type(exc).__name__}:{exc}"
        scratch = f"0x{common + SCRATCH:08X}"
        report["scratch"] = {"address": scratch, "error": error,
                             "accesses": [e for e in log if e[1] == scratch]}
        if data:
            driver = LoopTestDriver(RecordingPort(mmio, []), base=lt02)
            cases = []
            for index, length in enumerate(LT02_CASES):
                sent = payload(length, index)
                result = driver.echo(sent)  # raises on first mismatch; no retry
                cases.append({
                    "length": length, "pattern": index,
                    "match": result.payload == sent, "chunks": result.chunks,
                    "word_writes": result.data_word_writes,
                    "word_reads": result.data_word_reads,
                    "tx_crc32": result.tx_crc32, "rx_crc32": result.rx_crc32,
                    "elapsed_ns": result.elapsed_ns})
            report["lt02"] = {"base": f"0x{lt02:08X}", "cases": cases}
    report["finished_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    report["result"] = "PASS" if (
        all(report["common"]["checks"].values()) and error is None and
        (not data or all(c["match"] and c["tx_crc32"] == c["rx_crc32"]
                         for c in report["lt02"]["cases"]))) else "FAIL"
    return report


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--build-sha", required=True)
    parser.add_argument("--data-loopback", action="store_true")
    parser.add_argument("--protected-root", type=Path,
                        default=site_admission.PROTECTED_ROOT)
    args = parser.parse_args(argv)
    try:
        need(len(args.build_sha) == 40 and
             all(c in "0123456789abcdef" for c in args.build_sha), "BUILD_SHA_INVALID")
        report = run(build_sha=args.build_sha, data=args.data_loopback,
                     protected_root=args.protected_root)
    except Exception as exc:
        print(json.dumps({"result": "DENIED_OR_ERROR",
                          "error": f"{type(exc).__name__}:{exc}"}))
        return 2
    print(json.dumps(report, indent=1))
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
