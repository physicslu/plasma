"""NXP KL25 pinned OpenOCD L1->L2 review adapter (CANDIDATE ONLY).

The immutable record is evidence of *missing* required qualification, not a
software support claim. It never executes OpenOCD and cannot produce SUPPORTED.
The vendor-neutral ProgrammingQualificationRegistry remains Catalog authority.
"""
from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from plasma_web.device_catalog import (
    DeviceCatalog, DeviceCatalogIntegrityError, get_default_device_catalog,
)
from catalog.qualification.data_qualification import locked_bytes, locked_json
from plasma_web.runtime_evidence_root import default_runtime_evidence_root, source_files_available

ICPN = "MKL25Z128VLK4"
VENDOR = "NXP"
# Commit of the reviewed 0.12.0 source evidence (historical research records).
CURRENT = "9ea7f3d647c8ecf6b0f1424002dfc3f4504a162c"
# ADR-0011: the current provider is the Unified engine; this lock binds its
# official KL25 Tcl and chains to the 0.12.0 source review above.
UNIFIED_CFG_LOCK = "release/openocd-qualification/nxp-kl25-unified-target-config-source-lock-v1.json"
ENGINE_INPUTS = "release/plasma-openocd-engine.json"
LEGACY = "56b8d93fbe61a78dc903d770820d6d896b6d8134"
REGISTRY_ID = "adr0002-nxp-kl25-current-openocd-candidate-review-v1"

# Git blob integrity locks were independently recorded by earlier NXP reviews.
# Treat the old executor as a historical negative-control, never as authority
# for the approved provider revision.
BLOBS = {
    "data/device-catalog/research/nxp-kl25-current-source-review-v2.json":
        "92b526ed30b2e159e45f3eff2e3b59fff2f86e72",
    "data/device-catalog/research/nxp-kl25-commercial-icpn.csv":
        "53087e9082445e7948f88e688ecd890b0454d788",
    "data/device-catalog/research/nxp-kl25-openocd-provider-delta-v1.json":
        "25ed0d2335f22021ae06b463dd7dbda0cb4fc25d",
    "data/device-catalog/research/nxp-kl25-fcf-sector-safety-v1.json":
        "c2995d8501d31301cb4c1507be76379b881b8f96",
    "data/ic-support/benchmarks/nxp-kl25/backend-implementation-lock.json":
        "9b87a1a53df7ce9d361927608b72661327ef6310",
    "data/ic-support/benchmarks/nxp-kl25/vendor-neutral-admission-adapter-contract-v1.json":
        "aa8424d05e5ac913dffa5f774befd284a0aa0776",
}
# All research records must be present together or wholly absent in a slim
# installation. The Production Catalog CSV is checked after source availability.
RESEARCH_FILES = tuple(rel for rel in BLOBS if rel not in (
    "data/device-catalog/research/nxp-kl25-commercial-icpn.csv",
)) + (UNIFIED_CFG_LOCK, ENGINE_INPUTS)
BLOCKERS = (
    "CURRENT_OPENOCD_TRANSPORT_DRIVER_SEMANTICS_NOT_REQUALIFIED",
    "EXACT_SILICON_REVISION_FLASH_GEOMETRY_NOT_QUALIFIED",
    "FCF_SECTOR_0X400_0X800_OPERATION_SAFETY_NOT_QUALIFIED",
    "CURRENT_PROVIDER_READ_VERIFY_PROGRAM_ERASE_NOT_QUALIFIED",
)


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise DeviceCatalogIntegrityError("NXP KL25 qualification: " + reason)


def _read_locked(root: Path, rel: str) -> bytes:
    raw = (root / rel).read_bytes()
    blob = hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + bytes((0,)) + raw).hexdigest()
    _require(blob == BLOBS[rel], "evidence Git blob mismatch: " + rel)
    return raw


class NxpKl25QualificationProvider:
    """One exact, reviewed, deliberately INCOMPLETE Provider record."""

    reviewed_exact_keys = ((VENDOR, ICPN),)

    def __init__(self, catalog: DeviceCatalog, root: Path) -> None:
        self._catalog = catalog
        self._root = root
        record = catalog.resolve(VENDOR, ICPN)
        _require(
            record is not None and record.production_admitted
            and record.identity_state == "IDENTIFIED"
            and record.mapping_status == "mapped"
            and record.target_config == "tcl/target/kl25.cfg",
            "canonical exact identity/route drift",
        )
        payload: dict[str, Any] = {}
        for rel in BLOBS:
            if rel.endswith(".json"):
                payload[rel] = json.loads(_read_locked(root, rel))
            else:
                _read_locked(root, rel)

        source_review = payload["data/device-catalog/research/nxp-kl25-current-source-review-v2.json"]
        unified = json.loads((root / UNIFIED_CFG_LOCK).read_text(encoding="utf-8"))
        engine = json.loads((root / ENGINE_INPUTS).read_text(encoding="utf-8")).get("upstream", {})
        delta = payload["data/device-catalog/research/nxp-kl25-openocd-provider-delta-v1.json"]
        fcf = payload["data/device-catalog/research/nxp-kl25-fcf-sector-safety-v1.json"]
        legacy = payload["data/ic-support/benchmarks/nxp-kl25/backend-implementation-lock.json"]
        adapter = payload["data/ic-support/benchmarks/nxp-kl25/vendor-neutral-admission-adapter-contract-v1.json"]

        reviewed_files = source_review.get("source_files", {})
        _require(
            unified.get("source_commit") == engine.get("commit")
            and unified.get("previous_source_review", {}).get("source_commit") == CURRENT
            and all(unified.get("target_configs", {}).get(rel, {}).get("v0_12_0_git_blob_sha1")
                    == reviewed_files.get(rel, {}).get("git_blob")
                    for rel in ("tcl/target/kl25.cfg", "tcl/target/klx.cfg"))
            and unified.get("flash_driver", {}).get("v0_12_0_git_blob_sha1")
            == reviewed_files.get("src/flash/nor/kinetis.c", {}).get("git_blob")
            and unified.get("non_claims", {}).get("catalog_level_promoted") is False,
            "Unified engine KL25 CFG lock does not bind the engine and the reviewed source",
        )
        _require(
            legacy.get("commit") == LEGACY
            and legacy.get("admitted_constraints", {}).get("flash_configuration_field_sector_start") == "0x00000400"
            and legacy.get("admitted_constraints", {}).get("flash_configuration_field_sector_size_bytes") == 1024
            and legacy.get("trust_boundary", {}).get("production_admission") is False,
            "historical backend lock/FCF geometry changed",
        )
        _require(
            adapter.get("target") == {"vendor_id": VENDOR, "icpn": ICPN}
            and adapter.get("legacy_release", {}).get("openocd_commit") == LEGACY
            and adapter.get("gate58", {}).get("qualification_status") == "REJECTED_REVIEW",
            "rejected historical Gate 5.8 was rewritten",
        )
        conclusions = delta.get("conclusions", {})
        _require(
            delta.get("prior_software_prototype_commit") == LEGACY
            and delta.get("current_plasma_openocd_commit") == CURRENT
            and conclusions.get("flash_driver_source_changed") is True
            and conclusions.get("tcl_dependency_changed") is True
            and conclusions.get("source_semantic_equivalence_proven") is False
            and conclusions.get("can_transfer_software_profile_admission") is False
            and conclusions.get("current_provider_exact_operations_qualified") is False
            and delta.get("transport_dependency_delta", {}).get(
                "current_provider_transport_selection_independently_qualified") is False,
            "current provider change was qualified without evidence",
        )
        risk = fcf.get("safety_issue", {})
        outcome = fcf.get("result", {})
        _require(
            fcf.get("historical_prototype_commit") == LEGACY
            and fcf.get("approved_provider_commit") == CURRENT
            and fcf.get("kinetis_c_blobs", {}).get("approved")
            == "7137b4aa078719af31122f8276494f006589e8ab"
            and "0x400,0x800" in risk.get("expected_safe_compiler_restriction", "")
            and outcome.get("current_provider_operation_qualification_certified") is False
            and outcome.get("source_semantic_equivalence_certified") is False
            and outcome.get("all_nxp_phase2_supported_new_from_this_change") == 0,
            "FCF safety audit/qualification limits changed",
        )
        # Pinned upstream source inspection cannot certify a live probe or flash operation.
        _require(
            source_review.get("schema_version") == "1.0.0"
            and source_review.get("audit_id") == "nxp-kl25-current-openocd-source-review-v2"
            and source_review.get("review_boundary") == "SOURCE_ONLY_NO_EXECUTION"
            and source_review.get("exact") == {
                "manufacturer": VENDOR, "icpn": ICPN, "other_kl25_variants_inherited": 0
            },
            "source review exact-ICPN scope drift",
        )
        upstream = source_review.get("source_files", {})
        expected_blobs = {
            "tcl/target/kl25.cfg": "916edf6853c3f26a004d2ca5a2f0e08f43a24093",
            "tcl/target/klx.cfg": "cd236b3395e42310f1475f3b64580758a7f3b9ea",
            "tcl/target/swj-dp.tcl": "f2b233fb78133fd5e45395fd307674c16a65ed70",
            "src/flash/nor/kinetis.c": "7137b4aa078719af31122f8276494f006589e8ab",
        }
        _require(
            set(upstream) == set(expected_blobs)
            and all(upstream[rel].get("git_blob") == blob
                    and type(upstream[rel].get("bytes")) is int
                    and upstream[rel]["bytes"] > 0
                    for rel, blob in expected_blobs.items())
            and source_review.get("provider", {}).get("source_commit") == CURRENT
            and source_review["provider"].get("runtime_id") == "0.12.0-9ea7f3d647c8"
            and source_review["provider"].get("target_config") == "tcl/target/kl25.cfg"
            and source_review["provider"].get("flash_driver") == "kinetis"
            and source_review.get("historical_non_authority", {}).get("commit") == LEGACY
            and source_review["historical_non_authority"].get("gate58_state") == "REJECTED_REVIEW"
            and source_review["historical_non_authority"].get("operation_admission_transferable") is False,
            "pinned current source or historical non-authority changed",
        )
        expected_observations = {
            "TRANSPORT_DEPENDS_ON_SELECTED_SESSION",
            "SWJ_DISPATCHES_SWD_OR_JTAG",
            "TARGET_RESET_INIT_HAS_SIDE_EFFECT",
            "EXACT_PROBE_READS_DEVICE_REGISTERS",
            "PROBE_DECODES_DYNAMIC_GEOMETRY",
            "FCF_GENERATOR_HAS_ASSERT_PATH",
            "SECTOR_ERASE_CAN_WRITE_FCF",
            "ANY_FCF_SECTOR_WRITE_CAN_WRITE_FCF",
        }
        observations = source_review.get("observations", ())
        _require(
            type(observations) is list
            and len(observations) == len(expected_observations)
            and {o.get("id") for o in observations if isinstance(o, dict)}
                == expected_observations
            and all(
                o.get("source") in upstream
                and isinstance(o.get("line_start"), int)
                and isinstance(o.get("line_end"), int)
                and 0 < o["line_start"] <= o["line_end"]
                and bool(o.get("implication"))
                for o in observations
            ),
            "upstream source observation incomplete",
        )
        safe = source_review.get("protected_flash", {})
        legacy_constraints = legacy["admitted_constraints"]
        _require(
            safe.get("fcf_start") == int(legacy_constraints["flash_configuration_field_start"], 0)
            and safe.get("fcf_end_exclusive") == (
                safe["fcf_start"] + legacy_constraints["flash_configuration_field_size_bytes"])
            and safe.get("sector_start") == int(
                legacy_constraints["flash_configuration_field_sector_start"], 0)
            and safe.get("sector_end_exclusive") == (
                safe["sector_start"] + legacy_constraints["flash_configuration_field_sector_size_bytes"])
            and safe["sector_start"] == 0x400
            and safe["sector_end_exclusive"] == 0x800
            and safe.get("geometry_runtime_verified") is False
            and safe.get("program_intersection_requires_rejection") is True
            and safe.get("erase_containing_sector_requires_rejection") is True
            and safe.get("fcf_rewrite_qualified") is False,
            "FCF whole-sector safety contract changed",
        )
        _require(
            source_review.get("operation_review") == {
                "READ": "NOT_QUALIFIED",
                "VERIFY": "NOT_QUALIFIED",
                "PROGRAM": "NOT_QUALIFIED",
                "ERASE_SECTOR": "NOT_QUALIFIED",
            }
            and source_review.get("gates") == {
                "swd_session_and_debug_id_pass": False,
                "exact_sdid_revision_and_sim_fcfg_pass": False,
                "fcf_no_implicit_mutation_proven": False,
                "pinned_binary_runtime_attested": False,
                "read_verify_program_erase_qualified": False,
                "hardware_hil_pass": False,
            }
            and source_review.get("result") == {
                "programming_qualification_state": "CANDIDATE",
                "catalog_level": 1,
                "job_selectable": False,
                "execution_authorized": False,
                "installed_runtime_attested": False,
                "physical_programming_qualified": False,
                "supported_exact_icpn_count_new": 0,
            },
            "source-only audit may not grant qualification or execution",
        )
        self._provider = {
            "provider_id": "plasma-openocd",
            "version": engine["version"],
            "source_commit": engine["commit"],
            "runtime_id": f"{engine['version']}-{engine['commit'][:12]}",
            "target_config": "tcl/target/kl25.cfg",
            "flash_driver": "kinetis",
        }

    def lookup(self, manufacturer: str, exact_icpn: str) -> dict[str, Any] | None:
        return self.describe(manufacturer, exact_icpn) if (manufacturer, exact_icpn) == (VENDOR, ICPN) else None

    def describe(self, manufacturer: str, exact_icpn: str) -> dict[str, Any]:
        if (manufacturer, exact_icpn) != (VENDOR, ICPN):
            return {"software_state": "UNKNOWN", "reviewed": False}
        return {
            "schema_version": "1.0.0",
            "registry_id": REGISTRY_ID,
            "software_state": "CANDIDATE",
            "reviewed": True,
            "provider": dict(self._provider),
            "operations": {op: {"state": "UNKNOWN", "scope": "not_qualified"}
                           for op in ("READ", "VERIFY", "PROGRAM", "ERASE")},
            "programming": None,
            "qualification_gaps": list(BLOCKERS),
            "installed_runtime_attested": False,
            "hardware_runtime_ready": False,
            "physical_programming_qualified": False,
        }


@lru_cache(maxsize=1)
def get_default_nxp_kl25_qualification_provider() -> NxpKl25QualificationProvider | None:
    root = default_runtime_evidence_root()
    if not source_files_available(root, RESEARCH_FILES):
        return None
    _require(root is not None, "root missing despite full evidence")
    return NxpKl25QualificationProvider(get_default_device_catalog(), root)


SOURCE_ONLY_PACKET = "data/device-catalog/research/nxp-kl25-12-l2-source-only-v1.json"
SOURCE_ONLY_BLOB = "3e02085233478c4b868e4babf12e5ecc084c8216"
SOURCE_ONLY_ARTIFACTS = "release/plasma-openocd-engine-artifacts.json"
SOURCE_ONLY_RECEIPT = "release/openocd-qualification/engine-evidence-v1.json"
SOURCE_ONLY_CATALOG = "data/device-catalog/research/nxp-kl25-commercial-icpn.csv"
SOURCE_ONLY_OPERATIONS = ("probe", "erase", "program", "read", "verify")
_SOURCE_ONLY_PIN_IDS = {"VFM4": 2, "VFT4": 4, "VLH4": 5, "VLK4": 6}
_SOURCE_ONLY_PFSIZE = {32: [3], 64: [5], 128: [7, 15]}


def _git_blob(raw: bytes) -> str:
    return hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest()


class NxpKl25SourceOnlyQualificationProvider:
    """Exact bounded ADR-0002 evidence. This is not an executable backend."""

    def __init__(self, catalog: DeviceCatalog, root: Path) -> None:
        raw = (root / SOURCE_ONLY_PACKET).read_bytes()
        _require(_git_blob(raw) == SOURCE_ONLY_BLOB, "source-only evidence blob mismatch")
        packet = json.loads(raw)
        for path, expected in packet["repo_locks"].items():
            locked_bytes(root, path, expected)
        engine = json.loads((root / ENGINE_INPUTS).read_bytes())["upstream"]
        artifact = locked_json(root, SOURCE_ONLY_ARTIFACTS, packet["repo_locks"][SOURCE_ONLY_ARTIFACTS])["artifacts"]
        release = json.loads((root / SOURCE_ONLY_RECEIPT).read_bytes())["route_acceptance"]
        route = release["routes"]["nxp-kl25"]
        report = route["report"]
        receipt = release["sources"][route["source"]]
        condition = packet["normal_conditions"]
        _require(packet["status"] == "REVIEWED_SOURCE_ONLY" and packet["provider"] == {
            "id": "plasma-openocd", "commit": engine["commit"],
            "target_cfg": "tcl/target/kl25.cfg", "flash_driver": "kinetis",
        } and packet["execution_authorized"] is packet["installed_runtime_attested"]
            is packet["physical_programming_qualified"] is False
            and list(packet["operations"]) == list(SOURCE_ONLY_OPERATIONS)
            and all(e["state"] == "SUPPORTED_SOURCE_ONLY" for e in packet["operations"].values())
            and report["exact_icpn"] == ICPN and report["host_parser"] == "PASS"
            and report["adapter_initialized"] is report["flash_geometry_probed"] is False
            and report["engine"]["engine_id"] == artifact["armv7l"]["engine_id"]
            and receipt["run_id"] == packet["noinit"]["run_id"]
            and receipt["artifact_id"] == packet["noinit"]["artifact_id"]
            and (condition["first_program_byte"], condition["protected_sector_start"],
                 condition["protected_sector_end"], condition["erase_bytes"], condition["program_bytes"])
                == (2048, 1024, 2048, 1024, 4),
            "bounded source-only review and parse-only receipt")
        source_cfg = json.loads((root / UNIFIED_CFG_LOCK).read_bytes())
        for path in ("tcl/target/kl25.cfg", "tcl/target/klx.cfg"):
            _require(packet["pinned_sources"][path]["git_blob_sha1"]
                     == source_cfg["target_configs"][path]["git_blob_sha1"], "source-only target input drift")
        _require(packet["pinned_sources"]["src/flash/nor/kinetis.c"]["git_blob_sha1"]
                 == source_cfg["flash_driver"]["git_blob_sha1"], "source-only driver input drift")

        self._packet = packet
        self._entries: dict[str, dict[str, Any]] = {}
        for row in packet["rows"]:
            n = row["exact_icpn"]
            exact = catalog.resolve(VENDOR, n)
            geom = row["pflash"]
            size = geom["pflash_size_kib"]
            pin_id = _SOURCE_ONLY_PIN_IDS.get(n[-4:])
            _require(n not in self._entries and row["manufacturer"] == VENDOR
                     and exact is not None and exact.production_admitted
                     and exact.identity_state == "IDENTIFIED" and exact.family == "KL25"
                     and exact.target_config == "tcl/target/kl25.cfg"
                     and exact.base_device == row["base_device"] == f"MKL25Z{size}"
                     and exact.package == row["package"] and int(exact.pin_count) == row["pin_count"]
                     and exact.flash_size == f"{size} KiB" and pin_id == row["silicon"]["sim_pinid"]
                     and row["silicon"]["sdid_match"] == "0x25100000"
                     and row["silicon"]["sdid_mask"] == "0xFFF00000"
                     and row["silicon"]["sram_kib"] == size // 8
                     and geom["fcfg1_pfsize_allowed"] == _SOURCE_ONLY_PFSIZE.get(size)
                     and geom["fcfg2_maxaddr0_expected"] == size // 8
                     and row["program_scope"] == {"start": 2048, "end_exclusive": size * 1024}
                     and row["operations"] == "SUPPORTED_SOURCE_ONLY" and row["hardware_observed"] is False
                     and row["material_number"].isdigit() and len(row["material_number"]) == 12
                     and all(row["package_map"][key] for key in ("swd_clk", "swd_dio", "reset_b", "vdd", "vss")),
                     "source-only applicability: " + n)
            self._entries[n] = row
        _require(set(self._entries) == {
            f"MKL25Z{size}{suffix}" for size in _SOURCE_ONLY_PFSIZE for suffix in _SOURCE_ONLY_PIN_IDS
        } and len({row["material_number"] for row in self._entries.values()}) == 12, "source-only exact set")
        self._provider = {"provider_id": "plasma-openocd", "version": engine["version"],
                          "source_commit": engine["commit"], "runtime_id": artifact["x86_64"]["engine_id"],
                          "target_config": "tcl/target/kl25.cfg", "flash_driver": "kinetis"}

    @property
    def reviewed_exact_keys(self) -> tuple[tuple[str, str], ...]:
        return tuple((VENDOR, n) for n in self._entries)

    def lookup(self, manufacturer: str, exact_icpn: str) -> dict[str, Any] | None:
        return self.describe(manufacturer, exact_icpn) if (manufacturer, exact_icpn) in self.reviewed_exact_keys else None

    def describe(self, manufacturer: str, exact_icpn: str) -> dict[str, Any]:
        row = self._entries.get(exact_icpn) if manufacturer == VENDOR else None
        if row is None:
            return {"software_state": "UNKNOWN", "reviewed": False}
        start, end = row["program_scope"]["start"], row["program_scope"]["end_exclusive"]
        size = row["pflash"]["pflash_size_kib"]
        return {"schema_version": "1.0.0", "registry_id": self._packet["registry_id"],
                "software_state": "SUPPORTED", "reviewed": True, "provider": dict(self._provider),
                "operations": {op: {"state": "SUPPORTED", "scope": "host_only_source_review"}
                               for op in SOURCE_ONLY_OPERATIONS},
                "programming": {"programming_profile_id": "nxp-kl25-ftfa-source-v1",
                    "memory_geometry_profile_id": f"nxp-kl25-{size}kib-above-fcf-v1",
                    "debug_transport": ["SWD"],
                    "electrical": {"vdd_programming_v": {"min": 3.0, "max": 3.6},
                                   "external_vpp_required": False, "swd_io_supply": "VDD",
                                   "swd_probe_level_must_match_supply": True},
                    "flash_geometry": {"main_flash_start": f"0x{start:08X}", "main_flash_size_bytes": end - start,
                        "erase_unit": "sector", "erase_unit_bytes": 1024, "program_unit": "longword",
                        "program_unit_bytes": 4,
                        "variants": [{"bank_mode": "single", "sectors": [
                            {"address": f"0x{address:08X}", "size_bytes": 1024, "bank": 1,
                             "logical_index": address // 1024} for address in range(start, end, 1024)]}]},
                    "blocked_operations": list(self._packet["excluded"]),
                    "backend_constraints": [*self._packet["constraints"],
                        f"Exact material {row['material_number']}; package PINID {row['silicon']['sim_pinid']}.",
                        "Bounded source review: 3.0–3.6 V, 0–85°C, 1000 kHz SWD; main-production ordering revision."]},
                "installed_runtime_attested": False, "hardware_runtime_ready": False,
                "physical_programming_qualified": False}


@lru_cache(maxsize=1)
def get_default_nxp_kl25_source_only_provider() -> NxpKl25SourceOnlyQualificationProvider | None:
    root = default_runtime_evidence_root()
    sources = (SOURCE_ONLY_PACKET, SOURCE_ONLY_CATALOG, ENGINE_INPUTS, SOURCE_ONLY_ARTIFACTS,
               SOURCE_ONLY_RECEIPT, UNIFIED_CFG_LOCK, "data/device-catalog/research/nxp-kl25-current-source-review-v2.json")
    if not source_files_available(root, sources):
        return None
    _require(root is not None, "missing source-only evidence root")
    return NxpKl25SourceOnlyQualificationProvider(get_default_device_catalog(), root)
