"""Read-only source-reference presentation, never backend execution admission.

The provider of every mapped route is the Unified PLASMA OpenOCD Engine
(ADR-0011), identified by release/plasma-openocd-engine.json. Pinned source
inputs are not an installed runtime. Absence of the inputs in a slim PPU kit
returns no source version; corrupted present metadata fails closed and never
manufactures a version, runtime SHA or programming claim.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from plasma_web.device_catalog import DeviceCatalogIntegrityError, DeviceCatalogRecord
from plasma_web.runtime_evidence_root import default_runtime_evidence_root, source_files_available

ROOT = default_runtime_evidence_root()
ENGINE_INPUTS = "release/plasma-openocd-engine.json"
PROVIDER_ID = "plasma-openocd"
PROVIDER_NAME = "PLASMA OpenOCD"
_ST_REPO = "https://github.com/STMicroelectronics/OpenOCD.git"


def load_pinned_upstream(root: Path | None = ROOT) -> dict[str, Any] | None:
    """Identity of the current provider (Unified engine upstream inputs)."""
    if not source_files_available(root, (ENGINE_INPUTS,)):
        return None  # Legitimately slim runtime: never invent installed source.
    assert root is not None
    try:
        payload = json.loads((root / ENGINE_INPUTS).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, ValueError) as exc:
        raise DeviceCatalogIntegrityError("Unified OpenOCD engine inputs are unreadable") from exc
    upstream = payload.get("upstream") if isinstance(payload, dict) else None
    if (not isinstance(payload, dict)
            or payload.get("schema") != "plasma.openocd.unified-engine-inputs.v1"
            or not isinstance(upstream, dict)):
        raise DeviceCatalogIntegrityError("Unified OpenOCD engine inputs are invalid")
    commit, version = upstream.get("commit"), upstream.get("version")
    if (upstream.get("repository") != "https://github.com/openocd-org/openocd.git"
            or not isinstance(commit, str) or re.fullmatch("[a-f0-9]{40}", commit) is None
            or not isinstance(version, str)
            or re.fullmatch(r"\d+\.\d+\.\d+(\+dev)?", version) is None):
        raise DeviceCatalogIntegrityError("Unified OpenOCD source identity is inconsistent")
    return {
        "provider_id": PROVIDER_ID,
        "provider_name": PROVIDER_NAME,
        "source_repository": upstream["repository"],
        "source_version": version,
        "source_commit": commit,
        "pinned_release_runtime_id": f"{version}-{commit[:12]}",
        "installed_runtime_id": None,
        "installed_binary_sha256": None,
        "evidence_scope": "catalog_mapping_only",
        "hardware_runtime_ready": False,
        "physical_programming_qualified": False,
    }


@lru_cache(maxsize=1)
def default_pinned_upstream() -> dict[str, Any] | None:
    return load_pinned_upstream()


def backend_source_reference(
    row: DeviceCatalogRecord,
    candidate: dict[str, Any] | None,
    upstream: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """The source reference is *not* a runtime selection or executable provider."""
    if not row.production_admitted or row.identifier_kind != "manufacturer_part_number":
        return None
    if row.mapping_status == "mapped":
        if row.openocd_distribution != "upstream-openocd" or not row.target_config:
            raise DeviceCatalogIntegrityError("mapped catalog row has unsupported source provider")
        # Slim installs omit the engine inputs; backend source is still
        # identifiable but the exact source version is NOT attested.
        return {
            "provider_id": PROVIDER_ID,
            "provider_name": PROVIDER_NAME,
            "mapping_status": "mapped",
            "target_config": row.target_config,
            "flash_driver": None,
            "source_repository": upstream["source_repository"] if upstream else None,
            "source_version": upstream["source_version"] if upstream else None,
            "source_commit": upstream["source_commit"] if upstream else None,
            "pinned_release_runtime_id": upstream["pinned_release_runtime_id"] if upstream else None,
            "installed_runtime_id": None,
            "installed_binary_sha256": None,
            "evidence_scope": "catalog_mapping_only",
            "hardware_runtime_ready": False,
            "physical_programming_qualified": False,
        }
    if row.mapping_status != "no_mapping" or candidate is None:
        return None
    if (candidate.get("status") != "research_only"
            or candidate.get("production_mapping_status") != "no_mapping"
            or candidate.get("family") != row.family
            or candidate.get("source_repository") != _ST_REPO
            or candidate.get("executable") is not False
            or candidate.get("production_binding_authorized") is not False
            or candidate.get("hardware_runtime_ready") is not False):
        raise DeviceCatalogIntegrityError("research candidate source reference is not safely bounded")
    commit = candidate.get("source_commit")
    if not isinstance(commit, str) or re.fullmatch("[a-f0-9]{40}", commit) is None:
        raise DeviceCatalogIntegrityError("candidate source commit is invalid")
    return {
        "provider_id": candidate["provider_id"],
        "provider_name": "ST OpenOCD",
        "mapping_status": "candidate",
        "target_config": candidate["target_config_source_path"],
        "flash_driver": candidate["flash_driver"],
        "source_repository": candidate["source_repository"],
        "source_version": None,  # A source commit is not an installed executable version.
        "source_commit": commit,
        "pinned_release_runtime_id": None,
        "installed_runtime_id": None,
        "installed_binary_sha256": None,
        "evidence_scope": "source_pinned_research_only",
        "hardware_runtime_ready": False,
        "physical_programming_qualified": False,
    }
