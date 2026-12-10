#!/usr/bin/env python3
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from device_catalog_admission_framework import CandidateManualReview, CandidateReject  # noqa: E402
from stm32f2_admission_policy import (  # noqa: E402
    CANONICAL_FIELDS,
    TARGET_CONFIG,
    build_canonical_row,
)
PLAN_PATH = HERE / "stm32f2-phase4.3d-admission-plan.json"


class STM32F2Phase43CPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.plan = json.loads(PLAN_PATH.read_text(encoding="utf-8"))
        cls.candidates = {
            item["icpn"]: item for item in cls.plan["candidates"]
        }

    def _candidate(self, icpn: str = "STM32F205RBT6") -> dict:
        item = self.candidates[icpn]
        return {
            "manufacturer": item["manufacturer"],
            "base_device": item["base_device"],
            "icpn": item["icpn"],
            "authoritative_evidence": copy.deepcopy(item["authoritative_evidence"]),
            "base_mapping": copy.deepcopy(item["base_mapping"]),
        }

    def test_exact_candidate_metadata(self) -> None:
        rows = {
            icpn: build_canonical_row(self._candidate(icpn), list(CANONICAL_FIELDS))
            for icpn in self.candidates
        }
        for icpn, row in rows.items():
            self.assertEqual(row, self.candidates[icpn]["proposed_canonical_row"])
        self.assertEqual(
            (rows["STM32F205RBT6"]["package"], rows["STM32F205RBT6"]["pin_count"]),
            ("LQFP", "64"),
        )
        self.assertEqual(rows["STM32F205RBT6"]["flash_size"], "128 KiB")
        self.assertEqual(rows["STM32F205RBT6"]["temperature_grade"], "-40 to 85 C")
        self.assertEqual(rows["STM32F205RBT6"]["option_suffix"], "")
        self.assertEqual(rows["STM32F205RBT6TR"]["option_suffix"], "TR")
        self.assertEqual(rows["STM32F205RBT7"]["temperature_grade"], "-40 to 105 C")
        self.assertEqual(
            (rows["STM32F207ICH6"]["package"], rows["STM32F207ICH6"]["pin_count"]),
            ("UFBGA", "176"),
        )
        self.assertEqual(rows["STM32F207ICH6"]["flash_size"], "256 KiB")
        self.assertEqual(rows["STM32F207ICT6"]["package"], "LQFP")
        self.assertEqual(rows["STM32F215RET6"]["flash_size"], "512 KiB")
        self.assertEqual(rows["STM32F217IEH6"]["flash_size"], "512 KiB")
        self.assertTrue(
            all(row["openocd_target_config"] == TARGET_CONFIG for row in rows.values())
        )

    def test_unsupported_package_code_is_rejected(self) -> None:
        candidate = self._candidate()
        candidate["icpn"] = "STM32F205RBU6"
        with self.assertRaisesRegex(CandidateReject, "package code"):
            build_canonical_row(candidate, list(CANONICAL_FIELDS))

    def test_unsupported_temperature_code_is_rejected(self) -> None:
        candidate = self._candidate()
        candidate["icpn"] = "STM32F205RBT3"
        with self.assertRaisesRegex(CandidateReject, "temperature code"):
            build_canonical_row(candidate, list(CANONICAL_FIELDS))

    def test_unsupported_flash_code_requires_manual_review(self) -> None:
        candidate = self._candidate()
        candidate["base_device"] = "STM32F205R8"
        candidate["icpn"] = "STM32F205R8T6"
        with self.assertRaisesRegex(CandidateManualReview, "flash-size code"):
            build_canonical_row(candidate, list(CANONICAL_FIELDS))

    def test_unsupported_option_suffix_is_rejected(self) -> None:
        candidate = self._candidate()
        candidate["icpn"] = "STM32F205RBT6M"
        with self.assertRaisesRegex(CandidateReject, "option suffix"):
            build_canonical_row(candidate, list(CANONICAL_FIELDS))

    def test_unapproved_base_device_is_rejected(self) -> None:
        candidate = self._candidate()
        candidate["base_device"] = "STM32F205RC"
        candidate["icpn"] = "STM32F205RCT6"
        with self.assertRaisesRegex(CandidateReject, "outside bounded"):
            build_canonical_row(candidate, list(CANONICAL_FIELDS))

    def test_ambiguous_mapping_requires_manual_review(self) -> None:
        candidate = self._candidate()
        candidate["base_mapping"]["status"] = "ambiguous"
        with self.assertRaisesRegex(CandidateManualReview, "one unique"):
            build_canonical_row(candidate, list(CANONICAL_FIELDS))

    def test_wrong_target_mapping_requires_manual_review(self) -> None:
        candidate = self._candidate()
        candidate["base_mapping"]["target_configs"] = ["tcl/target/stm32f4x.cfg"]
        with self.assertRaisesRegex(CandidateManualReview, "target mapping"):
            build_canonical_row(candidate, list(CANONICAL_FIELDS))

    def test_invalid_evidence_digest_is_rejected(self) -> None:
        candidate = self._candidate()
        candidate["authoritative_evidence"]["rendered_dom_sha256"] = "not-a-digest"
        with self.assertRaisesRegex(CandidateReject, "rendered DOM digest"):
            build_canonical_row(candidate, list(CANONICAL_FIELDS))

    def test_canonical_schema_drift_fails_closed(self) -> None:
        candidate = self._candidate()
        with self.assertRaisesRegex(Exception, "schema"):
            build_canonical_row(candidate, list(CANONICAL_FIELDS[:-1]))

if __name__ == "__main__":
    unittest.main()
