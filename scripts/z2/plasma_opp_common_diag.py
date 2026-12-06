#!/usr/bin/env python3
"""Z2 OPP Common identity, SCRATCH and LT02 Data Buffer physical diagnostic.

For a Universal multi-protocol Image (Root-declared ``pin-router-site*``
resources) it also reads every declared Site window: SWD-v5 identity/idle
status, native UART/SPI/IIC side-effect-free registers plus their scratch
registers, the INTC enables, and the Pin Router through the production C core
(identity, ACTIVE/PAD_OE/NATIVE_LOCK, SHADOW write/readback/restore only).
Per-window LinuxMMIO write allowlists contain only scratch/SHADOW offsets, so
COMMIT, GPIO, NATIVE_LOCK and transfer registers are unreachable here.

Root-only, bounded and read-mostly. Runs ONLY when the protected Root holds a
same-boot IMAGE journal for the promoted Manifest, that Manifest declares the
Root-policy ``opp-common-v1`` (and, for data, ``lt02-diag-v1``) resources and
no Runtime Resource Reservation is ACTIVE. MMIO uses the existing LinuxMMIO
backend with the canonical PPU reload fence held LOCK_EX (a PPU-exclusive
lease: it fails if any Site worker holds its shared lease and blocks Root
reloads). Register access goes through the existing OPPCommonRegisters and
LT02 LoopTestDriver APIs; this file only adds admission and evidence.

Never loads FPGA, touches Golden, OpenOCD, a DUT, a pad output or a Site
window outside the Universal read/scratch plan above.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

# The protected Root tree is verified file-for-file; importing its modules
# must never leave __pycache__ behind (PRIVILEGED_CODE_EXTRA_FILE_DENIED).
sys.dont_write_bytecode = True
HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
# The installed Runtime release's reviewed plasma_interfaces package.
sys.path.insert(0, str(HERE.parents[2] / "software/python"))
import plasma_swd_site_admission as site_admission  # noqa: E402

COMMON_IMAGE_ID = 0x7a322d7377642d6f70702d76352d3031  # verify_hwh.IMAGE_ID
SCRATCH = 0x40
LT02_CASES = (1, 4, 5, 1023, 1024, 1025, 2048, 2049, 4097, 8193)


# Universal per-window register plans: (readable, writable scratch) offsets.
SWD_READ = frozenset({0x00, 0x04, 0x08, 0x0C, 0x24, 0x28, 0x2C, 0x30, 0x34, 0x38})
UART_REG = 0x1000  # AXI UART16550 register block inside its 64 KiB window
UART_READ = frozenset({UART_REG + 0x04, UART_REG + 0x0C, UART_REG + 0x10, UART_REG + 0x1C})
UART_SCRATCH = UART_REG + 0x1C
SPI_READ = frozenset({0x1C, 0x28, 0x60, 0x64})
IIC_READ = frozenset({0x1C, 0x28, 0x100, 0x104, 0x120})
IIC_SCRATCH = 0x120  # RX_FIFO_PIRQ, 4 bits
INTC_READ = frozenset({0x00, 0x08, 0x1C})
PR_READ = frozenset({0x00, 0x04, 0x08, 0x10, 0x14, 0x18, 0x1C, 0x2C, 0x30, 0x34,
                     0x38, 0x3C, 0x4C, 0x50, 0x54, 0x100, 0x104, 0x140, 0x144})
PR_WRITE = frozenset({0x100, 0x104})
PR_FULL_ROUTE = list(range(2, 14))  # every endpoint once: all 48 SHADOW bits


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


def universal_image_id(site_present: int, capabilities: int) -> int:
    count = bin(site_present).count("1")
    namespace = "plasma-multi-v4" if capabilities & 0x10 else "plasma-multi-v3"
    digest = hashlib.sha256(
        f"{namespace}:pynq-z2:{count}:{capabilities & 0xF}".encode()).hexdigest()
    return int(digest[:32], 16)


def universal_apertures(resources: dict, MMIOAperture) -> list:
    out = []
    for name, entry in sorted(resources.items()):
        kind, base = entry[0], entry[2]
        if kind == "swd-site":
            out.append(MMIOAperture(base, SWD_READ, frozenset()))
        elif kind == "native-uart":
            out.append(MMIOAperture(base, UART_READ, frozenset({UART_SCRATCH}), size=0x2000))
        elif kind == "native-spi":
            out.append(MMIOAperture(base, SPI_READ, frozenset()))
        elif kind == "spi-clock":
            out.append(MMIOAperture(base, frozenset({0, 4, 8, 16}), frozenset()))
        elif kind == "native-iic":
            out.append(MMIOAperture(base, IIC_READ, frozenset({IIC_SCRATCH})))
        elif kind == "irq-controller":
            out.append(MMIOAperture(base, INTC_READ, frozenset()))
        elif kind == "pin-router":
            out.append(MMIOAperture(base, PR_READ, PR_WRITE))
    return out


def masked(rec: dict, offset: int, mask: int, value: int) -> bool:
    return int(rec[f"0x{offset:04X}"], 16) & mask == value


def hexmap(port, base: int, offsets) -> dict:
    return {f"0x{o:04X}": f"0x{port.read32(base + o):08X}" for o in sorted(offsets)}


def scratch_walk(port, address: int, mask: int, patterns) -> dict:
    """Write/readback/restore; restore always attempted, never retried."""
    original = port.read32(address)
    seen, error = [], None
    try:
        for pattern in patterns:
            port.write32(address, pattern & mask)
            value = port.read32(address) & mask
            seen.append(f"0x{value:08X}")
            if value != pattern & mask:
                error = f"readback 0x{value:08X} != 0x{pattern & mask:08X}"
                break
    finally:
        port.write32(address, original)
        restored = port.read32(address)
    return {"original": f"0x{original:08X}", "readback": seen, "error": error,
            "restored": restored == original}


def universal(port, resources: dict, common_info, pin_router_lib: Path) -> dict:
    from plasma_interfaces.pin_router import PinRouter, PinRouterError, load_library
    present = common_info.site_present
    sites = sorted({e[1] for e in resources.values() if e[0] == "pin-router"})
    by = {(e[0], e[1]): e[2] for e in resources.values()}
    out = {"sites": sites, "pin_router_lib_sha256": hashlib.sha256(
        pin_router_lib.read_bytes()).hexdigest(), "site": {}}
    lib = load_library(pin_router_lib)
    routers = {}
    # B03/B04/B05 read-only identity and safe status per Site.
    for site in sites:
        swd, uart, spi, iic, pr = (by[(k, site)] for k in (
            "swd-site", "native-uart", "native-spi", "native-iic", "pin-router"))
        rec = {"swd": hexmap(port, swd, SWD_READ), "uart": hexmap(port, uart, UART_READ),
               "spi": hexmap(port, spi, SPI_READ), "iic": hexmap(port, iic, IIC_READ)}
        router = PinRouter(lib, port.read32, port.write32, site_id=site, base=pr,
                           max_polls=8)
        router.admit()
        routers[site] = router
        rec["pin_router"] = {
            "base": f"0x{pr:08X}", "version": f"0x{router.version:08X}",
            "capability": router.capability, "status": router.status(),
            "active": router.active(), "shadow": router.shadow(),
            "pad_oe": router.pad_oe(), "native_lock": router.native_lock(),
            "gpio_state": list(router.gpio_state()), "gpio_in": router.gpio_in()}
        s, p = rec["swd"], rec["pin_router"]
        rec["checks"] = {
            "swd_id": s["0x0000"] == f"0x{0x00050000 | site:08X}",
            "swd_idle_off": s["0x0004"] == s["0x0024"] == s["0x0038"] == s["0x0028"] ==
                            "0x00000000",
            # Masks follow the #1569 native testbench reset expectations.
            "uart_lcr_reset": masked(rec["uart"], UART_REG + 0x0C, 0xFF, 0x03),
            "uart_ier_zero": masked(rec["uart"], UART_REG + 0x04, 0xFF, 0),
            "spi_cr_reset": masked(rec["spi"], 0x60, 0x3FF, 0x180),
            "iic_cr_zero": masked(rec["iic"], 0x100, 0xFF, 0),
            "pr_version": router.version == 0x00020000,  # Pin Router ABI 2.0
            "pr_capability": router.capability == (common_info.capabilities & 0xF),
            "pr_safe": p["active"] == p["pad_oe"] == p["native_lock"] == p["shadow"] == 0 and
                       p["gpio_state"] == [0, 0, 0] and not p["status"] & 1}
        clock = by.get(("spi-clock", site))
        if clock is not None:
            rec["spi_clock"] = hexmap(port, clock, {0, 4, 8, 16})
            rec["checks"]["spi_clock_identity"] = (
                rec["spi_clock"]["0x0000"] == "0x53434431" and
                rec["spi_clock"]["0x0004"] == "0x00010000" and
                1 <= int(rec["spi_clock"]["0x0008"], 16) <= 250)
        out["site"][str(site)] = rec
    intc = by.get(("irq-controller", 0))
    if intc is not None:
        regs = hexmap(port, intc, INTC_READ)
        out["intc"] = {"base": f"0x{intc:08X}", "regs": regs,
                       "checks": {"ier_zero": regs["0x0008"] == "0x00000000",
                                  "mer_zero": regs["0x001C"] == "0x00000000"}}
    # SHADOW full-width write/readback (no output: PERMIT low keeps ACTIVE 0).
    idle = all(all(out["site"][str(s)]["checks"][k] for k in ("swd_idle_off", "pr_safe"))
               for s in sites)
    need(idle, "SITE_NOT_IDLE_FOR_SCRATCH")
    full = routers[sites[0]].encode_route(PR_FULL_ROUTE)
    for site in sites:
        router = routers[site]
        rec = out["site"][str(site)]
        error = None
        try:
            router.stage_route(full)
            rec["pin_router"]["shadow_full"] = f"0x{router.shadow():012X}"
            rec["pin_router"]["active_after_stage"] = router.active()
            rec["pin_router"]["pad_oe_after_stage"] = router.pad_oe()
        except PinRouterError as exc:
            error = exc.code
        finally:
            try:
                rec["pin_router"]["cleanup"] = router.safe_cleanup()
            except PinRouterError as exc:
                error = error or f"cleanup:{exc.code}"
        rec["pin_router"]["shadow_error"] = error
        rec["checks"]["pr_shadow_full"] = (
            error is None and rec["pin_router"]["shadow_full"] == f"0x{full:012X}" and
            rec["pin_router"]["active_after_stage"] == 0 and
            rec["pin_router"]["pad_oe_after_stage"] == 0 and
            rec["pin_router"]["cleanup"]["shadow"] == 0 and
            rec["pin_router"]["cleanup"]["writes"] == 2)
        uart, iic = by[("native-uart", site)], by[("native-iic", site)]
        rec["scratch"] = {
            "uart_scr": scratch_walk(port, uart + UART_SCRATCH, 0xFF, (0x00, 0xFF, 0xA5, 0x5A)),
            "iic_pirq": scratch_walk(port, iic + IIC_SCRATCH, 0xF, (0, 0xF, 0xA, 0x5))}
        rec["checks"]["native_scratch"] = all(
            v["error"] is None and v["restored"] for v in rec["scratch"].values())
    # B06 isolation: distinct value per Site, every Site read back, restore.
    iso = {"written": {}, "observed": {}, "errors": []}
    original = {site: (port.read32(by[("native-uart", site)] + UART_SCRATCH),
                       port.read32(by[("native-iic", site)] + IIC_SCRATCH)) for site in sites}
    try:
        for site in sites:
            route = routers[site].encode_route([1] * site + [0] * (12 - site))
            uart = by[("native-uart", site)] + UART_SCRATCH
            iic = by[("native-iic", site)] + IIC_SCRATCH
            routers[site].stage_route(route)
            port.write32(uart, 0x30 + site)
            port.write32(iic, site)
            iso["written"][str(site)] = [f"0x{route:012X}", 0x30 + site, site]
        for site in sites:
            iso["observed"][str(site)] = [
                f"0x{routers[site].shadow():012X}",
                port.read32(by[("native-uart", site)] + UART_SCRATCH) & 0xFF,
                port.read32(by[("native-iic", site)] + IIC_SCRATCH) & 0xF]
    except Exception as exc:  # recorded, never retried
        iso["errors"].append(f"{type(exc).__name__}:{exc}")
    finally:
        for site in sites:
            port.write32(by[("native-uart", site)] + UART_SCRATCH, original[site][0])
            port.write32(by[("native-iic", site)] + IIC_SCRATCH, original[site][1])
            try:
                iso.setdefault("cleanup", {})[str(site)] = routers[site].safe_cleanup()
            except PinRouterError as exc:
                iso["errors"].append(f"cleanup{site}:{exc.code}")
    iso["isolated"] = not iso["errors"] and iso["observed"] == iso["written"] and all(
        c["shadow"] == 0 and c["active"] == 0 and c["pad_oe"] == 0
        for c in iso.get("cleanup", {}).values())
    out["isolation"] = iso
    out["counters"] = {str(s): routers[s].counters for s in sites}
    out["checks"] = {
        "all_present_sites_declared": sites == [s for s in range(1, 5) if present >> (s - 1) & 1],
        "sites": all(all(out["site"][str(s)]["checks"].values()) for s in sites),
        "intc": intc is None or all(out["intc"]["checks"].values()),
        "isolation": iso["isolated"],
        "no_core_poison": not any(c["poisoned"] for c in out["counters"].values())}
    return out


def run(*, build_sha: str, data: bool, protected_root: Path,
        pin_router_lib: Path | None = None) -> dict:
    from plasma_interfaces.linux_mmio import LinuxMMIO, MMIOAperture
    from plasma_interfaces.mmio_loop_test import LoopTestDriver, loopback_aperture
    from plasma_interfaces.opp_common_registers import (
        OPPCommonRegisters, READ_OFFSETS, WRITE_OFFSETS)
    release, state, resources, code_sha = admit(protected_root=protected_root)
    common = resources["opp-common-v1"][2]
    is_universal = any(e[0] == "pin-router" for e in resources.values())
    need(not is_universal or pin_router_lib is not None, "PIN_ROUTER_LIB_REQUIRED")
    apertures = [MMIOAperture(common, READ_OFFSETS, WRITE_OFFSETS)]
    if is_universal:
        apertures += universal_apertures(resources, MMIOAperture)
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
                "image_id": info.image_id == (
                    universal_image_id(release.site_bitmap, info.capabilities)
                    if is_universal else COMMON_IMAGE_ID),
                "build_id": f"{info.build_id:032x}" == build_sha[:32],
                "site_present": info.site_present == (
                    release.site_bitmap if is_universal else 3),
                "site_ready": info.site_ready == 0}}
        if is_universal:
            report["common"]["checks"]["capabilities"] = info.capabilities == (
                0x1F if any(e[0] == "spi-clock" for e in resources.values()) else 0xF)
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
        if is_universal:
            ulog: list = []
            report["universal"] = universal(RecordingPort(mmio, ulog), resources, info,
                                            pin_router_lib)
            report["universal"]["written_addresses"] = sorted({e[1] for e in ulog if e[0] == "W"})
            report["universal"]["accesses"] = {"reads": sum(e[0] == "R" for e in ulog),
                                               "writes": sum(e[0] == "W" for e in ulog)}
    report["finished_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    report["result"] = "PASS" if (
        all(report["common"]["checks"].values()) and error is None and
        (not data or all(c["match"] and c["tx_crc32"] == c["rx_crc32"]
                         for c in report["lt02"]["cases"])) and
        (not is_universal or all(report["universal"]["checks"].values()))) else "FAIL"
    return report


# Exact source-only diagnostic closure. The stand-alone kit intentionally
# has no production plasma_interfaces package initialization or site-packages.
# This does not replace the installed Runtime package or protected Root tree.
DIAG_KIT_MODULES = ("linux_mmio", "mmio_loop_test", "opp_common_registers",
                    "pin_router", "swd_site")
DIAG_KIT_FILES = ("scripts/z2/plasma_opp_common_diag.py",
                  "scripts/z2/plasma_swd_site_admission.py",
                  *(f"software/python/plasma_interfaces/{name}.py"
                    for name in DIAG_KIT_MODULES))
DIAG_KIT_INIT = "software/python/plasma_interfaces/__init__.py"


def verify_kit_imports() -> dict:
    """Import the actual staged files in isolation; no Root or MMIO action."""
    root = HERE.parents[2]
    package = importlib.import_module("plasma_interfaces")
    need(Path(package.__file__).resolve() == root / DIAG_KIT_INIT,
         "DIAG_KIT_PACKAGE_ORIGIN_INVALID")
    need((root / DIAG_KIT_INIT).read_bytes() == b"", "DIAG_KIT_INIT_NOT_EMPTY")
    need(Path(site_admission.__file__).resolve() ==
         root / "scripts/z2/plasma_swd_site_admission.py", "DIAG_KIT_ADMISSION_ORIGIN_INVALID")
    for name in DIAG_KIT_MODULES:
        module = importlib.import_module(f"plasma_interfaces.{name}")
        need(Path(module.__file__).resolve() ==
             root / f"software/python/plasma_interfaces/{name}.py",
             "DIAG_KIT_MODULE_ORIGIN_INVALID")
    return {"result": "IMPORTS_VERIFIED", "hardware": "NOT_RUN",
            "modules": list(DIAG_KIT_MODULES)}


def prepare_kit(destination: Path) -> dict:
    """Create a source-only kit and publish its manifest after clean imports."""
    destination = destination.resolve()
    destination.mkdir(parents=True, exist_ok=False)
    root = HERE.parents[2]
    for relative in DIAG_KIT_FILES:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / relative, target)
    (destination / DIAG_KIT_INIT).write_bytes(b"")
    # No source checkout on PYTHONPATH, no installed packages, no host test
    # package stub. The child never calls run(), admit() or LinuxMMIO().
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-S",
         str(destination / DIAG_KIT_FILES[0]), "--verify-imports"],
        cwd=destination, check=True, capture_output=True, text=True, timeout=30,
    )
    evidence = json.loads(completed.stdout)
    need(evidence.get("result") == "IMPORTS_VERIFIED", "DIAG_KIT_IMPORT_TEST_FAILED")
    entries = sorted((*DIAG_KIT_FILES, DIAG_KIT_INIT))
    sums = "".join(f"{hashlib.sha256((destination / rel).read_bytes()).hexdigest()}  {rel}\n"
                   for rel in entries)
    (destination / "SHA256SUMS").write_text(sums, encoding="utf-8")
    return {**evidence, "kit": str(destination), "files": len(entries),
            "manifest_sha256": hashlib.sha256(sums.encode()).hexdigest(),
            "pin_router_native_library": "EXTERNAL_QUALIFIED_ARM_ARTIFACT"}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--build-sha")
    mode.add_argument("--prepare-kit", type=Path, help="Stage and import-check a source-only diagnostic kit")
    mode.add_argument("--verify-imports", action="store_true", help="Import-only kit check; no register access")
    parser.add_argument("--data-loopback", action="store_true")
    parser.add_argument("--pin-router-lib", type=Path,
                        help="libplasma_pin_router.so built from the reviewed C source")
    parser.add_argument("--protected-root", type=Path,
                        default=site_admission.PROTECTED_ROOT)
    args = parser.parse_args(argv)
    try:
        if args.prepare_kit is not None:
            print(json.dumps(prepare_kit(args.prepare_kit), sort_keys=True))
            return 0
        if args.verify_imports:
            print(json.dumps(verify_kit_imports(), sort_keys=True))
            return 0
        need(len(args.build_sha) == 40 and
             all(c in "0123456789abcdef" for c in args.build_sha), "BUILD_SHA_INVALID")
        report = run(build_sha=args.build_sha, data=args.data_loopback,
                     protected_root=args.protected_root,
                     pin_router_lib=args.pin_router_lib)
    except Exception as exc:
        print(json.dumps({"result": "DENIED_OR_ERROR",
                          "error": f"{type(exc).__name__}:{exc}"}))
        return 2
    print(json.dumps(report, indent=1))
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
