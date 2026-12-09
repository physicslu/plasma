"""Device Selector (``GET /api/devices/search``) Catalog projection.

Catalog-only, read-only. Owned and hosted by Plasma Manager (OPF S0-S5,
PR-C2): the Console reaches it through its Manager BFF. The PPU Gateway never
imports this module at startup and never needs it to accept, run or report
Programming Jobs / Batches / Health; its transitional copy of the endpoint
answers ``503 DEVICE_SELECTOR_UNAVAILABLE`` on a Catalog-free PPU (PR-C1).
When this module, its configured SQLite Catalog/Qualification snapshot or data
are absent, every host answers 503 instead of an empty (fake) result.

This module must not import the PPU Gateway (Manager imports it standalone).
"""

from __future__ import annotations

import os
import sqlite3
import stat
from copy import deepcopy
from threading import Lock
from typing import Any
from urllib.parse import parse_qs


from .catalog_sqlite_selector import read_selector_view
from .catalog_sqlite_repository import CatalogSqliteShadowRepository
from pathlib import Path
from .device_catalog import (
    DEFAULT_SEARCH_LIMIT,
    MAX_SEARCH_LIMIT,
    DeviceCatalogIntegrityError,
)

SQLITE_SELECTOR_DB_ENV = "PLASMA_CATALOG_SQLITE_DB"

# Web REST contract version of the Selector payload; equality with the PPU
# Gateway contract is enforced by tests (this module must not import it).
WEB_REST_CONTRACT_VERSION = "3"

# Data-availability failures that make the Selector unavailable (never empty).
SELECTOR_DATA_ERRORS: tuple[type[BaseException], ...] = (
    DeviceCatalogIntegrityError,
    OSError,
)

__all__ = [
    "DEFAULT_SEARCH_LIMIT",
    "MAX_SEARCH_LIMIT",
    "SELECTOR_DATA_ERRORS",
    "parse_public_catalog_levels",
    "search",
    "search_response",
    "warm",
]


def _parse_public_catalog_levels(raw: str | None) -> tuple[int, ...]:
    """Parse the customer-facing IC Selector level filter.

    Level 0 is intentionally not exposed by this public Product API.
    """
    if raw is None or not raw.strip():
        return (1, 2, 3)
    values: list[int] = []
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        try:
            level = int(token)
        except ValueError as exc:
            raise ValueError("levels must be a comma-separated subset of 1,2,3") from exc
        if level not in {1, 2, 3}:
            raise ValueError("public IC Selector levels must be a subset of 1,2,3; Level 0 is internal-only")
        if level not in values:
            values.append(level)
    if not values:
        raise ValueError("levels must include at least one of 1,2,3")
    return tuple(sorted(values))


# One process-local, bounded view of the verified official revision. SQLite's
# data_version is meaningful only on the same observing connection. File
# identity/ctime/mtime/size also fence replacement and non-SQL file changes;
# WAL/journal changes invalidate conservatively. Local overlays remain live.
_selector_lock = Lock()
_selector_observer: sqlite3.Connection | None = None
_selector_cache: tuple | None = None


def _file_stamp(path: Path) -> tuple:
    stamps = []
    for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-journal")):
        try:
            info = candidate.stat()
        except FileNotFoundError:
            if candidate == path:
                raise
            stamps.append(None)
            continue
        if not stat.S_ISREG(info.st_mode):
            raise DeviceCatalogIntegrityError("SQLite Selector file is not regular")
        stamps.append((info.st_dev, info.st_ino, info.st_size,
                       info.st_mtime_ns, info.st_ctime_ns))
    return tuple(stamps)


def _discard_selector_cache() -> None:
    global _selector_observer, _selector_cache
    _selector_cache = None
    if _selector_observer is not None:
        _selector_observer.close()
        _selector_observer = None


def _verified_selector_view(database_path: str) -> tuple:
    global _selector_observer, _selector_cache
    with _selector_lock:
        try:
            if not database_path.strip():
                raise DeviceCatalogIntegrityError("SQLite Selector database path is not configured")
            path = Path(database_path).expanduser().resolve(strict=True)
            for _attempt in range(3):
                before = _file_stamp(path)
                if _selector_cache is not None:
                    cached_path, cached_stamp, cached_version, view = _selector_cache
                    if cached_path == path and cached_stamp == before:
                        version = _selector_observer.execute("PRAGMA data_version").fetchone()[0]
                        if (version == cached_version and before == _file_stamp(path)
                                and Path(database_path).expanduser().resolve(strict=True) == path):
                            return view
                _discard_selector_cache()
                # Open on each invalidation, not on every query; a new SQLite
                # connection must never be compared with an old data_version.
                _selector_observer = sqlite3.connect(
                    path.as_uri() + "?mode=ro", uri=True, check_same_thread=False)
                _selector_observer.execute("PRAGMA query_only = ON")
                version = _selector_observer.execute("PRAGMA data_version").fetchone()[0]
                opened_stamp = _file_stamp(path)
                if before[0][:2] != opened_stamp[0][:2]:
                    _discard_selector_cache()
                    continue
                before = opened_stamp
                view = read_selector_view(str(path), True)
                after_version = _selector_observer.execute("PRAGMA data_version").fetchone()[0]
                if version == after_version and before == _file_stamp(path):
                    # Also fence replacement of a configured symlink while validating.
                    if Path(database_path).expanduser().resolve(strict=True) != path:
                        raise DeviceCatalogIntegrityError("SQLite Selector database path changed")
                    _selector_cache = (path, before, version, view)
                    return view
                _discard_selector_cache()
            raise DeviceCatalogIntegrityError("SQLite Selector changed during verification")
        except (OSError, sqlite3.Error, DeviceCatalogIntegrityError) as exc:
            _discard_selector_cache()
            if isinstance(exc, DeviceCatalogIntegrityError):
                raise
            raise DeviceCatalogIntegrityError("SQLite Selector database unavailable") from exc


def _device_search_payload(
    query: str,
    limit: int,
    offset: int = 0,
    *,
    levels: tuple[int, ...] = (1, 2, 3),
) -> dict[str, Any]:
    # Runtime authority is the active, qualified SQLite revision alone.
    # Missing configuration must never silently select the legacy Manifest.
    database_path = os.environ.get(SQLITE_SELECTOR_DB_ENV, "").strip()
    catalog, qualification_cache, level_counts, active_revision = _verified_selector_view(database_path)

    def qualification_for(record: Any) -> dict[str, Any]:
        exact_icpn = record.icpn or record.identifier
        key = (record.vendor.casefold(), exact_icpn.casefold())
        qualification = qualification_cache.get(key)
        if qualification is None:
            raise DeviceCatalogIntegrityError("SQLite Selector qualification record unavailable")
        return qualification

    def visible(record: Any) -> bool:
        level = qualification_for(record).get("catalog_level")
        return isinstance(level, int) and level in levels and level >= 1

    matches, total_count = catalog.search_with_total(
        query,
        limit=limit,
        offset=offset,
        predicate=visible,
    )

    linked_profiles = CatalogSqliteShadowRepository(Path(database_path)).linked_customer_profiles(
        {(record.vendor.casefold(), record.identifier.casefold()) for record in catalog.records}
    )
    linked_by_key = {
        (entry["record"]["vendor"].casefold(), entry["record"]["identifier"].casefold()): entry
        for entry in linked_profiles
    }
    results = []
    for record in matches:
        item = record.to_payload()
        # Source identity and the verified active SQLite snapshot are distinct.
        # Bind both to this same read; never re-query the active pointer.
        item["catalog"]["active_revision_sha256"] = active_revision
        # Explicitly separate immutable Official IC identity from a customer-
        # owned Profile link. Profile metadata never changes Job admission.
        item["ic_origin"] = "OFFICIAL"
        attached = linked_by_key.get((record.vendor.casefold(), record.identifier.casefold()))
        item["linked_customer_profile"] = (
            {
                "origin": "CUSTOMER",
                "profile_id": attached["profile"]["profile_id"],
                "local_revision": attached["revision"],
                "verification": "UNVERIFIED",
            } if attached is not None else None
        )
        # Returned dictionaries must not expose mutable cached qualification data.
        qualification = deepcopy(qualification_for(record))
        product_display = qualification.get("product_display")
        published_only = product_display is not None or bool(qualification.get("data_only_publication"))
        item["catalog_level"] = qualification["catalog_level"]
        item["catalog_level_state"] = qualification["catalog_level_state"]
        item["job_selectable"] = bool(qualification.get("job_selectable", False))
        # Source Catalog identity is not physical qualification authority.
        # Project the two independent, versioned L3 tracks from the canonical
        # Programming Qualification Registry; neither grants execution.
        item["physical_validation"]["ppu_status"] = (
            "family_ready" if qualification.get("ppu_readiness_source") == "FAMILY_DERIVED"
            else "passed" if qualification.get("ppu_ready") else "no_evidence"
        )
        item["physical_validation"]["socket_status"] = (
            "passed" if qualification.get("socket_ready") else "no_evidence"
        )

        # Product v5 rows already contain the approved display projection;
        # documentary evidence is resolved only by the Research Publisher.
        if not published_only:
            raise DeviceCatalogIntegrityError("Product Catalog row lacks its approved display projection")
        item.update({"manufacturer_device_basic_profile": None,
                     "nxp_manufacturer_device_profile": None,
                     "microchip_ic_information": None, "backend_candidate": None,
                     "backend_source_reference": None, "backend_providers": [],
                     "upstream_openocd_evidence": None, "selected_profile": None})
        if product_display is not None:
            item.update(product_display)
        item["programming_qualification"] = qualification
        results.append(item)

    catalog_size = sum(int(level_counts[str(level)]) for level in levels)
    local_results = []
    for entry in CatalogSqliteShadowRepository(Path(database_path)).local_records():
        local_record = entry["record"]
        if query.casefold() in (local_record["vendor"] + " " + local_record["identifier"] + " " + local_record.get("family", "")).casefold():
            local_results.append(entry)
    # A Profile waiting for an Official revision remains visible as CUSTOMER,
    # not falsely promoted to Official nor hidden from its owner.
    for linked in linked_profiles:
        if linked["link_status"] != "PENDING_OFFICIAL":
            continue
        local_record = linked["record"]
        if query.casefold() in (local_record["vendor"] + " " + local_record["identifier"] + " " + local_record.get("family", "")).casefold():
            local_results.append(linked)
    return {
        "ok": True,
        "rest_contract_version": WEB_REST_CONTRACT_VERSION,
        "scope": "customer_ic_selector",
        "query": query,
        "levels": list(levels),
        "catalog_size": catalog_size,
        "count": len(results),
        "total_count": total_count,
        "limit": limit,
        "offset": offset,
        "results": results,
        **({"local_results": local_results[:MAX_SEARCH_LIMIT]} if local_results else {}),
    }


parse_public_catalog_levels = _parse_public_catalog_levels


def search(query: str, limit: int, offset: int = 0, *, levels: tuple[int, ...] = (1, 2, 3)) -> dict[str, Any]:
    return _device_search_payload(query, limit, offset, levels=levels)


def warm() -> dict[str, int]:
    """Validate the active SQLite Catalog/Qualification revision; never load source fallback."""
    _catalog, _qualifications, counts, _revision = _verified_selector_view(
        os.environ.get(SQLITE_SELECTOR_DB_ENV, "").strip()
    )
    return {str(level): int(counts[str(level)]) for level in range(4)}


def unavailable_payload(message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "error": {
            "error_type": "DEVICE_SELECTOR_UNAVAILABLE",
            "message": message,
            "recoverable": True,
        },
    }


def search_response(raw_query: str) -> tuple[int, dict[str, Any]]:
    """Map one ``/api/devices/search`` query string to (HTTP status, JSON body).

    400 INVALID_DEVICE_SEARCH for bad parameters, 503
    DEVICE_SELECTOR_UNAVAILABLE when Catalog data cannot be loaded, else 200.
    Never returns an empty result in place of an unavailable Catalog.
    """
    params = parse_qs(raw_query, keep_blank_values=True)
    try:
        query = params.get("q", [""])[0]
        limit = int(params.get("limit", [str(DEFAULT_SEARCH_LIMIT)])[0])
        offset = int(params.get("offset", ["0"])[0])
        levels = _parse_public_catalog_levels(params.get("levels", [None])[0])
        if limit < 1 or limit > MAX_SEARCH_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_SEARCH_LIMIT}")
        if offset < 0:
            raise ValueError("offset must be a non-negative integer")
        return 200, _device_search_payload(query, limit, offset, levels=levels)
    except SELECTOR_DATA_ERRORS as exc:
        return 503, unavailable_payload(f"Device Selector Catalog data is unavailable: {exc}")
    except (TypeError, ValueError) as exc:
        return 400, {
            "ok": False,
            "error": {"error_type": "INVALID_DEVICE_SEARCH", "message": str(exc)},
        }
