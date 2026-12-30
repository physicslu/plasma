"""Reviewed, configuration-scoped physical HIL evidence for Catalog Level 3.

PPU/Site and Socket/Adapter are independent L3 routes. Neither route grants
execution permission or attests that the currently connected hardware is safe.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any

from plasma_web.device_catalog import DeviceCatalogIntegrityError
from plasma_web.runtime_evidence_root import default_runtime_evidence_root, source_files_available


# v2 (ADR-0011): HIL evidence of the Unified OpenOCD engine, bound through the
# operations-model Manager run/receipt v3 and the PPU's engine selection. The
# v1 file (retired flash_cycle Job shape, 0.12.0 provider) stays as history.
MANIFEST_REL = "release/physical-compatibility/l3-configurations-v2.json"
SCHEMA = "plasma.catalog.l3-configurations.v2"
RUN_SCHEMA = "plasma.manager.bundle-programming-run.v1"
RECEIPT_SCHEMA = "plasma.manager.programming-receipt.v3"
SELECTION_SCHEMA = "plasma.evidence.ppu-engine-selection-verify.v1"
# This record predates the FPGA evidence; its Image is known from the HIL report only.
WITHOUT_FPGA_STATE = "st-stm32f103c8t6-z2-site2-direct-swd-unified-20261130-v2"
TYPES = frozenset({"PPU_SITE", "SOCKET_ADAPTER"})


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise DeviceCatalogIntegrityError(f"L3 physical compatibility: {message}")


def _locked_bytes(root: Path, rel: object, digest: object) -> bytes:
    _require(isinstance(rel, str) and rel.startswith("docs/evidence/")
             and not Path(rel).is_absolute() and ".." not in Path(rel).parts
             and isinstance(digest, str) and len(digest) == 64
             and all(c in "0123456789abcdef" for c in digest),
             "unsafe evidence path or SHA256")
    try:
        raw = (root / rel).read_bytes()
    except OSError as exc:
        raise DeviceCatalogIntegrityError(f"L3 evidence unavailable: {rel}") from exc
    _require(hashlib.sha256(raw).hexdigest() == digest, f"evidence SHA256 mismatch: {rel}")
    return raw


def _locked_json(root: Path, rel: object, digest: object) -> dict[str, Any]:
    try:
        decoded = json.loads(_locked_bytes(root, rel, digest))
    except ValueError as exc:
        raise DeviceCatalogIntegrityError(f"L3 evidence is not JSON: {rel}") from exc
    _require(isinstance(decoded, dict), f"L3 evidence must be an object: {rel}")
    return decoded


def _require_loaded_fpga(document: dict[str, Any], batch: dict[str, Any], alias: str,
                         engine: dict[str, Any], ppu: dict[str, Any]) -> None:
    """One FPGA Image and one PPU boot from before the Batch until after it.

    ``status`` is the verbatim PPU Bootstrap status. The Batch must reuse the
    active Resources: a Batch that activated anything records it.
    """
    seen = []
    for name in ("before", "after"):
        capture = document.get(name) or {}
        status = capture.get("status") or {}
        loaded = [c["loaded_image"] for c in (status.get("inventory") or {}).get("components", [])
                  if c.get("loaded_image")]
        _require(len(loaded) == 1, "PPU status must report one loaded FPGA Image")
        image, runtime = loaded[0], status.get("runtime") or {}
        digest = image.get("firmware_sha256")
        _require(image.get("status") == "IMAGE" and image.get("boot_id")
                 and image.get("image_id") == engine["fpga_image_id"]
                 and isinstance(digest, str) and len(digest) == 64
                 and all(c in "0123456789abcdef" for c in digest)
                 and (status.get("identity") or {}).get("device_id") == ppu["device_id"]
                 and (runtime.get("git_sha"), runtime.get("release_id"))
                 == (engine["runtime_sha"], engine["runtime_release"]),
                 "loaded FPGA Image does not match L3 record")
        deployment = status.get("deployment") or {}
        _require(deployment.get("transaction_id") and deployment.get("state") == "succeeded",
                 "PPU deployment state is not settled")
        seen.append((image, deployment["transaction_id"], status.get("runtime_deployment"),
                     datetime.fromisoformat(capture.get("captured_at") or "")))
    _require(seen[0][:3] == seen[1][:3] and alias not in (batch.get("resource_activation") or {}),
             "FPGA Image, PPU boot or deployment changed during the Batch")
    _require(seen[0][3] <= datetime.fromisoformat(batch["created_at"])
             and datetime.fromisoformat(batch["finished_at"]) <= seen[1][3],
             "PPU status was not captured before and after the Batch")


class PhysicalCompatibilityRegistry:
    """Immutable reviewed HIL configurations, never a device execution gate."""

    def __init__(self, records: list[dict[str, Any]], *, root: Path | None = None) -> None:
        self._by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
        identifiers: set[str] = set()
        receipts: set[str] = set()
        for record in records:
            _require(isinstance(record, dict), "configuration must be an object")
            identity = record.get("identity")
            ppu = record.get("ppu_site")
            engine = record.get("engine")
            evidence = record.get("evidence")
            provenance = record.get("provenance")
            configuration_id = record.get("configuration_id")
            kind = record.get("verification_type")
            _require(isinstance(configuration_id, str) and configuration_id and configuration_id not in identifiers,
                     "configuration ID missing or duplicate")
            identifiers.add(configuration_id)
            _require(kind in TYPES and record.get("result") == "PASSED", "unreviewed type or HIL result")
            _require(isinstance(identity, dict)
                     and all(isinstance(identity.get(field), str) and identity[field]
                             for field in ("manufacturer", "icpn", "package", "pin_count")),
                     "exact manufacturer/ICPN/package/pin count required")
            _require(isinstance(engine, dict)
                     and all(isinstance(engine.get(field), str) and engine[field]
                             for field in ("provider_id", "provider_version", "target_config", "runtime_sha",
                                           "runtime_release", "engine_id", "openocd_binary_sha256",
                                           "fpga_image_id", "abi")),
                     "engine, runtime, FPGA and ABI identity required")
            _require(isinstance(ppu, dict) and isinstance(ppu.get("model"), str)
                     and isinstance(ppu.get("ppu_id"), str)
                     and isinstance(ppu.get("device_id"), str) and ppu["device_id"]
                     and type(ppu.get("site_id")) is int and ppu["site_id"] > 0,
                     "versioned PPU and one-based Site required")
            if kind == "PPU_SITE":
                _require(record.get("connection_mode") == "DIRECT_WIRE"
                         and record.get("socket") is None,
                         "PPU-only evidence must not claim a Socket")
            else:
                socket = record.get("socket")
                _require(record.get("connection_mode") == "SOCKET_ADAPTER"
                         and isinstance(socket, dict)
                         and all(isinstance(socket.get(field), str) and socket[field]
                                 for field in ("model", "revision")),
                         "Socket route requires a versioned fixture")
            _require(isinstance(evidence, list) and evidence, "at least one physical receipt required")
            # Independent analog voltage/current measurements and a physical
            # wiring-harness revision are optional L3 observations, not gates.
            # When recorded, retain their truthful NOT_TESTED/NOT_RECORDED state.
            _require(isinstance(provenance, dict)
                     and isinstance(provenance.get("manager_alias"), str) and provenance["manager_alias"]
                     and all(isinstance(provenance.get(field), str) and provenance[field]
                             for field in ("engine_selection", "engine_selection_sha256",
                                           "batch", "batch_sha256")),
                     "Manager batch and PPU engine-selection provenance required")
            for receipt in evidence:
                _require(isinstance(receipt, dict) and isinstance(receipt.get("path"), str)
                         and isinstance(receipt.get("sha256"), str), "receipt must name path and SHA256")
                _require(receipt["sha256"] not in receipts, "one receipt cannot prove two configurations")
                receipts.add(receipt["sha256"])
            if configuration_id != WITHOUT_FPGA_STATE:
                _require(all(isinstance(provenance.get(k), str) and provenance[k]
                             for k in ("fpga_state", "fpga_state_sha256")), "FPGA Image evidence required")
            if root is not None:
                selection = _locked_json(root, provenance["engine_selection"],
                                         provenance["engine_selection_sha256"])
                source = selection.get("extracted_from", {})
                _locked_bytes(root, source.get("path"), source.get("sha256"))
                chosen = selection.get("engine_selection", {})
                readiness = selection.get("runtime_readiness", {})
                driver, _, abi = engine["abi"].partition(":")
                _require(selection.get("schema") == SELECTION_SCHEMA
                         and chosen.get("selection") == "READY"
                         and chosen.get("manifest_schema") == 3
                         and chosen.get("engine_id") == engine["engine_id"]
                         and chosen.get("binary_sha256") == engine["openocd_binary_sha256"]
                         and chosen.get("openocd_version") == engine["provider_version"]
                         and (chosen.get("adapter_driver"), str(chosen.get("driver_abi"))) == (driver, abi)
                         and selection.get("runtime", {}).get("git_sha") == engine["runtime_sha"]
                         and selection.get("runtime", {}).get("release_id") == engine["runtime_release"]
                         and readiness.get("result") == "PASS"
                         and readiness.get("g13", {}).get("device_id") == ppu["device_id"],
                         "PPU engine selection/runtime/device does not match L3 record")
                batch_doc = _locked_json(root, provenance["batch"], provenance["batch_sha256"])
                batch = batch_doc.get("batch", {})
                attempts = {
                    attempt.get("job_id"): attempt
                    for site in batch.get("sites", []) if isinstance(site, dict)
                    and site.get("ppu_alias") == provenance["manager_alias"]
                    for attempt in site.get("attempts", []) if isinstance(attempt, dict)
                }
                _require(batch_doc.get("batch_post_count") == 1 and batch.get("outcome") == "PASS"
                         and batch.get("execution_status") == "COMPLETED",
                         "Manager batch is not a single PASS submission")
                if configuration_id != WITHOUT_FPGA_STATE:
                    _require_loaded_fpga(
                        _locked_json(root, provenance["fpga_state"], provenance["fpga_state_sha256"]),
                        batch, provenance["manager_alias"], engine, ppu)
                for item in evidence:
                    rel = item["path"]
                    run = _locked_json(root, rel, item["sha256"])
                    outcome = run.get("receipt", {})
                    route = run.get("plan", {}).get("route", {})
                    job_id = outcome.get("job_id")
                    image = outcome.get("expected_image_sha256")
                    _require(run.get("schema") == RUN_SCHEMA
                             and run.get("ppu_alias") == provenance["manager_alias"]
                             and run.get("site_id") == ppu["site_id"]
                             and run.get("job_submission_count") == 1
                             and run.get("outcome") == "PASS"
                             and route.get("icpn") == identity["icpn"]
                             and route.get("target_config") == engine["target_config"]
                             and route.get("driver_abi") == engine["abi"]
                             and outcome.get("schema") == RECEIPT_SCHEMA
                             and outcome.get("job_state") == "success"
                             and outcome.get("target") == identity["icpn"]
                             and outcome.get("ppu_id") == ppu["ppu_id"]
                             and outcome.get("site_id") == ppu["site_id"]
                             and outcome.get("attempts") == 1
                             and outcome.get("flash_result") == "PASS"
                             and outcome.get("flash_steps_verified") is True
                             and outcome.get("safe_off") is True
                             and outcome.get("safe_off_state") == "VERIFIED"
                             and isinstance(image, str)
                             and outcome.get("observed_image_sha256") == image
                             and outcome.get("readback_sha256") == image
                             and outcome.get("expected_steps") == outcome.get("observed_steps")
                             and attempts.get(job_id, {}).get("outcome") == "PASS"
                             and attempts[job_id].get("safe_off") is True,
                             f"receipt identity, readback, attempts or SAFE_OFF mismatch: {rel}")
                    scope = record.get("physical_scope")
                    _require(isinstance(scope, list)
                             and set(outcome.get("observed_operations") or [])
                             >= {"erase", "program", "verify"} & set(scope),
                             f"physical scope not observed in receipt: {rel}")
                    if kind == "SOCKET_ADAPTER":
                        _require(outcome.get("socket_model") == socket["model"]
                                 and outcome.get("socket_revision") == socket["revision"],
                                 f"Socket fixture identity is not in physical receipt: {rel}")
            key = (identity["manufacturer"].casefold(), identity["icpn"].casefold())
            self._by_key.setdefault(key, []).append(deepcopy(record))

    def verified_for(self, manufacturer: str, icpn: str) -> list[dict[str, Any]]:
        return deepcopy(self._by_key.get((manufacturer.casefold(), icpn.casefold()), []))

    @property
    def exact_keys(self) -> set[tuple[str, str]]:
        return set(self._by_key)


@lru_cache(maxsize=1)
def get_default_physical_compatibility_registry() -> PhysicalCompatibilityRegistry:
    root = default_runtime_evidence_root()
    if not source_files_available(root, (MANIFEST_REL,)):
        # Slim/old Selector installations do not gain L3 from absent evidence.
        return PhysicalCompatibilityRegistry([])
    assert root is not None
    try:
        payload = json.loads((root / MANIFEST_REL).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DeviceCatalogIntegrityError("L3 manifest unavailable or invalid") from exc
    _require(isinstance(payload, dict) and payload.get("schema") == SCHEMA
             and isinstance(payload.get("configurations"), list), "invalid manifest schema")
    return PhysicalCompatibilityRegistry(payload["configurations"], root=root)
