from __future__ import annotations

import tempfile
import unittest
import json
from pathlib import Path

from catalog.qualification.stm32f103_low_density_candidate import EXPECTED as LOW_DENSITY_EXACT
from plasma_web.device_catalog import DeviceCatalogIntegrityError, get_default_device_catalog
from catalog.qualification.openocd_software_qualification import (
    OpenOCDSoftwareQualificationRegistry,
    F102_QUALIFICATION_REL,
    F101_QUALIFICATION_REL,
    F101_HIGH_XL_QUALIFICATION_REL,
    F100_QUALIFICATION_REL,
    CONNECTIVITY_QUALIFICATION_REL,
    VFQFPN36_QUALIFICATION_REL,
    REQUIRED_OPERATIONS,
    ROOT,
    get_default_openocd_software_qualification_registry,
)

XL_EXACT = frozenset({
    "STM32F103RFT6", "STM32F103RFT6TR", "STM32F103RGT6", "STM32F103RGT6TR",
    "STM32F103RGT7", "STM32F103VFT6", "STM32F103VFT6TR", "STM32F103VFT7",
    "STM32F103VGT6", "STM32F103VGT6TR", "STM32F103VGT7", "STM32F103VGT7TR",
    "STM32F103ZFH6", "STM32F103ZFH6TR", "STM32F103ZFT6", "STM32F103ZGH6",
    "STM32F103ZGH6TR", "STM32F103ZGH7", "STM32F103ZGT6", "STM32F103ZGT6TR",
})


EVIDENCE_FILES = (
    "release/plasma-openocd-engine.json",
    "release/openocd-qualification/plasma-openocd-5088db4c9154-stm32f1-source-lock-v2.json",
    "release/openocd-qualification/stm32f103-xl-target-config-source-lock-v2.json",
    "release/openocd-qualification/openocd-0.12.0-stm32f1-source-lock-v1.json",
    "release/openocd-qualification/stm32f103-xl-target-config-source-lock-v1.json",
    "data/ic-support/target/plasma_stm32f103xl.cfg",
    "release/openocd-qualification/openocd-0.12.0-stm32f103-v11.json",
    VFQFPN36_QUALIFICATION_REL,
    "release/openocd-qualification/openocd-0.12.0-stm32f102-13-v1.json",
    "release/openocd-qualification/openocd-0.12.0-stm32f101-low-medium-30-v1.json",
    "release/openocd-qualification/openocd-0.12.0-stm32f101-high-xl-24-v1.json",
    "release/openocd-qualification/openocd-0.12.0-stm32f100-value-line-61-v1.json",
    "release/openocd-qualification/openocd-0.12.0-stm32f105-f107-connectivity-30-v1.json",
    "data/ic-support/profiles/programming/stm32f1-connectivity-line-flash-v1.json",
    "data/ic-support/profiles/programming/stm32f100-low-medium-flash-v1.json",
    "data/ic-support/profiles/programming/stm32f100-high-flash-v1.json",
    "release/openocd-qualification/openocd-0.12.0-stm32f103-xl-20-v1.json",
    "release/openocd-qualification/stm32f103-xl-manufacturer-documentary-lock-v1.json",
    "release/openocd-qualification/catalog-stm32f103-xl-lqfp64-route-v1.json",
    "release/openocd-qualification/catalog-stm32f103-xl-lqfp100-route-v1.json",
    "release/openocd-qualification/catalog-stm32f103-xl-lqfp144-route-v1.json",
    "release/openocd-qualification/catalog-stm32f103-xl-lfbga144-route-v1.json",
    "data/ic-support/profiles/programming/stm32f1-xl-density-flash-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103rf-768k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103rg-1024k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103vf-768k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103vg-1024k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103zf-768k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103zg-1024k-v0.json",
    "docs/architecture/stm32f103-high-xl-l2-data-only-gap-audit-20261127.md",
    "release/openocd-qualification/openocd-0.12.0-stm32f103-v8.json",
    "release/openocd-qualification/openocd-0.12.0-stm32f103-v9.json",
    "release/openocd-qualification/stm32f103-medium-nonlqfp-exact-12-applicability-v1.json",
    "release/openocd-qualification/openocd-0.12.0-stm32f103-medium-nonlqfp-12-v1.json",
    "data/ic-support/benchmarks/stm32f103c/source-lock.json",
    "release/openocd-qualification/openocd-0.12.0-stm32f103-medium-v4.json",
    "release/openocd-qualification/stm32f103-medium-density-lqfp-t6-t7-applicability-v2.json",
    "release/openocd-qualification/stm32f103-medium-density-tr-ordering-equivalence-v3.json",
    "release/openocd-qualification/openocd-0.12.0-stm32f103-high-rvz-package-v4.json",
    "release/openocd-qualification/stm32f103-high-density-rvz-package-t6-t7-applicability-v4.json",
    "release/openocd-qualification/stm32f103-high-density-rvz-lqfp-tr-ordering-equivalence-v3.json",
    "data/ic-support/openocd-comparison/stm32f103c8t6-openocd-v0.12.0-v1.json",
    "data/ic-support/openocd-comparison/stm32f103-high-density-openocd-v0.12.0-v1.json",
    "data/ic-support/benchmarks/stm32f103c/vendor-neutral-admission-contract-v1.json",
    "data/ic-support/benchmarks/stm32f103-high-density/programming-review-v3.json",
    "data/ic-support/profiles/programming/stm32f1-medium-density-flash-v0.json",
    "data/ic-support/profiles/programming/stm32f1-high-density-flash-v0.json",
    "data/ic-support/bindings/stm32f103c-pilot-v0.json",
    "data/ic-support/manufacturer-baseline/stm32f103c8t6-manufacturer-only-v1.json",
    "data/ic-support/execution-ir/stm32f103c-programming-execution-ir-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103c8-64k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103cb-128k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103r8-64k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103rb-128k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103v8-64k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103vb-128k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103rc-256k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103rd-384k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103re-512k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103vc-256k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103vd-384k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103ve-512k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103zc-256k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103zd-384k-v0.json",
    "data/ic-support/profiles/memory-geometry/stm32f103ze-512k-v0.json",
    "data/device-catalog/research/stm32f1-ordering-authority-v2.4.json",
    "data/device-catalog/research/stm32f1-commercial-icpn.csv",
    "data/device-catalog/research/stm32f1-commercial-icpn-v2.csv",
)


def copy_evidence_tree(destination: Path) -> None:
    assert ROOT is not None
    low_paths = [
        "release/openocd-qualification/openocd-0.12.0-stm32f103-v10.json",
        "release/openocd-qualification/openocd-0.12.0-stm32f103-low-density-12-v1.json",
        "release/openocd-qualification/stm32f103-low-density-ds5936-source-lock-v1.json",
        "release/openocd-qualification/stm32f103-low-density-exact-12-applicability-v1.json",
        "data/ic-support/profiles/programming/stm32f1-low-density-flash-v0.json",
    ]
    low_paths += [f"data/ic-support/profiles/memory-geometry/stm32f103{base}-{size}k-v0.json"
                  for base, size in (("c4", 16), ("c6", 32), ("r4", 16), ("r6", 32))]
    low_paths += [f"data/ic-support/profiles/memory-geometry/stm32f103{base}-{size}k-v0.json"
                  for base, size in (("t4", 16), ("t6", 32), ("t8", 64), ("tb", 128))]
    for rel in (*EVIDENCE_FILES, *low_paths):
        src = ROOT / rel
        dst = destination / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())


class OpenOCDSoftwareQualificationV1Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = get_default_device_catalog()
        cls.registry = OpenOCDSoftwareQualificationRegistry(cls.catalog, ROOT)

    def test_reviewed_cohort_is_exact_and_supported(self):
        expected = (
            "STM32F103C8T6",
            "STM32F103C8T6TR",
            "STM32F103C8T7",
            "STM32F103C8T7TR",
            "STM32F103CBT6",
            "STM32F103CBT6TR",
            "STM32F103CBT7",
            "STM32F103CBT7TR",
            "STM32F103R8T6",
            "STM32F103R8T6TR",
            "STM32F103R8T7",
            "STM32F103R8T7TR",
            "STM32F103RBT6",
            "STM32F103RBT6TR",
            "STM32F103RBT7",
            "STM32F103RBT7TR",
            "STM32F103RCT6",
            "STM32F103RCT6TR",
            "STM32F103RCT7",
            "STM32F103RCT7TR",
            "STM32F103RCY6TR",
            "STM32F103RDT6",
            "STM32F103RDT6TR",
            "STM32F103RDY6TR",
            "STM32F103RET6",
            "STM32F103RET6TR",
            "STM32F103RET7",
            "STM32F103REY6TR",
            "STM32F103V8T6",
            "STM32F103V8T6TR",
            "STM32F103VBT6",
            "STM32F103VBT6TR",
            "STM32F103VBT7",
            "STM32F103VBT7TR",
            "STM32F103VCH6",
            "STM32F103VCT6",
            "STM32F103VCT6TR",
            "STM32F103VDH6",
            "STM32F103VDH6TR",
            "STM32F103VDT6",
            "STM32F103VDT6TR",
            "STM32F103VDT7",
            "STM32F103VDT7TR",
            "STM32F103VEH6",
            "STM32F103VEH6TR",
            "STM32F103VEH7",
            "STM32F103VET6",
            "STM32F103VET6TR",
            "STM32F103VET7",
            "STM32F103VET7TR",
            "STM32F103ZCH6",
            "STM32F103ZCT6",
            "STM32F103ZCT6TR",
            "STM32F103ZCT7",
            "STM32F103ZCT7TR",
            "STM32F103ZDH6",
            "STM32F103ZDH6TR",
            "STM32F103ZDT6",
            "STM32F103ZEH6",
            "STM32F103ZEH6TR",
            "STM32F103ZEH7",
            "STM32F103ZEH7TR",
            "STM32F103ZET6",
            "STM32F103ZET6TR",
            "STM32F103ZET7",
        )
        extra = (
            "STM32F103CBU6",
            "STM32F103CBU6TR",
            "STM32F103R8H6",
            "STM32F103R8H6TR",
            "STM32F103R8H7",
            "STM32F103RBH6",
            "STM32F103RBH6TR",
            "STM32F103RBH7",
            "STM32F103V8H6",
            "STM32F103V8H6TR",
            "STM32F103VBH6",
            "STM32F103VBH7",
        )
        f102 = tuple(row.identifier for row in self.catalog.records
                     if row.identifier.startswith("STM32F102"))
        f101 = tuple(row.identifier for row in self.catalog.records
                     if row.identifier.startswith("STM32F101") and row.identifier != "STM32F101RBH6"
                     and row.base_device[10] in "468BCDEFG")
        f100 = tuple(row.identifier for row in self.catalog.records
                     if row.identifier.startswith("STM32F100") and row.identifier != "STM32F100VET6")
        connectivity = tuple(row.identifier for row in self.catalog.records
                             if row.identifier.startswith(("STM32F105", "STM32F107"))
                             and row.identifier not in {"STM32F105RCT6V", "STM32F105RCT6W"})
        vfqfpn = tuple(item["icpn"] for item in json.loads(
            (ROOT / VFQFPN36_QUALIFICATION_REL).read_text())["records"])
        expected = tuple(sorted((*expected, *extra, *LOW_DENSITY_EXACT, *XL_EXACT, *vfqfpn,
                                 *f102, *f101, *f100, *connectivity)))
        self.assertEqual(
            self.registry.supported_exact_icpns("STMicroelectronics"),
            expected,
        )
        for icpn in expected:
            row = self.registry.lookup("STMicroelectronics", icpn)
            self.assertIsNotNone(row)
            self.assertEqual(row["software_state"], "SUPPORTED")
            self.assertEqual(row["operations"], list(REQUIRED_OPERATIONS))

    def test_direct_medium_density_applicability_preserves_exact_geometry(self):
        expected = {
            "STM32F103R8T6": ("STM32F103R8", "stm32f103r8-64k-v0", 64 * 1024, 64),
            "STM32F103RBT6": ("STM32F103RB", "stm32f103rb-128k-v0", 128 * 1024, 128),
            "STM32F103V8T6": ("STM32F103V8", "stm32f103v8-64k-v0", 64 * 1024, 64),
            "STM32F103VBT6": ("STM32F103VB", "stm32f103vb-128k-v0", 128 * 1024, 128),
            "STM32F103C8T7": ("STM32F103C8", "stm32f103c8-64k-v0", 64 * 1024, 64),
            "STM32F103CBT7": ("STM32F103CB", "stm32f103cb-128k-v0", 128 * 1024, 128),
            "STM32F103R8T7": ("STM32F103R8", "stm32f103r8-64k-v0", 64 * 1024, 64),
            "STM32F103RBT7": ("STM32F103RB", "stm32f103rb-128k-v0", 128 * 1024, 128),
            "STM32F103VBT7": ("STM32F103VB", "stm32f103vb-128k-v0", 128 * 1024, 128),
        }
        for icpn, (base, geometry, size, pages) in expected.items():
            with self.subTest(icpn=icpn):
                row = self.registry.lookup("STMicroelectronics", icpn)
                self.assertEqual(row["qualification_basis"]["kind"], "manufacturer_applicability")
                self.assertEqual(row["base_device"], base)
                self.assertEqual(row["programming_profile_id"], "stm32f1-medium-density-flash-v0")
                self.assertEqual(row["memory_geometry_profile_id"], geometry)
                self.assertEqual(row["main_flash_size_bytes"], size)
                self.assertEqual(row["page_count"], pages)

    def test_direct_high_density_applicability_uses_2k_page_geometry(self):
        expected = {
            "STM32F103RCT6": ("STM32F103RC", "stm32f103rc-256k-v0", 262144, 128),
            "STM32F103RCT7": ("STM32F103RC", "stm32f103rc-256k-v0", 262144, 128),
            "STM32F103RDT6": ("STM32F103RD", "stm32f103rd-384k-v0", 393216, 192),
            "STM32F103RET6": ("STM32F103RE", "stm32f103re-512k-v0", 524288, 256),
            "STM32F103RET7": ("STM32F103RE", "stm32f103re-512k-v0", 524288, 256),
            "STM32F103VCT6": ("STM32F103VC", "stm32f103vc-256k-v0", 262144, 128),
            "STM32F103VDT6": ("STM32F103VD", "stm32f103vd-384k-v0", 393216, 192),
            "STM32F103VDT7": ("STM32F103VD", "stm32f103vd-384k-v0", 393216, 192),
            "STM32F103VET6": ("STM32F103VE", "stm32f103ve-512k-v0", 524288, 256),
            "STM32F103VET7": ("STM32F103VE", "stm32f103ve-512k-v0", 524288, 256),
            "STM32F103ZCT6": ("STM32F103ZC", "stm32f103zc-256k-v0", 262144, 128),
            "STM32F103ZCT7": ("STM32F103ZC", "stm32f103zc-256k-v0", 262144, 128),
            "STM32F103ZDT6": ("STM32F103ZD", "stm32f103zd-384k-v0", 393216, 192),
            "STM32F103ZET6": ("STM32F103ZE", "stm32f103ze-512k-v0", 524288, 256),
            "STM32F103ZET7": ("STM32F103ZE", "stm32f103ze-512k-v0", 524288, 256),
            "STM32F103RCY6TR": ("STM32F103RC", "stm32f103rc-256k-v0", 262144, 128),
            "STM32F103RDY6TR": ("STM32F103RD", "stm32f103rd-384k-v0", 393216, 192),
            "STM32F103REY6TR": ("STM32F103RE", "stm32f103re-512k-v0", 524288, 256),
            "STM32F103VCH6": ("STM32F103VC", "stm32f103vc-256k-v0", 262144, 128),
            "STM32F103VDH6": ("STM32F103VD", "stm32f103vd-384k-v0", 393216, 192),
            "STM32F103VDH6TR": ("STM32F103VD", "stm32f103vd-384k-v0", 393216, 192),
            "STM32F103VEH6": ("STM32F103VE", "stm32f103ve-512k-v0", 524288, 256),
            "STM32F103VEH6TR": ("STM32F103VE", "stm32f103ve-512k-v0", 524288, 256),
            "STM32F103VEH7": ("STM32F103VE", "stm32f103ve-512k-v0", 524288, 256),
            "STM32F103ZCH6": ("STM32F103ZC", "stm32f103zc-256k-v0", 262144, 128),
            "STM32F103ZDH6": ("STM32F103ZD", "stm32f103zd-384k-v0", 393216, 192),
            "STM32F103ZDH6TR": ("STM32F103ZD", "stm32f103zd-384k-v0", 393216, 192),
            "STM32F103ZEH6": ("STM32F103ZE", "stm32f103ze-512k-v0", 524288, 256),
            "STM32F103ZEH6TR": ("STM32F103ZE", "stm32f103ze-512k-v0", 524288, 256),
            "STM32F103ZEH7": ("STM32F103ZE", "stm32f103ze-512k-v0", 524288, 256),
            "STM32F103ZEH7TR": ("STM32F103ZE", "stm32f103ze-512k-v0", 524288, 256),
        }
        for icpn, (base, geometry, size, pages) in expected.items():
            with self.subTest(icpn=icpn):
                row = self.registry.lookup("STMicroelectronics", icpn)
                self.assertEqual(row["qualification_basis"]["kind"], "manufacturer_applicability")
                self.assertEqual(row["base_device"], base)
                self.assertEqual(row["programming_profile_id"], "stm32f1-high-density-flash-v0")
                self.assertEqual(row["memory_geometry_profile_id"], geometry)
                self.assertEqual(row["main_flash_size_bytes"], size)
                self.assertEqual(row["page_count"], pages)
                projected = self.registry.describe("STMicroelectronics", icpn)
                self.assertEqual(
                    projected["programming"]["flash_geometry"]["erase_unit_bytes"],
                    2048,
                )
                self.assertEqual(
                    projected["programming"]["flash_geometry"]["program_unit_bytes"],
                    2,
                )

    def test_tape_and_reel_variants_inherit_only_from_reviewed_reference(self):
        pairs = (
            ("STM32F103C8T6TR", "STM32F103C8T6"),
            ("STM32F103CBT6TR", "STM32F103CBT6"),
            ("STM32F103R8T6TR", "STM32F103R8T6"),
            ("STM32F103RBT6TR", "STM32F103RBT6"),
            ("STM32F103V8T6TR", "STM32F103V8T6"),
            ("STM32F103VBT6TR", "STM32F103VBT6"),
            ("STM32F103C8T7TR", "STM32F103C8T7"),
            ("STM32F103CBT7TR", "STM32F103CBT7"),
            ("STM32F103R8T7TR", "STM32F103R8T7"),
            ("STM32F103RBT7TR", "STM32F103RBT7"),
            ("STM32F103VBT7TR", "STM32F103VBT7"),
            ("STM32F103RCT6TR", "STM32F103RCT6"),
            ("STM32F103RCT7TR", "STM32F103RCT7"),
            ("STM32F103RDT6TR", "STM32F103RDT6"),
            ("STM32F103RET6TR", "STM32F103RET6"),
            ("STM32F103VCT6TR", "STM32F103VCT6"),
            ("STM32F103VDT6TR", "STM32F103VDT6"),
            ("STM32F103VDT7TR", "STM32F103VDT7"),
            ("STM32F103VET6TR", "STM32F103VET6"),
            ("STM32F103VET7TR", "STM32F103VET7"),
            ("STM32F103ZCT6TR", "STM32F103ZCT6"),
            ("STM32F103ZCT7TR", "STM32F103ZCT7"),
            ("STM32F103ZET6TR", "STM32F103ZET6"),
        )
        for variant_icpn, source_icpn in pairs:
            with self.subTest(icpn=variant_icpn):
                variant = self.registry.lookup("STMicroelectronics", variant_icpn)
                source = self.registry.lookup("STMicroelectronics", source_icpn)
                self.assertEqual(variant["qualification_basis"]["kind"], "ordering_equivalence")
                self.assertEqual(
                    variant["qualification_basis"]["equivalent_to_icpn"],
                    source_icpn,
                )
                for field in (
                    "base_device",
                    "programming_profile_id",
                    "memory_geometry_profile_id",
                    "main_flash_size_bytes",
                    "page_count",
                    "operations",
                ):
                    self.assertEqual(variant[field], source[field])

    def test_same_base_or_cfg_without_exact_review_does_not_grant_supported(self):
        # Unreviewed VFQFPN36 exact ICPN remains L1 despite a shared medium-density driver.
        self.assertEqual(
            self.registry.state_for("STMicroelectronics", "STM32F103TBU7TR"),
            "UNKNOWN",
        )
        # A syntactically plausible but non-admitted exact order code is never synthesized.
        self.assertEqual(
            self.registry.state_for("STMicroelectronics", "STM32F103V8T7"),
            "UNKNOWN",
        )
        # A plausible XL order code outside the exact 20 remains UNKNOWN.
        self.assertEqual(
            self.registry.state_for("STMicroelectronics", "STM32F103RFT7"),
            "UNKNOWN",
        )
        # Ordering syntax must not synthesize exact commercial identities.
        self.assertEqual(
            self.registry.state_for("STMicroelectronics", "STM32F103RDT7"),
            "UNKNOWN",
        )
        # Missing commercial Z-pin ordering codes remain UNKNOWN; grammar must not synthesize them.
        self.assertEqual(
            self.registry.state_for("STMicroelectronics", "STM32F103ZDT7"),
            "UNKNOWN",
        )
        self.assertEqual(
            self.registry.state_for("STMicroelectronics", "STM32F103ZET7TR"),
            "UNKNOWN",
        )
        self.assertEqual(
            self.registry.state_for("STMicroelectronics", "STM32F103RET7TR"),
            "UNKNOWN",
        )
        self.assertEqual(
            self.registry.state_for("STMicroelectronics", "STM32F407VGT6"),
            "UNKNOWN",
        )
        self.assertIsNone(self.registry.lookup("STMicroelectronics", "STM32F103TBU7TR"))
        self.assertIsNone(self.registry.lookup("STMicroelectronics", "STM32F103V8T7"))

    def test_projection_separates_supported_from_unreviewed_mapping(self):
        for icpn, expected_size, expected_pages in (
            ("STM32F103C8T6", 64 * 1024, 64),
            ("STM32F103CBT6", 128 * 1024, 128),
            ("STM32F103R8T6", 64 * 1024, 64),
            ("STM32F103RBT6", 128 * 1024, 128),
            ("STM32F103V8T6", 64 * 1024, 64),
            ("STM32F103VBT6", 128 * 1024, 128),
            ("STM32F103R8T6TR", 64 * 1024, 64),
            ("STM32F103VBT6TR", 128 * 1024, 128),
            ("STM32F103C8T7", 64 * 1024, 64),
            ("STM32F103RBT7", 128 * 1024, 128),
            ("STM32F103VBT7TR", 128 * 1024, 128),
            ("STM32F103RCT6", 256 * 1024, 128),
            ("STM32F103RDT6TR", 384 * 1024, 192),
            ("STM32F103RET7", 512 * 1024, 256),
            ("STM32F103VCT6", 256 * 1024, 128),
            ("STM32F103VDT7TR", 384 * 1024, 192),
            ("STM32F103VET7", 512 * 1024, 256),
            ("STM32F103ZCT7TR", 256 * 1024, 128),
            ("STM32F103ZDT6", 384 * 1024, 192),
            ("STM32F103ZET7", 512 * 1024, 256),
            ("STM32F103RCY6TR", 256 * 1024, 128),
            ("STM32F103VDH6TR", 384 * 1024, 192),
            ("STM32F103ZEH7TR", 512 * 1024, 256),
        ):
            with self.subTest(icpn=icpn):
                item = self.registry.describe("STMicroelectronics", icpn)
                self.assertEqual(item["software_state"], "SUPPORTED")
                self.assertTrue(item["reviewed"])
                self.assertEqual(item["provider"]["provider_id"], "plasma-openocd")
                self.assertEqual(item["provider"]["version"], "0.12.0+dev")
                self.assertEqual(item["provider"]["flash_driver"], "stm32f1x")
                self.assertEqual(item["operations"]["probe"]["state"], "SUPPORTED")
                self.assertEqual(item["operations"]["verify"]["state"], "SUPPORTED")
                self.assertEqual(
                    item["programming"]["electrical"]["vdd_programming_v"],
                    {"min": 2.0, "max": 3.6},
                )
                self.assertFalse(
                    item["programming"]["electrical"]["external_vpp_required"]
                )
                self.assertEqual(
                    item["programming"]["flash_geometry"]["main_flash_size_bytes"],
                    expected_size,
                )
                self.assertEqual(
                    item["programming"]["flash_geometry"]["page_count"],
                    expected_pages,
                )

        unreviewed = self.registry.describe("STMicroelectronics", "STM32F103TBU7TR")
        self.assertEqual(unreviewed["software_state"], "UNKNOWN")
        self.assertFalse(unreviewed["reviewed"])
        self.assertIsNone(unreviewed["provider"])
        self.assertEqual(unreviewed["operations"], {})
        self.assertIsNone(unreviewed["programming"])
        self.assertEqual(unreviewed["selector_visibility_rule"], "CATALOG_LEVEL_2_PROGRAMMABLE")
        self.assertFalse(unreviewed["job_batch_execution_changed"])
        self.assertFalse(unreviewed["hardware_runtime_ready"])
        self.assertFalse(unreviewed["physical_programming_qualified"])

    def test_operation_qualification_is_source_bounded(self):
        opq = self.registry.operation_qualification
        self.assertEqual(set(opq), set(REQUIRED_OPERATIONS))
        for operation in REQUIRED_OPERATIONS:
            self.assertEqual(opq[operation]["state"], "SUPPORTED")
            self.assertTrue(opq[operation]["openocd_basis"])
            self.assertTrue(opq[operation]["manufacturer_basis"])

        self.assertFalse(self.registry.acceptance_boundary["job_batch_execution_changed"])
        self.assertFalse(self.registry.acceptance_boundary["installed_runtime_attested"])
        self.assertFalse(self.registry.acceptance_boundary["hardware_runtime_ready"])
        self.assertFalse(self.registry.acceptance_boundary["physical_programming_qualified"])

    def test_default_registry_is_available_in_full_source_tree(self):
        registry = get_default_openocd_software_qualification_registry()
        self.assertIsNotNone(registry)
        self.assertEqual(registry.summary["supported_exact_icpns"], 274)
        self.assertEqual(registry.summary["reviewed_exact_icpns"], 274)
        self.assertEqual(
            registry.summary["unreviewed_default_unknown_exact_icpns"],
            registry.summary["catalog_exact_icpns"] - 274,
        )
        self.assertEqual(
            registry.summary["qualification_id"],
            "adr0002-phase2-openocd-012-stm32f103-vfqfpn36-10-v1",
        )
        self.assertEqual(
            registry.summary["selector_visibility_rule"],
            "CATALOG_LEVEL_2_PROGRAMMABLE",
        )
        self.assertEqual(len(registry.reviewed_exact_keys), 274)

    def test_vfqfpn36_exact_packet_geometry_and_fail_closed_mutations(self):
        packet = json.loads((ROOT / VFQFPN36_QUALIFICATION_REL).read_text())
        exact = {r["icpn"] for r in packet["records"]}
        self.assertEqual(len(exact), 10)
        self.assertEqual(len([r for r in self.catalog.records
                              if r.identifier in exact and r.package == "VFQFPN"]), 10)
        for raw in packet["records"]:
            q = self.registry.describe("STMicroelectronics", raw["icpn"])
            self.assertEqual(q["software_state"], "SUPPORTED")
            self.assertEqual(q["programming"]["flash_geometry"]["main_flash_size_bytes"],
                             raw["main_flash_size_bytes"])
            self.assertEqual(q["programming"]["flash_geometry"]["page_count"],
                             raw["page_count"])
            self.assertEqual(set(q["operations"]), set(REQUIRED_OPERATIONS))
            self.assertFalse(q["physical_programming_qualified"])
        for mutate in (
            lambda p: p["package_route"]["pins"].update({"PA13/SWDIO": 24}),
            lambda p: p["records"][0].update(device_id="0x410"),
            lambda p: p["records"][0].update(main_flash_size_bytes=32768),
            lambda p: p["records"][4].update(packing_equivalent_to="STM32F103T8U7"),
            lambda p: p["records"].append({"icpn": "STM32F103TBU7TR"}),
            lambda p: p["source_locks"][0].update(git_blob_sha1="0" * 40),
            lambda p: p["raw_flash_capacity_policy"].update(fallback_is_qualification_authority=True),
        ):
            with self.subTest(mutate=mutate), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                copy_evidence_tree(root)
                changed = json.loads(json.dumps(packet))
                mutate(changed)
                (root / VFQFPN36_QUALIFICATION_REL).write_text(json.dumps(changed))
                with self.assertRaises(DeviceCatalogIntegrityError):
                    OpenOCDSoftwareQualificationRegistry(self.catalog, root)

    def test_f102_exact_e_p_v_r_and_source_lock_fail_closed(self):
        evidence = json.loads((ROOT / F102_QUALIFICATION_REL).read_text())
        exact = {row["icpn"] for row in evidence["records"]}
        self.assertEqual(len(exact), 13)
        self.assertEqual(exact, {row.identifier for row in self.catalog.records
                                 if row.identifier.startswith("STM32F102")})
        for row in evidence["records"]:
            with self.subTest(icpn=row["icpn"]):
                q = self.registry.describe("STMicroelectronics", row["icpn"])
                self.assertEqual(q["software_state"], "SUPPORTED")
                self.assertEqual(q["programming"]["flash_geometry"]["main_flash_size_bytes"],
                                 row["flash_size_bytes"])
                self.assertEqual(q["programming"]["flash_geometry"]["erase_unit_bytes"], 1024)
                self.assertTrue(all(q["operations"][op]["state"] == "SUPPORTED"
                                    for op in REQUIRED_OPERATIONS))
                self.assertIn("FULL_BANK_ERASE", q["programming"]["blocked_operations"])
                self.assertFalse(q["installed_runtime_attested"])
                self.assertFalse(q["physical_programming_qualified"])
        for group in self.registry._f102_groups.values():
            self.assertEqual(group["series"], "STM32F102")
            self.assertNotIn("stm32f103", json.dumps(group["manufacturer_evidence"]).lower())
            self.assertTrue(all("F102" in " ".join(item["manufacturer_basis"])
                                for item in group["operation_qualification"].values()))
        self.assertEqual(self.registry.state_for("STMicroelectronics", "STM32F101RBH6"),
                         "UNKNOWN")
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            copy_evidence_tree(root)
            path = root / F102_QUALIFICATION_REL
            for mutate in (
                lambda x: x["authorities"]["ordering"].update(git_blob_sha1="0" * 40),
                lambda x: x["records"][0].update(flash_size_bytes=32768),
                lambda x: x["silicon"]["low"].update(device_id="0x410"),
                lambda x: x["package_routes"]["LQFP48"]["swclk"].update(pin=0),
                lambda x: x["records"].pop(),
            ):
                candidate = json.loads((ROOT / F102_QUALIFICATION_REL).read_text())
                mutate(candidate)
                path.write_text(json.dumps(candidate))
                with self.assertRaises(DeviceCatalogIntegrityError):
                    OpenOCDSoftwareQualificationRegistry(self.catalog, root)

    def test_f101_low_medium_exact_e_p_v_r_and_fail_closed(self):
        evidence = json.loads((ROOT / F101_QUALIFICATION_REL).read_text())
        exact = {row["icpn"] for row in evidence["records"]}
        self.assertEqual(len(exact), 30)
        self.assertNotIn("STM32F101RBH6", exact)
        for row in evidence["records"]:
            with self.subTest(icpn=row["icpn"]):
                q = self.registry.describe("STMicroelectronics", row["icpn"])
                self.assertEqual(q["software_state"], "SUPPORTED")
                self.assertEqual(q["programming"]["flash_geometry"]["main_flash_size_bytes"],
                                 row["flash_size_bytes"])
                self.assertEqual(q["programming"]["flash_geometry"]["erase_unit_bytes"], 1024)
                self.assertTrue(all(q["operations"][op]["state"] == "SUPPORTED"
                                    for op in REQUIRED_OPERATIONS))
                self.assertIn("FULL_BANK_ERASE", q["programming"]["blocked_operations"])
                self.assertFalse(q["installed_runtime_attested"])
                self.assertFalse(q["physical_programming_qualified"])
        self.assertEqual(self.registry.state_for("STMicroelectronics", "STM32F101RBH6"),
                         "UNKNOWN")
        for group in self.registry._f101_groups.values():
            self.assertEqual(group["series"], "STM32F101")
            self.assertTrue(all("F101" in " ".join(item["manufacturer_basis"])
                                for item in group["operation_qualification"].values()))
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            copy_evidence_tree(root)
            path = root / F101_QUALIFICATION_REL
            for mutate in (
                lambda x: x["authorities"]["ordering"].update(git_blob_sha1="0" * 40),
                lambda x: x["records"][0].update(flash_size_bytes=32768),
                lambda x: x["silicon"]["low"].update(device_id="0x410"),
                lambda x: x["package_routes"]["UFQFPN36"]["swclk"].update(pin=0),
                lambda x: x["records"].pop(),
            ):
                candidate = json.loads((ROOT / F101_QUALIFICATION_REL).read_text())
                mutate(candidate)
                path.write_text(json.dumps(candidate))
                with self.assertRaises(DeviceCatalogIntegrityError):
                    OpenOCDSoftwareQualificationRegistry(self.catalog, root)

    def test_f101_high_xl_exact_geometry_and_source_lock(self):
        evidence = json.loads((ROOT / F101_HIGH_XL_QUALIFICATION_REL).read_text())
        self.assertEqual(len(evidence["records"]), 24)
        self.assertEqual(sum(r["density_class"] == "high" for r in evidence["records"]), 15)
        for row in evidence["records"]:
            with self.subTest(icpn=row["icpn"]):
                q = self.registry.describe("STMicroelectronics", row["icpn"])
                self.assertEqual(q["software_state"], "SUPPORTED")
                geom = q["programming"]["flash_geometry"]
                self.assertEqual(geom["main_flash_size_bytes"], row["flash_size_bytes"])
                self.assertEqual(geom["erase_unit_bytes"], 2048)
                self.assertEqual(geom["program_unit_bytes"], 2)
                self.assertEqual(geom["page_count"], row["page_count"])
                self.assertTrue(all(q["operations"][op]["state"] == "SUPPORTED"
                                    for op in REQUIRED_OPERATIONS))
                self.assertIn("MASS_ERASE", q["programming"]["blocked_operations"])
                self.assertIn("FULL_BANK_ERASE", q["programming"]["blocked_operations"])
                self.assertFalse(q["physical_programming_qualified"])
        self.assertEqual(self.registry.state_for("STMicroelectronics", "STM32F101RBH6"),
                         "UNKNOWN")
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            copy_evidence_tree(root)
            path = root / F101_HIGH_XL_QUALIFICATION_REL
            for mutate in (
                lambda x: x["authorities"]["xl_profile"].update(git_blob_sha1="0" * 40),
                lambda x: x["records"][0].update(flash_size_bytes=0),
                lambda x: x["package_routes"]["LQFP144"]["swclk"].update(pin=0),
                lambda x: x["records"].pop(),
            ):
                candidate = json.loads((ROOT / F101_HIGH_XL_QUALIFICATION_REL).read_text())
                mutate(candidate)
                path.write_text(json.dumps(candidate))
                with self.assertRaises(DeviceCatalogIntegrityError):
                    OpenOCDSoftwareQualificationRegistry(self.catalog, root)

    def test_f100_value_line_exact_geometry_routes_and_source_lock(self):
        evidence = json.loads((ROOT / F100_QUALIFICATION_REL).read_text())
        exact = {row["icpn"] for row in evidence["records"]}
        self.assertEqual(len(exact), 60)
        self.assertEqual(exact, {row.identifier for row in self.catalog.records
                                 if row.identifier.startswith("STM32F100") and row.identifier != "STM32F100VET6"})
        self.assertEqual(self.registry.state_for("STMicroelectronics", "STM32F100VET6"), "UNKNOWN")
        self.assertEqual(set(evidence["package_routes"]),
                         {"LQFP48", "LQFP64", "LQFP100", "LQFP144", "TFBGA64"})
        self.assertEqual(evidence["package_routes"]["TFBGA64"]["swdio"]["pin"], "A8")
        self.assertEqual(evidence["package_routes"]["TFBGA64"]["swclk"]["pin"], "A7")
        for row in evidence["records"]:
            with self.subTest(icpn=row["icpn"]):
                q = self.registry.describe("STMicroelectronics", row["icpn"])
                self.assertEqual(q["software_state"], "SUPPORTED")
                geom = q["programming"]["flash_geometry"]
                self.assertEqual(geom["main_flash_size_bytes"], row["flash_size_bytes"])
                self.assertEqual(geom["page_count"], row["page_count"])
                self.assertEqual(geom["erase_unit_bytes"],
                                 1024 if row["density_class"] == "low_medium" else 2048)
                self.assertEqual(geom["program_unit_bytes"], 2)
                self.assertTrue(all(q["operations"][op]["state"] == "SUPPORTED"
                                    for op in REQUIRED_OPERATIONS))
                self.assertIn("MASS_ERASE", q["programming"]["blocked_operations"])
                self.assertIn("FULL_BANK_ERASE", q["programming"]["blocked_operations"])
                self.assertFalse(q["physical_programming_qualified"])
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            copy_evidence_tree(root)
            path = root / F100_QUALIFICATION_REL
            for mutate in (
                lambda x: x["authorities"]["ordering"].update(git_blob_sha1="0" * 40),
                lambda x: x["records"][0].update(flash_size_bytes=0),
                lambda x: x["silicon"]["high"].update(device_id="0x414"),
                lambda x: x["package_routes"]["TFBGA64"]["swdio"].update(pin="A7"),
                lambda x: x["records"].pop(),
            ):
                candidate = json.loads((ROOT / F100_QUALIFICATION_REL).read_text())
                mutate(candidate)
                path.write_text(json.dumps(candidate))
                with self.assertRaises(DeviceCatalogIntegrityError):
                    OpenOCDSoftwareQualificationRegistry(self.catalog, root)

    def test_connectivity_exact_geometry_routes_and_source_lock(self):
        evidence = json.loads((ROOT / CONNECTIVITY_QUALIFICATION_REL).read_text())
        exact = {row["icpn"] for row in evidence["records"]}
        excluded = {"STM32F105RCT6V", "STM32F105RCT6W"}
        self.assertEqual(len(exact), 28)
        self.assertEqual(exact | excluded,
                         {row.identifier for row in self.catalog.records
                          if row.identifier.startswith(("STM32F105", "STM32F107"))})
        self.assertEqual(set(evidence["package_routes"]),
                         {"LQFP64", "LQFP100", "LFBGA100"})
        for icpn in excluded:
            self.assertEqual(self.registry.state_for("STMicroelectronics", icpn), "UNKNOWN")
        for row in evidence["records"]:
            with self.subTest(icpn=row["icpn"]):
                q = self.registry.describe("STMicroelectronics", row["icpn"])
                self.assertEqual(q["software_state"], "SUPPORTED")
                self.assertEqual(q["programming"]["flash_geometry"]["main_flash_size_bytes"],
                                 row["flash_size_bytes"])
                self.assertEqual(q["programming"]["flash_geometry"]["page_count"],
                                 row["page_count"])
                self.assertEqual(q["programming"]["flash_geometry"]["erase_unit_bytes"], 2048)
                self.assertEqual(q["programming"]["flash_geometry"]["program_unit_bytes"], 2)
                self.assertIn("MASS_ERASE", q["programming"]["blocked_operations"])
                self.assertIn("FULL_BANK_ERASE", q["programming"]["blocked_operations"])
                self.assertTrue(all(q["operations"][op]["state"] == "SUPPORTED"
                                    for op in REQUIRED_OPERATIONS))
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            copy_evidence_tree(root)
            path = root / CONNECTIVITY_QUALIFICATION_REL
            for mutate in (
                lambda x: x["authorities"]["programming_profile"].update(git_blob_sha1="0" * 40),
                lambda x: x["records"][0].update(flash_size_bytes=0),
                lambda x: x["silicon"].update(device_id="0x414"),
                lambda x: x["package_routes"]["LFBGA100"]["swdio"].update(pin="A9"),
                lambda x: x["records"].pop(),
            ):
                candidate = json.loads((ROOT / CONNECTIVITY_QUALIFICATION_REL).read_text())
                mutate(candidate)
                path.write_text(json.dumps(candidate))
                with self.assertRaises(DeviceCatalogIntegrityError):
                    OpenOCDSoftwareQualificationRegistry(self.catalog, root)

    def test_new_exact_non_lqfp_medium_cohort_is_bounded(self):
        expected = {
            "STM32F103CBU6": ("stm32f103cb-128k-v0", 131072, 128),
            "STM32F103CBU6TR": ("stm32f103cb-128k-v0", 131072, 128),
            "STM32F103R8H6": ("stm32f103r8-64k-v0", 65536, 64),
            "STM32F103R8H6TR": ("stm32f103r8-64k-v0", 65536, 64),
            "STM32F103R8H7": ("stm32f103r8-64k-v0", 65536, 64),
            "STM32F103RBH6": ("stm32f103rb-128k-v0", 131072, 128),
            "STM32F103RBH6TR": ("stm32f103rb-128k-v0", 131072, 128),
            "STM32F103RBH7": ("stm32f103rb-128k-v0", 131072, 128),
            "STM32F103V8H6": ("stm32f103v8-64k-v0", 65536, 64),
            "STM32F103V8H6TR": ("stm32f103v8-64k-v0", 65536, 64),
            "STM32F103VBH6": ("stm32f103vb-128k-v0", 131072, 128),
            "STM32F103VBH7": ("stm32f103vb-128k-v0", 131072, 128),
        }
        for icpn, (geom, size, pages) in expected.items():
            with self.subTest(icpn=icpn):
                row = self.registry.describe("STMicroelectronics", icpn)
                self.assertEqual(row["software_state"], "SUPPORTED")
                self.assertTrue(row["reviewed"])
                self.assertEqual(row["programming"]["memory_geometry_profile_id"], geom)
                self.assertEqual(row["programming"]["flash_geometry"]["main_flash_size_bytes"], size)
                self.assertEqual(row["programming"]["flash_geometry"]["page_count"], pages)
                self.assertEqual(set(row["operations"]), set(REQUIRED_OPERATIONS))
                self.assertFalse(row["installed_runtime_attested"])
                self.assertFalse(row["physical_programming_qualified"])

        excluded = ("STM32F103RBH6R", "STM32F103RBH6RTR")
        for icpn in excluded:
            with self.subTest(excluded=icpn):
                result = self.registry.describe("STMicroelectronics", icpn)
                self.assertEqual(result["software_state"], "UNKNOWN")
                self.assertFalse(result["reviewed"])
                self.assertIsNone(result["programming"])
                self.assertEqual(result["operations"], {})

    def test_current_provider_is_the_unified_engine_rebinding_the_historical_lock(self):
        self.assertEqual(self.registry.provider["provider_id"], "plasma-openocd")
        self.assertEqual(self.registry.provider["source_commit"],
                         "5088db4c9154ca833c6d558381074b33672e127a")
        self.assertEqual(self.registry.provider["runtime_id"], "0.12.0+dev-5088db4c9154")
        self.assertEqual(self.registry.historical_source_lock_id,
                         "openocd-0.12.0-stm32f1-source-lock-v1")
        self.assertEqual(self.registry.historical_provider["version"], "0.12.0")
        self.assertEqual(self.registry.summary["provider_version"], "0.12.0+dev")
        self.assertFalse((ROOT / "release/openocd-engine-build.json").exists())

    def test_unified_rebind_fails_closed(self):
        import json
        rel = "release/openocd-qualification/plasma-openocd-5088db4c9154-stm32f1-source-lock-v2.json"
        cases = (
            (lambda d: d["provider"].update(source_commit="0" * 40), "Unified provider identity drift"),
            (lambda d: d["rebinds"].update(source_lock_id="other"), "re-bind exactly"),
            (lambda d: d["files"]["flash_framework"].update(v1_git_blob_sha1="0" * 40),
             "delta review missing: flash_framework"),
            (lambda d: d["files"]["flash_driver"].update(v1_contract_holds=False),
             "delta review missing: flash_driver"),
            (lambda d: d["non_claims"].update(physical_programming_qualified=True),
             "must not claim hardware"),
        )
        for mutate, message in cases:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                copy_evidence_tree(root)
                data = json.loads((root / rel).read_text())
                mutate(data)
                (root / rel).write_text(json.dumps(data))
                with self.assertRaisesRegex(DeviceCatalogIntegrityError, message):
                    OpenOCDSoftwareQualificationRegistry(self.catalog, root)

    def test_xl_target_config_source_lock_fails_closed(self):
        self.assertIsNotNone(ROOT)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            copy_evidence_tree(root)
            cfg = root / "data/ic-support/target/plasma_stm32f103xl.cfg"
            cfg.write_bytes(cfg.read_bytes() + b"# drift\n")
            with self.assertRaisesRegex(DeviceCatalogIntegrityError,
                                        "XL target configuration source lock drift"):
                OpenOCDSoftwareQualificationRegistry(self.catalog, root)

    def test_non_lqfp_applicability_integrity_fails_closed(self):
        self.assertIsNotNone(ROOT)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            copy_evidence_tree(root)
            rel = "release/openocd-qualification/stm32f103-medium-nonlqfp-exact-12-applicability-v1.json"
            file = root / rel
            file.write_bytes(file.read_bytes() + b"\n")
            with self.assertRaisesRegex(DeviceCatalogIntegrityError, "source/applicability blob drift"):
                OpenOCDSoftwareQualificationRegistry(self.catalog, root)

    def test_non_lqfp_v9_total_must_match(self):
        import json
        self.assertIsNotNone(ROOT)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            copy_evidence_tree(root)
            rel = "release/openocd-qualification/openocd-0.12.0-stm32f103-v9.json"
            file = root / rel
            content = json.loads(file.read_text())
            content["supported_exact_icpn_count"] = 89
            file.write_text(json.dumps(content))
            with self.assertRaisesRegex(DeviceCatalogIntegrityError, "v9 admission manifest drift"):
                OpenOCDSoftwareQualificationRegistry(self.catalog, root)

    def test_local_evidence_blob_drift_fails_closed(self):
        self.assertIsNotNone(ROOT)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            copy_evidence_tree(root)
            drift = root / "data/ic-support/profiles/programming/stm32f1-medium-density-flash-v0.json"
            drift.write_bytes(drift.read_bytes() + b"\n")
            with self.assertRaisesRegex(DeviceCatalogIntegrityError, "local evidence blob drift"):
                OpenOCDSoftwareQualificationRegistry(self.catalog, root)

    def test_high_density_local_evidence_blob_drift_fails_closed(self):
        self.assertIsNotNone(ROOT)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            copy_evidence_tree(root)
            drift = root / "data/ic-support/profiles/programming/stm32f1-high-density-flash-v0.json"
            drift.write_bytes(drift.read_bytes() + b"\n")
            with self.assertRaisesRegex(
                DeviceCatalogIntegrityError,
                "high-density local evidence blob drift",
            ):
                OpenOCDSoftwareQualificationRegistry(self.catalog, root)

    def test_high_density_applicability_artifact_drift_fails_closed(self):
        self.assertIsNotNone(ROOT)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            copy_evidence_tree(root)
            drift = (
                root
                / "release/openocd-qualification/stm32f103-high-density-rvz-package-t6-t7-applicability-v4.json"
            )
            drift.write_bytes(drift.read_bytes() + b"\n")
            with self.assertRaisesRegex(
                DeviceCatalogIntegrityError,
                "high-density qualification authority artifact drift",
            ):
                OpenOCDSoftwareQualificationRegistry(self.catalog, root)

    def test_applicability_authority_artifact_drift_fails_closed(self):
        self.assertIsNotNone(ROOT)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            copy_evidence_tree(root)
            drift = (
                root
                / "release/openocd-qualification/stm32f103-medium-density-lqfp-t6-t7-applicability-v2.json"
            )
            drift.write_bytes(drift.read_bytes() + b"\n")
            with self.assertRaisesRegex(
                DeviceCatalogIntegrityError,
                "qualification authority artifact drift",
            ):
                OpenOCDSoftwareQualificationRegistry(self.catalog, root)

    def test_manufacturer_applicability_source_drift_fails_closed(self):
        self.assertIsNotNone(ROOT)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            copy_evidence_tree(root)
            drift = root / "data/device-catalog/research/stm32f1-ordering-authority-v2.4.json"
            drift.write_bytes(drift.read_bytes() + b"\n")
            with self.assertRaisesRegex(
                DeviceCatalogIntegrityError,
                "applicability source blob drift",
            ):
                OpenOCDSoftwareQualificationRegistry(self.catalog, root)


if __name__ == "__main__":
    unittest.main()
