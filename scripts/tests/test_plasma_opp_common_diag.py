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
sys.path.insert(0, str(ROOT / "software/python"))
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

    def test_non_root_is_denied_before_any_mmio(self):
        with patch.object(diag.os, "geteuid", return_value=1000):
            with self.assertRaisesRegex(diag.DiagnosticDenied, "ROOT_REQUIRED"):
                diag.admit(protected_root=Path("/opt/plasma/privileged/fpga-root"))


if __name__ == "__main__":
    unittest.main()
