"""Manager-only SQLite Selector read projection for an active published revision."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any, TypeVar

from ..catalog_sqlite_repository import CatalogShadowSnapshot, CatalogSqliteShadowRepository
from ..device_catalog import MAX_SEARCH_LIMIT, DeviceCatalogIntegrityError, DeviceCatalogRecord


def _validated_counts(snapshot: CatalogShadowSnapshot) -> dict[str, int]:
    qualifications = snapshot.qualifications
    if len(qualifications) != snapshot.catalog.size:
        raise DeviceCatalogIntegrityError("SQLite Selector requires a complete qualification snapshot")
    counts = {str(level): 0 for level in range(4)}
    level_names = ("DISCOVERED", "PROGRAMMING_CANDIDATE", "PROGRAMMABLE", "PLASMA_VERIFIED")
    for record in snapshot.catalog.records:
        key = (record.vendor.casefold(), record.identifier.casefold())
        projection = qualifications.get(key)
        if not isinstance(projection, dict):
            raise DeviceCatalogIntegrityError("SQLite Selector qualification identity missing")
        level = projection.get("catalog_level")
        if (type(level) is not int or level not in (0, 1, 2, 3)
                or projection.get("catalog_level_state") != level_names[level]):
            raise DeviceCatalogIntegrityError("SQLite Selector qualification invariant mismatch")
        if projection.get("data_only_publication"):
            CatalogSqliteShadowRepository._validate_publication(record, projection)
        elif (projection.get("execution_authorized") is not False
              or projection.get("job_selectable") is not (level >= 2)
              or (level >= 2 and projection.get("state") != "SUPPORTED")
              or (level == 3 and not (projection.get("ppu_ready") or projection.get("socket_ready")))):
            raise DeviceCatalogIntegrityError("SQLite Selector qualification invariant mismatch")
        counts[str(level)] += 1
    return counts


_T = TypeVar("_T")
FileStamp = tuple[int, int, int, int, int]
DbStamp = tuple[FileStamp, FileStamp | None]


def _file_stamp(path: Path) -> FileStamp:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _db_stamp(path: Path) -> DbStamp:
    main = _file_stamp(path)
    try:
        wal = _file_stamp(path.with_name(path.name + "-wal"))
    except FileNotFoundError:
        wal = None
    return main, wal


class _VerifiedProductReads:
    """Keep one read connection and proof of its verified revision, not rows."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._path: Path | None = None
        self._connection: sqlite3.Connection | None = None
        self._verified: tuple[DbStamp, int, str, dict[str, int]] | None = None

    def _close(self) -> None:
        if self._connection is not None:
            self._connection.close()
        self._connection = self._path = self._verified = None

    def run(
        self, database_path: str, read: Callable[[sqlite3.Connection, str, dict[str, int]], _T],
    ) -> _T:
        if not isinstance(database_path, str) or not database_path.strip():
            raise DeviceCatalogIntegrityError("SQLite Selector database path is not configured")
        with self._lock:
            try:
                for _ in range(3):
                    path = Path(database_path).expanduser().resolve(strict=True)
                    stamp = _db_stamp(path)
                    # Discard the pager on filesystem changes, even same-inode edits.
                    # Never use the immutable URI option on a live Catalog.
                    if self._path != path or (self._verified is not None and self._verified[0] != stamp):
                        self._close()
                    if self._connection is None:
                        self._connection = sqlite3.connect(
                            path.as_uri() + "?mode=ro", uri=True, check_same_thread=False,
                        )
                        self._path = path
                        self._connection.execute("PRAGMA query_only = ON")
                        self._connection.create_function("catalog_casefold", 1, str.casefold, deterministic=True)
                    conn = self._connection
                    generation = conn.execute("PRAGMA data_version").fetchone()[0]
                    conn.execute("BEGIN")
                    active = conn.execute(
                        "SELECT revision_sha256 FROM active_catalog_revision WHERE singleton=1"
                    ).fetchone()
                    if active is None:
                        raise DeviceCatalogIntegrityError("SQLite Catalog has no published shadow revision")
                    revision = active[0]
                    key = stamp, generation, revision
                    proof = self._verified
                    if proof is not None and proof[:3] == key:
                        counts = proof[3]
                    else:
                        # Reuse the same full validator as other Product readers.
                        # Only a small level histogram is kept after this call.
                        CatalogSqliteShadowRepository._require_product_schema(conn)
                        if conn.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                            raise DeviceCatalogIntegrityError("SQLite Catalog structural integrity failure")
                        counts = _validated_counts(CatalogSqliteShadowRepository._read_revision(conn, revision))
                    result = read(conn, revision, counts)
                    conn.rollback()
                    if (conn.execute("PRAGMA data_version").fetchone()[0] == generation
                            and _db_stamp(path) == stamp
                            and Path(database_path).expanduser().resolve(strict=True) == path):
                        self._verified = (*key, counts)
                        return result
                    # Reopen to validate the newly observed state. Do not return
                    # rows where the verification epoch could have crossed a write.
                    self._close()
                raise DeviceCatalogIntegrityError("SQLite Catalog changed during Selector read")
            except DeviceCatalogIntegrityError:
                self._close()
                raise
            except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
                self._close()
                raise DeviceCatalogIntegrityError("SQLite Selector integrity failure") from exc


_reads = _VerifiedProductReads()

# Preserve DeviceCatalog.search_with_total matching, ranking and tie breakers.
# The verified Product schema only admits manufacturer_part_number identities,
# so its identifier_kind rank is constant. Use Python casefold, not SQLite's
# ASCII-only lower(). instr() treats percent and underscore as literal data.
_taxonomy = " || ' ' || ".join(
    "COALESCE(json_extract(record_json, '$." + field + "'), '')"
    for field in ("vendor", "family", "subfamily", "plasma_series", "base_device", "package")
)
_customer_fields = " || ' ' || ".join(
    "COALESCE(json_extract(profile_json, '$.record." + field + "'), '')"
    for field in ("vendor", "identifier", "family")
)
_record_cols = "record_json, qualification_json"


@dataclass(frozen=True)
class SelectorPage:
    revision: str
    catalog_size: int
    total_count: int
    rows: list[tuple[DeviceCatalogRecord, dict[str, Any], dict[str, Any] | None]]
    local_results: list[dict[str, Any]]


def _row(record_json: str, qualification_json: str) -> tuple[DeviceCatalogRecord, dict[str, Any]]:
    record = json.loads(record_json)
    record["cpu_architectures"] = tuple(record["cpu_architectures"])
    return DeviceCatalogRecord(**record), json.loads(qualification_json)


def _customer_results(conn: sqlite3.Connection, revision: str, query: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"""
        SELECT namespace, profile_json
        FROM controller_overlays AS overlay
        WHERE (namespace='user_catalog' OR (namespace='official_profile_link' AND NOT EXISTS (
            SELECT 1 FROM catalog_records AS official
            WHERE official.revision_sha256=? AND official.vendor_key=overlay.vendor_key
                AND official.icpn_key=overlay.icpn_key
        ))) AND (?='' OR instr(catalog_casefold({_customer_fields}),?)>0)
        ORDER BY namespace DESC, vendor_key, icpn_key LIMIT ?
        """,
        (revision, query.casefold(), query.casefold(), MAX_SEARCH_LIMIT),
    )
    entries = []
    for namespace, payload in rows:
        entry = json.loads(payload)
        if namespace == "official_profile_link":
            entry.update(ic_origin="CUSTOMER", profile_origin="CUSTOMER",
                         link_status="PENDING_OFFICIAL", verification="UNVERIFIED")
        entries.append(entry)
    return entries


def search_catalog(
    database_path: str, query: str, limit: int, offset: int, levels: tuple[int, ...],
) -> SelectorPage:
    if not isinstance(query, str):
        raise ValueError("query must be a string")
    if type(limit) is not int or not 1 <= limit <= MAX_SEARCH_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_SEARCH_LIMIT}")
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    if any(type(level) is not int or level not in (1, 2, 3) for level in levels):
        raise ValueError("public IC Selector levels must be a subset of 1,2,3")
    term = query.strip().casefold()

    def read(conn: sqlite3.Connection, revision: str, counts: dict[str, int]) -> SelectorPage:
        matches = []
        total = 0
        if term and levels:
            slots = ",".join("?" for _ in levels)
            where = f"""
                revision_sha256=? AND CAST(json_extract(qualification_json, '$.catalog_level') AS INTEGER) IN ({slots})
                AND NOT EXISTS (SELECT 1 FROM json_each(?) AS token
                    WHERE instr(icpn_key || ' ' || catalog_casefold({_taxonomy}), token.value)=0)
            """
            arguments = (revision, *levels, json.dumps(term.split()))
            total = conn.execute(f"SELECT count(*) FROM catalog_records WHERE {where}", arguments).fetchone()[0]
            if offset < total:
                # Sort identities, not the full JSON payloads that a deep offset skips.
                page = conn.execute(
                    f"""
                    WITH page_keys AS MATERIALIZED (
                        SELECT rowid AS row_key,
                            CASE WHEN icpn_key=? THEN 0
                                WHEN substr(icpn_key,1,length(?))=? THEN 1
                                WHEN instr(icpn_key,?)>0 THEN 2
                                WHEN instr(catalog_casefold({_taxonomy}),?)>0 THEN 3 ELSE 4 END AS rank,
                            length(json_extract(record_json,'$.identifier')) AS icpn_length,
                            icpn_key, vendor_key
                        FROM catalog_records WHERE {where}
                        ORDER BY rank, icpn_length, icpn_key, vendor_key
                        LIMIT ? OFFSET ?
                    )
                    SELECT c.record_json, c.qualification_json, (
                        SELECT overlay.profile_json FROM controller_overlays AS overlay
                        WHERE overlay.namespace='official_profile_link'
                          AND overlay.vendor_key=c.vendor_key AND overlay.icpn_key=c.icpn_key
                    )
                    FROM page_keys JOIN catalog_records AS c ON c.rowid=page_keys.row_key
                    ORDER BY page_keys.rank, page_keys.icpn_length, page_keys.icpn_key, page_keys.vendor_key
                    """,
                    (term, term, term, term, term, *arguments, limit, offset),
                ).fetchall()
                matches = [(*_row(record, qualification), json.loads(link) if link is not None else None)
                           for record, qualification, link in page]
        return SelectorPage(revision, sum(counts[str(level)] for level in levels), total,
                            matches, _customer_results(conn, revision, query))

    return _reads.run(database_path, read)


def catalog_level_counts(database_path: str) -> dict[str, int]:
    return _reads.run(database_path, lambda _conn, _revision, counts: dict(counts))


def resolve_catalog_icpn(
    database_path: str, vendor: str, icpn: str,
) -> tuple[str, DeviceCatalogRecord, dict[str, Any]] | None:
    vendor_key, icpn_key = vendor.strip().casefold(), icpn.strip().casefold()

    def read(conn: sqlite3.Connection, revision: str, _counts: dict[str, int]):
        row = conn.execute(
            f"SELECT {_record_cols} FROM catalog_records WHERE revision_sha256=? AND vendor_key=? AND icpn_key=?",
            (revision, vendor_key, icpn_key),
        ).fetchone()
        return (revision, *_row(*row)) if row else None

    return _reads.run(database_path, read)


def qualifications_for_icpn(database_path: str, icpn: str) -> list[dict[str, Any]]:
    """Every active qualification of one exact ICPN, whichever vendor names it."""
    def read(conn: sqlite3.Connection, revision: str, _counts: dict[str, int]):
        rows = conn.execute(
            "SELECT qualification_json FROM catalog_records WHERE revision_sha256=? AND icpn_key=?",
            (revision, icpn.casefold()),
        ).fetchall()
        return [json.loads(row[0]) for row in rows]

    return _reads.run(database_path, read)


def official_icpns(database_path: str, icpns: Iterable[str]) -> frozenset[str]:
    """Which of these exact ICPNs (as casefolded keys) the active revision holds."""
    keys = json.dumps(sorted({icpn.casefold() for icpn in icpns}))

    def read(conn: sqlite3.Connection, revision: str, _counts: dict[str, int]):
        return frozenset(row[0] for row in conn.execute(
            "SELECT DISTINCT icpn_key FROM catalog_records WHERE revision_sha256=? "
            "AND icpn_key IN (SELECT value FROM json_each(?))", (revision, keys)))

    return _reads.run(database_path, read)


def linked_customer_profiles(database_path: str) -> list[dict[str, Any]]:
    """Read customer-owned links without granting Job authority."""
    def read(conn: sqlite3.Connection, revision: str, _counts: dict[str, int]):
        rows = conn.execute(
            """
            SELECT overlay.profile_json, EXISTS (
                SELECT 1 FROM catalog_records AS official
                WHERE official.revision_sha256=? AND official.vendor_key=overlay.vendor_key
                    AND official.icpn_key=overlay.icpn_key)
            FROM controller_overlays AS overlay
            WHERE overlay.namespace='official_profile_link'
            ORDER BY overlay.vendor_key, overlay.icpn_key
            """, (revision,))
        return [{
            **json.loads(payload),
            "ic_origin": "OFFICIAL" if is_official else "CUSTOMER",
            "profile_origin": "CUSTOMER",
            "link_status": "ACTIVE" if is_official else "PENDING_OFFICIAL",
            "verification": "UNVERIFIED",
        } for payload, is_official in rows]

    return _reads.run(database_path, read)


def search_official_management(database_path: str, query: str) -> dict[str, Any]:
    """Preserve management's separate (vendor + ICPN + family) ordering/filter."""
    fields = " || ' ' || ".join(f"json_extract(record_json, '$.{key}')" for key in ("vendor", "identifier", "family"))
    where = f"revision_sha256=? AND instr(catalog_casefold({fields}),?)>0"

    def read(conn: sqlite3.Connection, revision: str, _counts: dict[str, int]):
        args = revision, query
        count = conn.execute(f"SELECT count(*) FROM catalog_records WHERE {where}", args).fetchone()[0]
        rows = conn.execute(
            f"SELECT {_record_cols} FROM catalog_records WHERE {where} ORDER BY ordinal LIMIT 100", args,
        )
        official = []
        for record_json, qualification_json in rows:
            record, qualification = _row(record_json, qualification_json)
            official.append({"vendor": record.vendor, "identifier": record.identifier,
                             "family": record.family, "source": record.source_authority,
                             "level": qualification["catalog_level"]})
        return {"revision": revision, "total_count": count, "official": official}

    return _reads.run(database_path, read)
