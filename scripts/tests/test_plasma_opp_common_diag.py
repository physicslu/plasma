"""Host-only: Z2 OPP Common/LT02 diagnostic logic over a SIMULATED word map.

The simulated registers prove only evidence recording, restore and verdicts;
they are never physical PL Loopback evidence.
"""
from __future__ import annotations

from pathlib import Path
import importlib.util
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if sys.version_info < (3, 11):  # plasma_interfaces needs StrEnum; Z2 Runtime is 3.12
    raise unittest.SkipTest("plasma_interfaces requires Python >= 3.11")
sys.path.insert(0, str(ROOT / "software/python"))
import types as _types
if "plasma_interfaces" not in sys.modules:  # Z2 kit layout: no package __init__ side effects
    _pkg = _types.ModuleType("plasma_interfaces")
    _pkg.__path__ = [str(ROOT / "software/python/plasma_interfaces")]
    sys.modules["plasma_interfaces"] = _pkg
spec = importlib.util.spec_from_file_location(
    "plasma_opp_common_diag", ROOT / "scripts/z2/plasma_opp_common_diag.py")
diag = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diag)

COMMON, LT02 = 0x43C03000, 0x43C0F000
SHA = "0123456789abcdef0123456789abcdef01234567"


class SimMMIO:
    """Common v1 + LT02 behaviour; scratch may be forced to stick."""

    stuck_scratch = False

    def __init__(self, apertures):
        self.bases = {a.base for a in apertures}
        self.words = {COMMON + 0x40: 0xC0FFEE00}
        self.writes = self.reads = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def read32(self, address):
        fixed = {COMMON: 0x4D534C50, COMMON + 4: 0x00010000,
                 COMMON + 0x30: 3, COMMON + 0x34: 0,
                 LT02: 0x4C543032, LT02 + 4: 0x00010000, LT02 + 8: 1,
                 LT02 + 0x0C: 2048, LT02 + 0x14: 1,
                 LT02 + 0x18: self.writes, LT02 + 0x1C: self.reads}
        image = diag.COMMON_IMAGE_ID
        build = int(SHA[:32], 16)
        for i in range(4):
            fixed[COMMON + 0x08 + 4 * i] = (image >> (32 * i)) & 0xFFFFFFFF
            fixed[COMMON + 0x18 + 4 * i] = (build >> (32 * i)) & 0xFFFFFFFF
        if address in fixed:
            return fixed[address]
        if LT02 + 0x100 <= address < LT02 + 0x900:
            self.reads += 1
        return self.words.get(address, 0)

    def write32(self, address, value):
        if LT02 + 0x100 <= address < LT02 + 0x900:
            self.writes += 1
        if address == COMMON + 0x40 and self.stuck_scratch:
            return
        self.words[address] = value


POLICY = {"swd-v5-site1": ("swd-site", 1, 0x43C01000, 0x1000, (), "site-owner"),
          "swd-v5-site2": ("swd-site", 2, 0x43C02000, 0x1000, (), "site-owner"),
          "opp-common-v1": ("ppu-common", 0, COMMON, 0x1000, (), "identity-ro-scratch-rw"),
          "lt02-diag-v1": ("diagnostic", 0, LT02, 0x1000, (), "diagnostic-exclusive")}


class Release:
    image_id, firmware_sha256 = "z2-swd-opp-v1-test", "f" * 64


def admitted(resources=POLICY):
    return (Release, {"session_id": "fpga-session", "boot_id": "boot"},
            resources, "c" * 64)


class DiagnosticTests(unittest.TestCase):
    def run_diag(self, *, data=True, resources=POLICY, stuck=False):
        SimMMIO.stuck_scratch = stuck
        with patch.object(diag, "admit", return_value=admitted(resources)), \
             patch("plasma_interfaces.linux_mmio.LinuxMMIO", SimMMIO):
            return diag.run(build_sha=SHA, data=data, protected_root=Path("/x"))

    def test_identity_scratch_and_lt02_pass_records_every_scratch_access(self):
        report = self.run_diag()
        self.assertEqual(report["result"], "PASS")
        self.assertTrue(all(report["common"]["checks"].values()))
        writes = [e[2] for e in report["scratch"]["accesses"] if e[0] == "W"]
        self.assertEqual(writes, ["0x00000000", "0xFFFFFFFF", "0xAAAAAAAA",
                                  "0x55555555", "0x12345678", "0xC0FFEE00"])
        self.assertEqual(report["scratch"]["accesses"][0], ["R", "0x43C03040", "0xC0FFEE00"])
        self.assertEqual(report["scratch"]["accesses"][-1], ["R", "0x43C03040", "0xC0FFEE00"])
        self.assertEqual([c["length"] for c in report["lt02"]["cases"]],
                         list(diag.LT02_CASES))
        self.assertTrue(all(c["match"] and c["tx_crc32"] == c["rx_crc32"]
                            for c in report["lt02"]["cases"]))

    def test_scratch_mismatch_is_fail_and_restore_is_still_attempted(self):
        report = self.run_diag(data=False, stuck=True)
        self.assertEqual(report["result"], "FAIL")
        self.assertIn("SCRATCH readback mismatch", report["scratch"]["error"])
        self.assertEqual(report["scratch"]["accesses"][-2][0], "W")

    def test_data_loopback_requires_lt02_resource(self):
        legacy = {k: v for k, v in POLICY.items() if k != "lt02-diag-v1"}
        with self.assertRaisesRegex(diag.DiagnosticDenied, "IMAGE_HAS_NO_LT02_RESOURCE"):
            self.run_diag(resources=legacy)

    def test_payload_patterns_are_deterministic_and_cover_bit_patterns(self):
        self.assertEqual(diag.payload(4, 0), b"\x00" * 4)
        self.assertEqual(diag.payload(4, 1), b"\xff" * 4)
        self.assertEqual(diag.payload(4, 2), b"\xaa" * 4)
        self.assertEqual(diag.payload(4, 3), b"\x55" * 4)
        self.assertEqual(diag.payload(300, 5), diag.payload(300, 5))

    def test_real_standalone_kit_imports_without_package_stub(self):
        import hashlib
        import json
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            kit = Path(tmp) / "kit"
            evidence = diag.prepare_kit(kit)
            self.assertEqual(evidence["result"], "IMPORTS_VERIFIED")
            self.assertEqual(evidence["hardware"], "NOT_RUN")
            self.assertEqual((kit / diag.DIAG_KIT_INIT).read_bytes(), b"")
            self.assertNotEqual((ROOT / diag.DIAG_KIT_INIT).read_bytes(), b"")
            manifest = (kit / "SHA256SUMS").read_text()
            self.assertEqual(len(manifest.splitlines()), len(diag.DIAG_KIT_FILES) + 1)
            for line in manifest.splitlines():
                digest, relative = line.split("  ", 1)
                self.assertEqual(hashlib.sha256((kit / relative).read_bytes()).hexdigest(), digest)
            # Negative case: a missing Universal Pin Router module must fail
            # even before the diagnostic attempts any Root or register access.
            (kit / "software/python/plasma_interfaces/pin_router.py").unlink()
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-S", str(kit / diag.DIAG_KIT_FILES[0]),
                 "--verify-imports"], cwd=kit, capture_output=True, text=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("pin_router", json.loads(result.stdout)["error"])

    def test_never_writes_bytecode_into_the_protected_root(self):
        self.assertTrue(sys.dont_write_bytecode)
        self.assertIn("sys.dont_write_bytecode = True",
                      (ROOT / "scripts/z2/plasma_opp_common_diag.py").read_text())

    def test_non_root_is_denied_before_any_mmio(self):
        with patch.object(diag.os, "geteuid", return_value=1000):
            with self.assertRaisesRegex(diag.DiagnosticDenied, "ROOT_REQUIRED"):
                diag.admit(protected_root=Path("/opt/plasma/privileged/fpga-root"))


UCOMMON = COMMON
USITES = (1, 2, 3, 4)


def _upolicy():
    import importlib
    sys.path.insert(0, str(ROOT))
    guard = importlib.import_module("pl.hil.fpga_image_guard")
    names = ["opp-common-v1", "lt02-diag-v1", "irq-intc-v1"] + [
        f"{k}-site{s}" for s in USITES for k in
        ("swd-v5", "uart16550", "quad-spi", "axi-iic", "pin-router")]
    return {n: guard.MMIO_RESOURCES[n] for n in names}


class UniversalSim(SimMMIO):
    """Universal register map; enforces LinuxMMIO's exact write allowlist."""

    shadow_stuck_site = None

    def __init__(self, apertures):
        super().__init__(apertures)
        self.apertures = apertures
        self.wrote = []
        res = _upolicy()
        self.kind = {}
        for entry in res.values():
            self.kind[entry[2]] = (entry[0], entry[1])

    def _window(self, address):
        for a in self.apertures:
            if a.base <= address < a.base + a.size:
                return a
        raise AssertionError(f"unmapped 0x{address:08X}")

    def read32(self, address):
        a = self._window(address)
        off = address - a.base
        assert off in a.readable, hex(address)
        kind, site = self.kind.get(a.base, ("common", 0))
        if kind == "ppu-common" or kind == "diagnostic":
            if address in (COMMON + 0x28,):
                return 0xF
            if address == COMMON + 0x30:
                return 0xF
            if address == COMMON + 0x08 or COMMON + 0x08 < address < COMMON + 0x18:
                image = diag.universal_image_id(0xF, 0xF)
                return (image >> (32 * ((address - COMMON - 8) // 4))) & 0xFFFFFFFF
            return super().read32(address)
        fixed = {("swd-site", 0x00): 0x00050000 | site,
                 ("native-uart", 0x100C): 0x03, ("native-spi", 0x60): 0x180,
                 ("native-spi", 0x64): 0x25, ("native-iic", 0x104): 0xC0,
                 ("pin-router", 0x00): 0x504D5558, ("pin-router", 0x04): 0x00020000,
                 ("pin-router", 0x08): 0xF}
        if (kind, off) in fixed:
            return fixed[(kind, off)]
        return self.words.get(address, 0)

    def write32(self, address, value):
        a = self._window(address)
        off = address - a.base
        if off not in a.writable:
            raise PermissionError(f"not in write allowlist 0x{address:08X}")
        kind, site = self.kind.get(a.base, ("common", 0))
        self.wrote.append(address)
        if kind == "pin-router":
            # Pin Router ABI 2.0 per-write receipt: next SEQ, ACCEPTED, offset.
            seq = (self.words.get(a.base + 0x54, 0) + 1) & 0xFF
            self.words[a.base + 0x54] = ((off >> 2) << 24) | 0x100 | seq
            if site == self.shadow_stuck_site:
                return
        super().write32(address, value)


class UniversalDiagnosticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import shutil
        import tempfile
        from plasma_interfaces.pin_router import build_library
        if not (shutil.which("cc") or shutil.which("gcc")):
            raise unittest.SkipTest("C compiler unavailable")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.lib = build_library(Path(cls.tmp.name) / "libplasma_pin_router.so",
                                ROOT / "software/native/pin_router/plasma_pin_router.c")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_u(self, stuck=None):
        class URelease:
            image_id, firmware_sha256, site_bitmap = "plasma-multi-v1-test", "f" * 64, 0xF
        UniversalSim.shadow_stuck_site = stuck
        SimMMIO.stuck_scratch = False
        sims = []

        def factory(apertures):
            sims.append(UniversalSim(apertures))
            return sims[-1]
        admitted_u = (URelease, {"session_id": "s", "boot_id": "b"}, _upolicy(), "c" * 64)
        with patch.object(diag, "admit", return_value=admitted_u), \
             patch("plasma_interfaces.linux_mmio.LinuxMMIO", side_effect=factory):
            report = diag.run(build_sha=SHA, data=False, protected_root=Path("/x"),
                              pin_router_lib=self.lib)
        return report, sims[0]

    def test_universal_pass_writes_only_scratch_and_shadow(self):
        report, sim = self.run_u()
        u = report["universal"]
        self.assertEqual(report["result"], "PASS", (u["checks"], report["common"], report["scratch"]))
        self.assertTrue(report["common"]["checks"]["capabilities"])
        self.assertEqual(u["sites"], [1, 2, 3, 4])
        allowed = set()
        for s in USITES:
            pol = _upolicy()
            allowed |= {pol[f"pin-router-site{s}"][2] + 0x100, pol[f"pin-router-site{s}"][2] + 0x104,
                        pol[f"uart16550-site{s}"][2] + diag.UART_SCRATCH,
                        pol[f"axi-iic-site{s}"][2] + diag.IIC_SCRATCH}
        self.assertTrue({a for a in sim.wrote if a != COMMON + 0x40} <= allowed)
        for s in USITES:
            pr = u["site"][str(s)]["pin_router"]
            self.assertEqual(pr["shadow_full"], "0x DCBA98765432".replace(" ", ""))
            self.assertEqual((pr["active"], pr["pad_oe"], pr["native_lock"]), (0, 0, 0))
        self.assertTrue(u["isolation"]["isolated"])
        self.assertEqual(u["isolation"]["observed"]["3"][0], "0x000000000111")
        # Every scratch/shadow ended restored.
        self.assertTrue(all(sim.words.get(a, 0) == 0 for a in allowed))

    def test_universal_shadow_stuck_site_fails_and_still_cleans(self):
        report, _ = self.run_u(stuck=3)
        u = report["universal"]
        self.assertEqual(report["result"], "FAIL")
        self.assertFalse(u["site"]["3"]["checks"]["pr_shadow_full"])
        self.assertEqual(u["site"]["3"]["pin_router"]["shadow_error"], "READBACK")
        self.assertTrue(u["site"]["2"]["checks"]["pr_shadow_full"])

    def test_universal_requires_pin_router_lib(self):
        class URelease:
            image_id, firmware_sha256, site_bitmap = "x", "f" * 64, 0xF
        with patch.object(diag, "admit", return_value=(URelease, {"session_id": "s", "boot_id": "b"},
                                                       _upolicy(), "c" * 64)):
            with self.assertRaisesRegex(diag.DiagnosticDenied, "PIN_ROUTER_LIB_REQUIRED"):
                diag.run(build_sha=SHA, data=False, protected_root=Path("/x"))


if __name__ == "__main__":
    unittest.main()
