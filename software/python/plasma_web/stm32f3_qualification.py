"""STM32F3 exact source-review staging; no runtime or physical admission.

This adapter is deliberately separate from the default registry until a reviewed
source lock exists. A research receipt or candidate route never grants L2.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import Counter
from copy import deepcopy
from pathlib import Path

VENDOR = "STMicroelectronics"
PACKET = "data/ic-support/research/stm32f3-qualification-candidates-v1.json"
LOCK = "data/ic-support/research/stm32f3-review-lock-v1.json"
CATALOG = "data/device-catalog/research/stm32f3-commercial-icpn.csv"
CFG = "tcl/target/stm32f3x.cfg"
BATCHES = {"F3-B1": 73, "F3-B2": 67, "F3-B3": 38, "F3-B4": 14}
IDS = {"0x439": 42, "0x438": 36, "0x422": 47, "0x446": 39, "0x432": 28}
SIZES = (16, 32, 64, 128, 256, 384, 512)
OPERATIONS = ("probe", "erase", "program", "read", "verify")


class QualificationError(ValueError):
    """Invalid or incomplete source evidence."""


def require(condition, reason):
    if not condition:
        raise QualificationError("STM32F3 qualification: " + reason)


def load(root, path):
    return json.loads((root / path).read_text(encoding="utf-8"))


def blob_sha(payload):
    return hashlib.sha1(b"blob " + str(len(payload)).encode("ascii") + b"\0" + payload).hexdigest()


def geometry(size):
    require(type(size) is int and size in {k * 1024 for k in SIZES}, "unsupported exact capacity")
    return {"main_flash_start": "0x08000000", "main_flash_size_bytes": size,
            "page_count": size // 2048, "erase_unit": "page", "erase_unit_bytes": 2048,
            "program_unit": "halfword", "program_unit_bytes": 2}


class Stm32F3QualificationProvider:
    """Read-only staging provider implementing the existing registry interface.

    Only a future separately reviewed admission packet may expose SUPPORTED.
    The draft lock is never accepted as that packet, even if edited to list keys.
    """

    def __init__(self, root: Path):
        packet, lock = load(root, PACKET), load(root, LOCK)
        require(packet["status"] == "research_only_not_admission"
                and lock["status"] == "acquisition_pinned_review_pending"
                and lock["reviewed_exact_keys"] == [], "research/admission boundary")
        require(lock["candidate_packet"] == {"path": PACKET,
                "git_blob_sha1": blob_sha((root / PACKET).read_bytes())}, "candidate packet blob drift")
        require(lock["provider"]["target_config"] == CFG
                and lock["provider"]["flash_driver"] == "stm32f1x"
                and lock["provider"]["source_commit"] == "5088db4c9154ca833c6d558381074b33672e127a",
                "pinned provider identity")
        engine = load(root, "release/plasma-openocd-engine.json")["upstream"]
        artifact = load(root, "release/plasma-openocd-engine-artifacts.json")["artifacts"]["x86_64"]
        require(engine["commit"] == lock["provider"]["source_commit"]
                and engine["version"] == lock["provider"]["version"]
                and artifact["engine_id"] == lock["provider"]["engine_id_x86_64"]
                and artifact["artifact_sha256"] == lock["provider"]["artifact_sha256_x86_64"],
                "engine or artifact drift")
        require(lock["provider_files"] == {
            "target_config": {"git_blob_sha1": "e616c20f89655a654d1ed44905c3f3a492d74c8d",
                              "sha256": "55ea3f22a6b3d61f6dc2d773637972542e415751a5f6a9e0928d85d186708aef"},
            "flash_driver": {"git_blob_sha1": "f512a26e9c6607ec1e1485908723d6dfd570dedc",
                             "sha256": "358ace3e33f3859c89e89192be56af7f89c7bba01f34d0944eb5af6b016b6626"}},
                "reviewed upstream file identity drift")
        docs = packet["official_documents"]
        require(len(docs) == 34 and lock["official_document_sha256"] ==
                {name: doc["sha256"] for name, doc in docs.items()}, "PDF receipt lock")
        for doc in docs.values():
            require(bool(re.fullmatch("[0-9a-f]{64}", doc["sha256"]))
                    and doc["url"].startswith("https://www.st.com/resource/en/")
                    and doc["byte_length"] > 0 and bool(doc["cover_revision"]), "PDF receipt")
        with (root / CATALOG).open(newline="", encoding="utf-8") as fh:
            raw = list(csv.DictReader(fh))
        inventory = {r["icpn"]: r for r in raw}
        records = packet["records"]
        require(len(raw) == len(inventory) == len(records) == 192
                and {r["icpn"] for r in records} == set(inventory)
                and len({r["base_device"] for r in records}) == 69
                and Counter(r["batch"] for r in records) == BATCHES
                and Counter(r["device_id"] for r in records) == IDS, "exact inventory/count drift")
        profiles = lock["programming_candidates"]
        require(set(profiles) == set(packet["cohorts"]) and len(profiles) == 14, "cohort set")
        expected_geometry = [{"flash_size_bytes": k * 1024, "page_size_bytes": 2048,
                              "page_count": k // 2} for k in SIZES]
        require(packet["geometry_candidates"] == lock["geometry_candidates"] == expected_geometry,
                "geometry candidate drift")
        for r in records:
            item = inventory[r["icpn"]]
            profile = profiles[r["cohort"]]
            cohort = packet["cohorts"][r["cohort"]]
            g = geometry(r["flash_size_bytes"])
            require(item["manufacturer"] == VENDOR and item["base_device"] == r["base_device"]
                    and item["package"] + "/" + item["pin_count"] == r["package"]
                    and item["flash_size"] == str(g["main_flash_size_bytes"] // 1024) + " KiB"
                    and item["openocd_target_config"] == CFG and r["qualification"] == "L1",
                    "canonical exact identity drift: " + r["icpn"])
            require(profile["status"] == "review_pending"
                    and profile["reference_manual"] == r["reference_manual"]
                    and profile["datasheet"] == cohort["datasheet"]
                    and profile["errata"] == cohort["errata"]
                    and all(profile[k] in docs for k in ("reference_manual", "datasheet", "errata"))
                    and profile["device_id"] == r["device_id"]
                    and r["flash_size_bytes"] in profile["supported_flash_sizes_bytes_candidate"]
                    and profile["page_size_bytes_candidate"] == 2048
                    and profile["program_unit_bytes_candidate"] == 2
                    and profile["low_voltage"] == (r["batch"] == "F3-B4"),
                    "cohort/profile mismatch: " + r["icpn"])
        self._records = {r["icpn"]: r for r in records}
        self._profiles = profiles

    @property
    def reviewed_exact_keys(self):
        return ()

    def lookup(self, manufacturer, exact_icpn):
        # Never claim the registry authority for an unreviewed research candidate.
        return None

    def describe(self, manufacturer, exact_icpn):
        if manufacturer != VENDOR or exact_icpn not in self._records:
            return {"software_state": "UNKNOWN", "reviewed": False}
        return {"software_state": "CANDIDATE", "reviewed": False,
                "operations": {}, "programming": None,
                "installed_runtime_attested": False,
                "hardware_runtime_ready": False,
                "physical_programming_qualified": False}

    def candidate_evidence(self, manufacturer, exact_icpn):
        """Diagnostic only: never consumed by the production registry."""
        if manufacturer != VENDOR or exact_icpn not in self._records:
            return None
        record = self._records[exact_icpn]
        profile = self._profiles[record["cohort"]]
        return {"record": deepcopy(record), "programming_candidate": deepcopy(profile),
                "pin_route_candidate": deepcopy(profile["pin_routes_candidate"].get(record["package"])),
                "geometry_candidate": geometry(record["flash_size_bytes"]),
                "admission": "BLOCKED_PENDING_TECHNICAL_REVIEW"}
