"""Manager-owned SQLite Catalog snapshots and data-only publication."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import os
import tempfile
import secrets
import shutil
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..device_catalog import (
    DeviceCatalog,
    DeviceCatalogIntegrityError,
    DeviceCatalogRecord,
)


# Product v5 is the only schema opened by Controller storage.
PRODUCT_SCHEMA_VERSION = 5
MAX_PROGRAMMING_PROFILES = 1024
MAX_PROFILE_SNAPSHOT_BYTES = 16384
_PROFILE_ID = re.compile(r"[0-9a-f]{32}\Z")
_ROUTE_ID = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


class ProgrammingProfileNotFound(DeviceCatalogIntegrityError):
    """No such (live) Controller-local Programming Profile or revision."""


class ProgrammingProfileConflict(DeviceCatalogIntegrityError):
    """The caller's expected revision is not the current one (no silent overwrite)."""


def _encoded(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: object) -> str:
    return hashlib.sha256(_encoded(value).encode("utf-8")).hexdigest()


def _identity(record: DeviceCatalogRecord) -> tuple[str, str]:
    return record.vendor.strip().casefold(), record.identifier.strip().casefold()


@dataclass(frozen=True)
class CatalogShadowSnapshot:
    revision_sha256: str
    catalog: DeviceCatalog
    qualifications: dict[tuple[str, str], dict[str, Any]]

    @property
    def size(self) -> int:
        return self.catalog.size




class CatalogSqliteShadowRepository:
    """Read and maintain the canonical Product v5 Catalog and local Profiles."""

    def __init__(self, database_path: Path) -> None:
        self.path = Path(database_path)

    @staticmethod
    def _require_product_schema(conn: sqlite3.Connection) -> None:
        if conn.execute("PRAGMA user_version").fetchone()[0] != PRODUCT_SCHEMA_VERSION:
            raise DeviceCatalogIntegrityError("unsupported product Catalog schema; clean replacement required")
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        expected = {"catalog_revisions", "catalog_records", "active_catalog_revision",
                    "catalog_audit_events", "controller_overlays", "sqlite_sequence",
                    "programming_profiles", "programming_profile_revisions"}
        if tables != expected:
            raise DeviceCatalogIntegrityError("unexpected or missing product Catalog tables")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger','view')").fetchone():
            raise DeviceCatalogIntegrityError("unexpected product Catalog schema objects")

    def is_product_database(self) -> bool:
        """Validate the configured Product schema before use."""
        with closing(self._ro()) as conn:
            self._require_product_schema(conn)
            return True

    @classmethod
    def _init_catalog_tables(cls, conn: sqlite3.Connection) -> None:
        conn.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS catalog_revisions (
                revision_sha256 TEXT PRIMARY KEY,
                source_revision_sha256 TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                row_count INTEGER NOT NULL CHECK (row_count >= 0)
            );
            CREATE TABLE IF NOT EXISTS catalog_records (
                revision_sha256 TEXT NOT NULL
                    REFERENCES catalog_revisions(revision_sha256),
                ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
                vendor_key TEXT NOT NULL,
                icpn_key TEXT NOT NULL,
                record_json TEXT NOT NULL,
                qualification_json TEXT,
                PRIMARY KEY (revision_sha256, ordinal),
                UNIQUE (revision_sha256, vendor_key, icpn_key)
            );
            CREATE TABLE IF NOT EXISTS active_catalog_revision (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                revision_sha256 TEXT NOT NULL
                    REFERENCES catalog_revisions(revision_sha256)
            );
            CREATE TABLE IF NOT EXISTS catalog_audit_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                actor TEXT NOT NULL,
                predecessor TEXT,
                revision_sha256 TEXT,
                detail TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS controller_overlays (
                namespace TEXT NOT NULL,
                vendor_key TEXT NOT NULL,
                icpn_key TEXT NOT NULL,
                profile_json TEXT NOT NULL,
                PRIMARY KEY(namespace, vendor_key, icpn_key)
            );
        """)
    @staticmethod
    def _metadata(catalog: DeviceCatalog) -> dict[str, Any]:
        return {
            "catalog_id": catalog.catalog_id,
            "catalog_version": catalog.catalog_version,
            "status": catalog.status,
            "source_count": catalog.source_count,
            "source_revision_sha256": catalog.revision_sha256,
        }

    @staticmethod
    def _fingerprint(
        metadata: dict[str, Any],
        rows: Iterable[tuple[str, str, str, str | None]],
    ) -> str:
        # Canonical sorted-key JSON is exactly {"metadata":...,"rows":[...]}.
        # Hash one row at a time to avoid retaining a second full Catalog JSON
        # string and its UTF-8 copy on the repeated product read path.
        digest = hashlib.sha256()
        digest.update(b'{"metadata":')
        digest.update(_encoded(metadata).encode("utf-8"))
        digest.update(b',"rows":[')
        for index, row in enumerate(rows):
            if index:
                digest.update(b",")
            digest.update(_encoded(row).encode("utf-8"))
        digest.update(b"]}")
        return digest.hexdigest()

    @staticmethod
    def _revision_header(conn: sqlite3.Connection, revision: str) -> tuple[dict[str, Any], int, str]:
        row = conn.execute(
            "SELECT metadata_json, row_count, source_revision_sha256 "
            "FROM catalog_revisions WHERE revision_sha256 = ?", (revision,)
        ).fetchone()
        if row is None:
            raise DeviceCatalogIntegrityError("missing SQLite Catalog revision")
        return json.loads(row[0]), row[1], row[2]

    @staticmethod
    def _revision_rows(conn: sqlite3.Connection, revision: str) -> sqlite3.Cursor:
        return conn.execute(
            "SELECT vendor_key, icpn_key, record_json, qualification_json "
            "FROM catalog_records WHERE revision_sha256 = ? ORDER BY ordinal",
            (revision,),
        )

    @classmethod
    def _verify_rows(
        cls, revision: str, header: tuple[dict[str, Any], int, str],
        read_rows: Callable[[], Iterable[tuple[str, str, str, str | None]]],
    ) -> Iterator[tuple[DeviceCatalogRecord, dict[str, Any]]]:
        """Yield each checked row. The revision is verified only once exhausted.

        The rows are read twice: nothing is parsed before the digest matches.
        Both reads must see the same data.
        """
        from ..catalog_product_projection import project_product_record, validate_product_qualification

        metadata, row_count, source_revision = header
        count = 0

        def counted() -> Iterator[tuple[str, str, str, str | None]]:
            nonlocal count
            for row in read_rows():
                count += 1
                yield row

        digest = cls._fingerprint(metadata, counted())
        if count != row_count or digest != revision:
            raise DeviceCatalogIntegrityError("SQLite Catalog snapshot digest/row count mismatch")
        seen: set[tuple[str, str]] = set()
        anchors: set[str] = set()
        family_anchors: set[str] = set()
        for vendor, icpn, record_json, qualification_json in read_rows():
            data = json.loads(record_json)
            data["cpu_architectures"] = tuple(data["cpu_architectures"])
            record = DeviceCatalogRecord(**data)
            key = _identity(record)
            if key != (vendor, icpn) or key in seen or record.icpn != record.identifier:
                raise DeviceCatalogIntegrityError("SQLite Catalog exact identity drift")
            seen.add(key)
            if qualification_json is None:
                raise DeviceCatalogIntegrityError("product Catalog qualification missing")
            value = json.loads(qualification_json)
            if value.get("execution_authorized") is not False:
                raise DeviceCatalogIntegrityError("SQLite Catalog must not authorize execution")
            if project_product_record(record) != record:
                raise DeviceCatalogIntegrityError("engineering provenance in product record")
            validate_product_qualification(record, value)
            if "product_display" not in value:
                raise DeviceCatalogIntegrityError("product Catalog display metadata missing")
            anchors.update(cfg["configuration_id"] for cfg in value["verified_configurations"]
                           if cfg.get("verification_type") == "PPU_SITE")
            if value.get("family_ready") is not None:
                family_anchors.add(value["family_ready"]["anchor_configuration_id"])
            yield record, value
        # A family-derived assertion must refer to a real direct PPU
        # configuration in the same approved immutable revision.
        if not family_anchors <= anchors:
            raise DeviceCatalogIntegrityError("product Family Ready anchor missing")
        if metadata.get("source_revision_sha256") != source_revision:
            raise DeviceCatalogIntegrityError("SQLite source revision drift")
        for name in ("catalog_id", "catalog_version", "status", "source_count"):
            metadata[name]  # KeyError: incomplete metadata is refused by the caller

    @classmethod
    def verified_rows(
        cls, conn: sqlite3.Connection, revision: str,
    ) -> Iterator[tuple[DeviceCatalogRecord, dict[str, Any]]]:
        """Fully verify a revision one row at a time, without holding it in memory."""
        if not conn.in_transaction:
            raise DeviceCatalogIntegrityError("row verification requires one read transaction")
        return cls._verify_rows(revision, cls._revision_header(conn, revision),
                                lambda: cls._revision_rows(conn, revision))

    @classmethod
    def _read_revision(
        cls,
        conn: sqlite3.Connection,
        revision: str,
    ) -> CatalogShadowSnapshot:
        """Verify and return the whole revision, for publication and export."""
        header = cls._revision_header(conn, revision)
        raw = cls._revision_rows(conn, revision).fetchall()
        records: list[DeviceCatalogRecord] = []
        qualifications: dict[tuple[str, str], dict[str, Any]] = {}
        for record, qualification in cls._verify_rows(revision, header, lambda: raw):
            records.append(record)
            qualifications[_identity(record)] = qualification
        metadata = header[0]
        catalog = DeviceCatalog(
            records,
            catalog_id=metadata["catalog_id"],
            catalog_version=metadata["catalog_version"],
            status=metadata["status"],
            revision_sha256=metadata["source_revision_sha256"],
            source_count=metadata["source_count"],
        )
        return CatalogShadowSnapshot(revision, catalog, qualifications)

    @classmethod
    def _write_product_artifact(cls, target: Path, metadata: dict[str, Any],
                                rows: list[tuple[str, str, str, str]], *, actor: str, action: str) -> str:
        revision = cls._fingerprint(metadata, rows)
        # Build and verify privately on the destination filesystem. A hard link
        # publishes the completed file without replacing an existing destination.
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".catalog-product-", dir=target.parent) as directory:
            candidate = Path(directory) / "catalog.sqlite3"
            with closing(sqlite3.connect(candidate)) as conn:
                cls._init_catalog_tables(conn)
                cls._init_profile_tables(conn)
                conn.execute(f"PRAGMA user_version = {PRODUCT_SCHEMA_VERSION}")
                conn.execute("INSERT INTO catalog_revisions VALUES (?,?,?,?)",
                             (revision, metadata["source_revision_sha256"], _encoded(metadata), len(rows)))
                conn.executemany("INSERT INTO catalog_records VALUES (?,?,?,?,?,?)",
                                 ((revision, index, *row) for index, row in enumerate(rows)))
                conn.execute("INSERT INTO active_catalog_revision VALUES (1,?)", (revision,))
                conn.execute("INSERT INTO catalog_audit_events(action,actor,predecessor,revision_sha256,detail) VALUES (?,?,?,?,?)",
                             (action, actor, None, revision, "validated product projection"))
                conn.commit()
            cls(candidate).read_product_snapshot(expected_revision=revision)
            try:
                os.link(candidate, target)
            except FileExistsError as exc:
                raise DeviceCatalogIntegrityError("product artifact target already exists") from exc
        return revision


    def seed_product_snapshot(self, artifact: Path, *, expected_revision: str, actor: str) -> str:
        """First install from a trusted artifact. Never overwrite any existing DB."""
        if not isinstance(actor, str) or not actor.strip():
            raise DeviceCatalogIntegrityError("publisher actor required")
        if self.path.exists():
            raise DeviceCatalogIntegrityError("product seed target already exists; clean replacement requires explicit authorization")
        source = self.__class__(artifact).read_product_snapshot(expected_revision=expected_revision)
        rows = [(*_identity(record), _encoded(asdict(record)), _encoded(source.qualifications[_identity(record)]))
                for record in source.catalog.records]
        metadata = self._metadata(source.catalog)
        if self._fingerprint(metadata, rows) != expected_revision:
            raise DeviceCatalogIntegrityError("product artifact canonical rows mismatch")
        return self._write_product_artifact(self.path, metadata, rows, actor=actor, action="PRODUCT_SEED")

    def read_product_snapshot(self, *, expected_revision: str) -> CatalogShadowSnapshot:
        """Verify an artifact against a revision supplied by trusted publication."""
        if not isinstance(expected_revision, str) or not _SHA256.fullmatch(expected_revision):
            raise DeviceCatalogIntegrityError("trusted expected product revision required")
        try:
            with closing(sqlite3.connect(f"file:{self.path.resolve().as_posix()}?mode=ro", uri=True)) as conn:
                conn.execute("PRAGMA query_only = ON")
                conn.execute("BEGIN")
                if conn.execute("PRAGMA user_version").fetchone()[0] != PRODUCT_SCHEMA_VERSION:
                    raise DeviceCatalogIntegrityError("unsupported product Catalog schema; clean replacement required")
                if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or conn.execute("PRAGMA foreign_key_check").fetchall():
                    raise DeviceCatalogIntegrityError("product Catalog database integrity failure")
                self._require_product_schema(conn)
                row = conn.execute("SELECT revision_sha256 FROM active_catalog_revision WHERE singleton=1").fetchone()
                if row is None or row[0] != expected_revision:
                    raise DeviceCatalogIntegrityError("product Catalog expected revision mismatch")
                return self._read_revision(conn, expected_revision)
        except (sqlite3.DatabaseError, ValueError, KeyError, TypeError) as exc:
            raise DeviceCatalogIntegrityError("product Catalog integrity failure") from exc

    def read_active(self) -> CatalogShadowSnapshot:
        if not self.path.is_file():
            raise DeviceCatalogIntegrityError("SQLite Catalog shadow database missing")
        try:
            with closing(sqlite3.connect(f"file:{self.path.resolve().as_posix()}?mode=ro", uri=True)) as conn:
                conn.execute("PRAGMA query_only = ON")
                conn.execute("BEGIN")
                self._require_product_schema(conn)
                row = conn.execute(
                    "SELECT revision_sha256 FROM active_catalog_revision WHERE singleton = 1"
                ).fetchone()
                if row is None:
                    raise DeviceCatalogIntegrityError("SQLite Catalog has no published shadow revision")
                return self._read_revision(conn, row[0])
        except (sqlite3.DatabaseError, ValueError, KeyError, TypeError) as exc:
            raise DeviceCatalogIntegrityError("SQLite Catalog shadow integrity failure") from exc

    def install_product_revision(self, artifact: Path, *, expected_revision: str,
                                 expected_parent: str, actor: str) -> str:
        """Install trusted official rows only; preserve local Profiles and overlays."""
        if not isinstance(actor, str) or not actor.strip() or not isinstance(expected_parent, str) or not _SHA256.fullmatch(expected_parent):
            raise DeviceCatalogIntegrityError("publisher actor and expected parent required")
        source = self.__class__(artifact).read_product_snapshot(expected_revision=expected_revision)
        metadata = self._metadata(source.catalog)
        rows = [(*_identity(record), _encoded(asdict(record)), _encoded(source.qualifications[_identity(record)]))
                for record in source.catalog.records]
        if self._fingerprint(metadata, rows) != expected_revision:
            raise DeviceCatalogIntegrityError("product artifact canonical rows mismatch")
        with closing(sqlite3.connect(self.path, timeout=10)) as conn, conn:
            self._require_product_schema(conn)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute("SELECT revision_sha256 FROM active_catalog_revision WHERE singleton=1").fetchone()
            if active is None:
                raise DeviceCatalogIntegrityError("no active product Catalog")
            current = self._read_revision(conn, active[0])
            if active[0] == expected_revision:
                return expected_revision
            if active[0] != expected_parent:
                raise DeviceCatalogIntegrityError("stale product Catalog parent")
            self._preserve_l3(current, source)
            if conn.execute("SELECT 1 FROM catalog_revisions WHERE revision_sha256=?", (expected_revision,)).fetchone() is None:
                conn.execute("INSERT INTO catalog_revisions VALUES (?,?,?,?)",
                             (expected_revision, source.catalog.revision_sha256, _encoded(metadata), len(rows)))
                conn.executemany("INSERT INTO catalog_records VALUES (?,?,?,?,?,?)",
                                 ((expected_revision, index, *row) for index, row in enumerate(rows)))
            self._read_revision(conn, expected_revision)
            conn.execute("UPDATE active_catalog_revision SET revision_sha256=? WHERE singleton=1", (expected_revision,))
            conn.execute("INSERT INTO catalog_audit_events(action,actor,predecessor,revision_sha256,detail) VALUES (?,?,?,?,?)",
                         ("PRODUCT_INSTALL", actor, active[0], expected_revision, "trusted product revision"))
        return expected_revision

    @staticmethod
    def _validate_publication(record: DeviceCatalogRecord, q: dict[str, Any]) -> None:
        """Validate source authority and the published, non-executable level projection."""
        if (not record.production_admitted or record.identifier_kind != "manufacturer_part_number"
                or not record.vendor or not record.identifier or not record.source_authority
                or not record.source_reference or not record.source_type):
            raise DeviceCatalogIntegrityError("exact ICPN or source authority missing")
        level = q.get("catalog_level")
        states = ("DISCOVERED", "PROGRAMMING_CANDIDATE", "PROGRAMMABLE", "PLASMA_VERIFIED")
        if (type(level) is not int or level not in range(4)
                or q.get("catalog_level_state") != states[level]
                or q.get("identity_state") != "IDENTIFIED"
                or q.get("execution_authorized") is not False
                or q.get("job_selectable") is not (level >= 2)
                or q.get("selector_visible") is not (level >= 1)
                or q.get("installed_runtime_attested") is not False
                or q.get("hardware_runtime_ready") is not False):
            raise DeviceCatalogIntegrityError("unsafe Catalog qualification projection")
        if level >= 1 and not (record.target_config or q.get("route_evidence")):
            raise DeviceCatalogIntegrityError("L1 requires a source-backed programming route")
        if level == 1 and not record.target_config and q.get("route_evidence") != record.source_reference:
            raise DeviceCatalogIntegrityError("L1 route evidence must match the admitted source")
        if level < 2:
            if (q.get("state") == "SUPPORTED" or q.get("provider") or q.get("programming")
                    or q.get("ppu_ready") or q.get("socket_ready") or q.get("verified_configurations")):
                raise DeviceCatalogIntegrityError("unqualified L1/L0 support claim")
            return
        provider, program = q.get("provider"), q.get("programming")
        evidence = q.get("publication_evidence")
        if (q.get("state") != "SUPPORTED" or not q.get("reviewed")
                or not isinstance(provider, dict) or not isinstance(program, dict)
                or not isinstance(evidence, dict)
                or evidence.get("exact_icpn") != record.identifier
                or evidence.get("manufacturer") != record.vendor
                or evidence.get("source_authority") != record.source_authority
                or evidence.get("source_reference") != record.source_reference
                or not isinstance(evidence.get("source_sha256"), str)
                or len(evidence["source_sha256"]) != 64
                or any(ch not in "0123456789abcdef" for ch in evidence["source_sha256"])
                or provider.get("provider_id") != evidence.get("provider_id")
                or provider.get("version") != evidence.get("provider_version")
                or not provider.get("source_commit")
                or provider.get("target_config") != record.target_config
                or not provider.get("flash_driver")
                or program.get("programming_profile_id") != evidence.get("profile_id")):
            raise DeviceCatalogIntegrityError("L2 lacks exact pinned Provider/Profile evidence")
        operations = q.get("operations")
        if not isinstance(operations, dict) or any(
            not isinstance(operations.get(op), dict) or operations[op].get("state") != "SUPPORTED"
            for op in ("erase", "program", "read", "verify")
        ):
            raise DeviceCatalogIntegrityError("L2 operation scope incomplete")
        geometry = program.get("flash_geometry")
        if not isinstance(geometry, dict) or not program.get("memory_geometry_profile_id"):
            raise DeviceCatalogIntegrityError("L2 geometry/Profile missing")
        try:
            size = geometry["main_flash_size_bytes"]
            write = geometry["program_unit_bytes"]
            start = int(geometry["main_flash_start"], 0)
            valid = all(type(n) is int and n > 0 for n in (size, write)) and start >= 0
            if geometry.get("erase_unit") == "sector" and geometry.get("program_unit") == "iap_copy":
                # ROM IAP uses fixed sector numbers, not STM32 FLASH_CR encodings.
                # Keep the physical numbering when the qualified range reserves sector zero.
                erase = geometry["erase_unit_bytes"]
                variants = geometry["variants"]
                valid = (valid and type(erase) is int and erase > 0 and erase % write == 0
                         and isinstance(variants, list) and len(variants) == 1
                         and variants[0]["bank_mode"] == "single"
                         and start % erase == 0 and size % erase == 0)
                sectors = variants[0]["sectors"]
                valid = (valid and isinstance(sectors, list) and len(sectors) == size // erase
                         and all(type(sector[name]) is int
                                 for sector in sectors for name in ("size_bytes", "bank", "logical_index"))
                         and all(sector == {
                             "address": f"0x{start + index * erase:08X}", "size_bytes": erase,
                             "bank": 1, "logical_index": start // erase + index,
                         } for index, sector in enumerate(sectors)))
            elif geometry.get("erase_unit") == "sector":
                variants = geometry["variants"]
                valid = valid and isinstance(variants, list) and bool(variants)
                valid = valid and len({v["bank_mode"] for v in variants}) == len(variants)
                for variant in variants:
                    sectors = variant["sectors"]
                    address = start
                    valid = valid and variant["bank_mode"] in ("single", "dual")
                    valid = valid and isinstance(sectors, list) and bool(sectors)
                    for index, sector in enumerate(sectors):
                        unit = sector["size_bytes"]
                        encoding = sector["hardware_sector_encoding"]
                        bank = sector["bank"]
                        valid = valid and type(unit) is int and unit > 0 and unit % write == 0
                        valid = valid and int(sector["address"], 0) == address
                        valid = valid and sector["logical_index"] == index
                        valid = valid and type(bank) is int and bank in (1, 2)
                        valid = valid and (bank == 1 if variant["bank_mode"] == "single" else True)
                        valid = valid and type(encoding) is int and encoding >= 0
                        valid = valid and sector["flash_cr_snb_bits"] == encoding << 3
                        valid = valid and type(sector["protection_bit"]) is int
                        address += unit
                    valid = valid and address == start + size
            elif geometry.get("erase_unit") == "page" and "variants" in geometry:
                from plasma_web.catalog_product_projection import project_page_bank_variants
                valid = valid and project_page_bank_variants(geometry) == geometry["variants"]
            else:
                pages = geometry["page_count"]
                erase = geometry["erase_unit_bytes"]
                valid = valid and all(type(n) is int and n > 0 for n in (pages, erase))
                valid = valid and size == pages * erase and erase % write == 0
        except (KeyError, TypeError, ValueError, IndexError, DeviceCatalogIntegrityError):
            valid = False
        if not valid:
            raise DeviceCatalogIntegrityError("invalid L2 flash geometry")
        if level == 3 and not (q.get("ppu_ready") or q.get("socket_ready")):
            raise DeviceCatalogIntegrityError("L3 physical evidence missing")
        if level == 2 and (q.get("ppu_ready") or q.get("socket_ready")
                           or q.get("verified_configurations") or q.get("family_ready")
                           or q.get("physical_programming_qualified")
                           or q.get("ppu_readiness_source")):
            raise DeviceCatalogIntegrityError("L2 cannot claim physical qualification")

    def rollback(self, revision: str, *, actor: str) -> None:
        if not actor.strip():
            raise DeviceCatalogIntegrityError("rollback actor required")
        with sqlite3.connect(self.path, timeout=10) as conn:
            self._require_product_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute("SELECT revision_sha256 FROM active_catalog_revision WHERE singleton=1").fetchone()
            if previous is None:
                raise DeviceCatalogIntegrityError("no active Catalog revision")
            target = self._read_revision(conn, revision)
            current = self._read_revision(conn, previous[0])
            self._preserve_l3(current, target)
            conn.execute("UPDATE active_catalog_revision SET revision_sha256=? WHERE singleton=1", (revision,))
            conn.execute("INSERT INTO catalog_audit_events(action,actor,predecessor,revision_sha256,detail) VALUES (?,?,?,?,?)",
                         ("ROLLBACK", actor, previous[0], revision, "validated snapshot"))

    @staticmethod
    def _preserve_l3(current: CatalogShadowSnapshot, target: CatalogShadowSnapshot) -> None:
        current_records = {_identity(row): row for row in current.catalog.records}
        target_records = {_identity(row): row for row in target.catalog.records}
        if any(
            target.qualifications.get(key) != qualification
            or target_records.get(key) != current_records.get(key)
            for key, qualification in current.qualifications.items()
            if qualification.get("catalog_level") == 3
        ):
            raise DeviceCatalogIntegrityError("L3 revision requires separately authorized revocation")

    def put_local_profile(self, namespace: str, manufacturer: str, exact_icpn: str,
                          profile: dict[str, Any], *, actor: str) -> None:
        if not all(isinstance(x, str) and x.strip() for x in (namespace, manufacturer, exact_icpn, actor)):
            raise DeviceCatalogIntegrityError("local namespace, identity and actor required")
        if (not isinstance(profile, dict) or not profile.get("profile_id")
                or profile.get("official") is not False or profile.get("execution_authorized") is not False
                or profile.get("catalog_level") not in (None, 0, 1)
                or profile.get("job_selectable") is True
                or profile.get("state") == "SUPPORTED"
                or profile.get("installed_runtime_attested") is True
                or profile.get("hardware_runtime_ready") is True):
            raise DeviceCatalogIntegrityError("local Profile cannot claim official L2 or execution")
        with sqlite3.connect(self.path, timeout=10) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR REPLACE INTO controller_overlays VALUES (?,?,?,?)",
                         (namespace, manufacturer.casefold(), exact_icpn.casefold(), _encoded(profile)))
            conn.execute("INSERT INTO catalog_audit_events(action,actor,predecessor,revision_sha256,detail) VALUES (?,?,?,?,?)",
                         ("LOCAL_PROFILE", actor, None, None, namespace))

    def get_local_profile(self, namespace: str, manufacturer: str, exact_icpn: str) -> dict[str, Any] | None:
        with sqlite3.connect(self.path) as conn:
            row = conn.execute("SELECT profile_json FROM controller_overlays WHERE namespace=? AND vendor_key=? AND icpn_key=?",
                               (namespace, manufacturer.casefold(), exact_icpn.casefold())).fetchone()
        return json.loads(row[0]) if row else None

    def local_records(self) -> list[dict[str, Any]]:
        """Controller-owned records remain outside immutable official snapshots."""
        with sqlite3.connect(self.path) as conn:
            self._require_product_schema(conn)
            rows = conn.execute("SELECT profile_json FROM controller_overlays WHERE namespace='user_catalog' ORDER BY vendor_key,icpn_key").fetchall()
        return [json.loads(row[0]) for row in rows]

    def linked_customer_profiles(self) -> list[dict[str, Any]]:
        """Customer-owned links, read through the Selector's verified connection."""
        from ..catalog_sqlite_selector import linked_customer_profiles
        return linked_customer_profiles(str(self.path))

    def link_local_to_official(
        self, vendor: str, icpn: str, *, expected_local_revision: int,
        confirmed_same_ic: bool, actor: str,
    ) -> dict[str, Any]:
        """Link an intact Customer Profile to an already-published Official IC.

        Identity and qualification stay owned by the active Official revision.
        This transaction never grants the Customer Profile Job authorization.
        """
        if (not all(isinstance(x, str) and x.strip() for x in (vendor, icpn, actor))
                or type(expected_local_revision) is not int or expected_local_revision <= 0
                or confirmed_same_ic is not True):
            raise DeviceCatalogIntegrityError(
                "explicit same-IC confirmation and current Local revision required"
            )
        key = (vendor.strip().casefold(), icpn.strip().casefold())
        with sqlite3.connect(self.path, timeout=10) as conn:
            self._require_product_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT profile_json FROM controller_overlays "
                "WHERE namespace='user_catalog' AND vendor_key=? AND icpn_key=?", key
            ).fetchone()
            if current is None:
                raise DeviceCatalogIntegrityError("customer Local record not found; reload before linking")
            local = json.loads(current[0])
            if local.get("revision") != expected_local_revision:
                raise DeviceCatalogIntegrityError("customer Local record revision changed; reload before linking")
            record = local.get("record", {})
            if (str(record.get("vendor", "")).casefold(),
                    str(record.get("identifier", "")).casefold()) != key:
                raise DeviceCatalogIntegrityError("customer Local identity does not match stored key")
            if not isinstance(local.get("profile"), dict) or not local["profile"].get("profile_id"):
                raise DeviceCatalogIntegrityError("customer Profile is incomplete; link refused")
            if conn.execute(
                "SELECT 1 FROM controller_overlays WHERE namespace='official_profile_link' "
                "AND vendor_key=? AND icpn_key=?", key
            ).fetchone():
                raise DeviceCatalogIntegrityError("Official IC already has a customer Profile link")
            active = conn.execute(
                "SELECT revision_sha256 FROM active_catalog_revision WHERE singleton=1"
            ).fetchone()
            if active is None:
                raise DeviceCatalogIntegrityError("no active Official Catalog")
            snapshot = self._read_revision(conn, active[0])
            official = snapshot.catalog.resolve(vendor, icpn)
            if official is None:
                raise DeviceCatalogIntegrityError(
                    "the same exact ICPN must be published as an Official IC before linking"
                )
            # Never copy a customer-supplied Level or Provider over the Official
            # identity. Preserve the entire previous local record and Profile.
            linked = {
                **local,
                "origin": "CUSTOMER",
                "verification": "UNVERIFIED",
                "official_link": {
                    "manufacturer": official.vendor,
                    "exact_icpn": official.identifier,
                    "source_authority": official.source_authority,
                    "official_revision_at_link": active[0],
                },
            }
            conn.execute(
                "INSERT INTO controller_overlays(namespace,vendor_key,icpn_key,profile_json) "
                "VALUES ('official_profile_link',?,?,?)", (*key, _encoded(linked))
            )
            removed = conn.execute(
                "DELETE FROM controller_overlays WHERE namespace='user_catalog' "
                "AND vendor_key=? AND icpn_key=?", key
            )
            if removed.rowcount != 1:
                raise DeviceCatalogIntegrityError("customer Local record changed during link")
            detail = _encoded({
                "manufacturer": official.vendor,
                "exact_icpn": official.identifier,
                "local_revision": expected_local_revision,
                "profile_id": local["profile"]["profile_id"],
                "preserved_source_sha256": _digest(local),
                "link_namespace": "official_profile_link",
            })
            conn.execute(
                "INSERT INTO catalog_audit_events(action,actor,predecessor,revision_sha256,detail) "
                "VALUES (?,?,?,?,?)",
                ("LOCAL_LINK_OFFICIAL", actor, active[0], None, detail),
            )
        return {
            "manufacturer": official.vendor,
            "exact_icpn": official.identifier,
            "ic_origin": "OFFICIAL",
            "profile_origin": "CUSTOMER",
            "link_status": "ACTIVE",
            "local_revision": expected_local_revision,
            "profile_id": local["profile"]["profile_id"],
        }

    def delete_local_record(self, vendor: str, icpn: str, *, actor: str) -> None:
        if not all(isinstance(value, str) and value.strip() for value in (vendor, icpn, actor)):
            raise DeviceCatalogIntegrityError("local identity and actor required")
        with sqlite3.connect(self.path, timeout=10) as conn:
            self._require_product_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute("DELETE FROM controller_overlays WHERE namespace='user_catalog' AND vendor_key=? AND icpn_key=?", (vendor.casefold(), icpn.casefold()))
            if cursor.rowcount != 1:
                raise DeviceCatalogIntegrityError("local exact ICPN not found")
            conn.execute("INSERT INTO catalog_audit_events(action,actor,predecessor,revision_sha256,detail) VALUES (?,?,?,?,?)", ("LOCAL_DELETE", actor, None, None, f"{vendor.casefold()}:{icpn.casefold()}"))

    def save_local_records(self, entries: list[dict[str, Any]], *, actor: str, dry_run: bool = False) -> list[dict[str, Any]]:
        """Persist LOCAL identities independently from same-key Official records."""
        if not actor.strip() or not entries or len(entries) > 1000:
            raise DeviceCatalogIntegrityError("actor and 1-1000 local records required")
        prepared = []
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("record"), dict):
                raise DeviceCatalogIntegrityError("local record must be an object")
            record = entry["record"]
            profile = entry.get("profile", {})
            if (not isinstance(profile, dict) or not isinstance(record.get("vendor"), str)
                    or not isinstance(record.get("identifier"), str)
                    or not record["vendor"].strip() or not record["identifier"].strip()
                    or len(record["vendor"]) > 128 or len(record["identifier"]) > 128
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+/-]*", record["identifier"])):
                raise DeviceCatalogIntegrityError("invalid local identity or Profile")
            if set(record) - {"vendor", "identifier", "family", "package", "flash_size"}:
                raise DeviceCatalogIntegrityError("unsupported local record field")
            if (set(profile) - {"profile_id", "provider_id", "operations", "flash_geometry", "source_evidence"}
                    or not isinstance(profile.get("profile_id"), str) or not profile["profile_id"].strip()
                    or not isinstance(profile.get("provider_id", ""), str)
                    or not isinstance(profile.get("operations", []), list)
                    or any(op not in ("erase", "program", "verify", "read") for op in profile.get("operations", []))
                    or not isinstance(profile.get("source_evidence", []), list)
                    or any(not isinstance(item, str) for item in profile.get("source_evidence", []))):
                raise DeviceCatalogIntegrityError("unsupported local Profile or Evidence field")
            forbidden = {"catalog_level", "job_selectable", "execution_authorized", "official", "state", "supported", "qualification", "publication_evidence", "installed_runtime_attested", "hardware_runtime_ready"}
            if forbidden.intersection(record) or forbidden.intersection(profile):
                raise DeviceCatalogIntegrityError("local data cannot claim official qualification or execution")
            geometry = profile.get("flash_geometry")
            if geometry is not None:
                if not isinstance(geometry, dict):
                    raise DeviceCatalogIntegrityError("invalid local flash geometry")
                try:
                    size, pages, erase, write = (geometry[k] for k in ("main_flash_size_bytes", "page_count", "erase_unit_bytes", "program_unit_bytes"))
                    valid = all(type(n) is int and n > 0 for n in (size, pages, erase, write)) and size == pages * erase and erase % write == 0
                except KeyError:
                    valid = False
                if not valid:
                    raise DeviceCatalogIntegrityError("invalid local flash geometry")
            key = (record["vendor"].strip().casefold(), record["identifier"].strip().casefold())
            if key in seen:
                raise DeviceCatalogIntegrityError("duplicate exact ICPN in import")
            seen.add(key)
            prepared.append((key, {"record": {"vendor": record["vendor"].strip(), "identifier": record["identifier"].strip(), "family": str(record.get("family", "")), "package": str(record.get("package", "")), "flash_size": str(record.get("flash_size", ""))}, "profile": profile}))
        with sqlite3.connect(self.path, timeout=10) as conn:
            self._require_product_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute("SELECT revision_sha256 FROM active_catalog_revision WHERE singleton=1").fetchone()
            if active is None:
                raise DeviceCatalogIntegrityError("no active official Catalog revision")
            output = []
            for key, data in prepared:
                if conn.execute(
                    "SELECT 1 FROM controller_overlays WHERE namespace='official_profile_link' "
                    "AND vendor_key=? AND icpn_key=?", key
                ).fetchone():
                    raise DeviceCatalogIntegrityError(
                        "customer Profile already linked to Official IC; duplicate Local identity refused"
                    )
                old = conn.execute("SELECT profile_json FROM controller_overlays WHERE namespace='user_catalog' AND vendor_key=? AND icpn_key=?", key).fetchone()
                previous = json.loads(old[0]) if old else None
                unchanged = bool(previous and previous["record"] == data["record"] and previous["profile"] == data["profile"])
                revision = previous.get("revision", 0) if unchanged else (previous.get("revision", 0) if previous else 0) + 1
                value = {**data, "revision": revision, "origin": "LOCAL", "verification": "UNVERIFIED"}
                output.append({**value, "change": "UNCHANGED" if unchanged else "UPDATED" if old else "ADDED"})
                if not dry_run and not unchanged:
                    conn.execute("INSERT OR REPLACE INTO controller_overlays VALUES ('user_catalog',?,?,?)", (*key, _encoded(value)))
                    conn.execute("INSERT INTO catalog_audit_events(action,actor,predecessor,revision_sha256,detail) VALUES (?,?,?,?,?)", ("LOCAL_SAVE", actor, None, active[0], f"{key[0]}:{key[1]}:r{revision}"))
        return output

    # ------------------------------------------------ Programming Profiles
    #
    # Controller-local Programming Profile v2 configurations: a separate
    # authority from the Official Catalog in the same database. Official
    # Publication and Rollback only touch catalog_* rows and the active
    # revision pointer, so they never rewrite, roll back or delete a Profile.
    # A Profile names its IC by the stable Exact ICPN, never a revision row.
    # Every save is a new immutable revision; delete only marks the Profile,
    # so a Batch, Receipt or Recovery can always read the snapshot it ran.

    @staticmethod
    def _init_profile_tables(conn: sqlite3.Connection) -> None:
        conn.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS programming_profiles (
                profile_id TEXT PRIMARY KEY CHECK (length(profile_id) = 32),
                exact_icpn TEXT NOT NULL CHECK (length(exact_icpn) BETWEEN 1 AND 96),
                icpn_key TEXT NOT NULL,
                current_revision INTEGER NOT NULL CHECK (current_revision >= 1),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                deleted_at TEXT,
                FOREIGN KEY (profile_id, current_revision)
                    REFERENCES programming_profile_revisions(profile_id, revision)
                    DEFERRABLE INITIALLY DEFERRED
            );
            CREATE TABLE IF NOT EXISTS programming_profile_revisions (
                profile_id TEXT NOT NULL
                    REFERENCES programming_profiles(profile_id) DEFERRABLE INITIALLY DEFERRED,
                revision INTEGER NOT NULL CHECK (revision >= 1),
                display_name TEXT NOT NULL CHECK (length(display_name) BETWEEN 1 AND 96),
                base_route_id TEXT NOT NULL,
                snapshot_json TEXT NOT NULL,
                snapshot_sha256 TEXT NOT NULL CHECK (length(snapshot_sha256) = 64),
                actor TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (profile_id, revision)
            );
            CREATE INDEX IF NOT EXISTS programming_profiles_icpn
                ON programming_profiles(icpn_key);
        """)

    @staticmethod
    def _has_profile_tables(conn: sqlite3.Connection) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='programming_profiles'"
        ).fetchone() is not None

    @staticmethod
    def _profile_input(display_name: object, base_route_id: object, snapshot_json: object,
                       snapshot_sha256: object, actor: object) -> None:
        if (not isinstance(display_name, str) or not 0 < len(display_name.strip()) <= 96
                or display_name != display_name.strip()
                or any(ord(ch) < 32 for ch in display_name)
                or not isinstance(base_route_id, str) or not _ROUTE_ID.fullmatch(base_route_id)
                or not isinstance(snapshot_json, str)
                or not 0 < len(snapshot_json.encode("utf-8")) <= MAX_PROFILE_SNAPSHOT_BYTES
                or not isinstance(snapshot_sha256, str) or not _SHA256.fullmatch(snapshot_sha256)
                or hashlib.sha256(snapshot_json.encode("utf-8")).hexdigest() != snapshot_sha256
                or not isinstance(actor, str) or not actor.strip()):
            raise DeviceCatalogIntegrityError("invalid Programming Profile record")

    @staticmethod
    def _profile_view(head: tuple, row: tuple) -> dict[str, Any]:
        profile_id, exact_icpn, current, created_at, updated_at, deleted_at = head
        revision, display_name, base_route_id, snapshot_json, snapshot_sha256, revised_at = row
        return {"profile_id": profile_id, "exact_icpn": exact_icpn, "revision": revision,
                "current_revision": current, "display_name": display_name,
                "base_route_id": base_route_id, "snapshot_json": snapshot_json,
                "snapshot_sha256": snapshot_sha256, "created_at": created_at,
                "updated_at": updated_at, "revised_at": revised_at, "deleted_at": deleted_at}

    _HEAD = ("SELECT profile_id,exact_icpn,current_revision,created_at,updated_at,deleted_at "
             "FROM programming_profiles")
    _REVISION = ("SELECT revision,display_name,base_route_id,snapshot_json,snapshot_sha256,"
                 "created_at FROM programming_profile_revisions WHERE profile_id=? AND revision=?")

    def _ro(self) -> sqlite3.Connection:
        return sqlite3.connect(f"file:{self.path.resolve().as_posix()}?mode=ro", uri=True)

    def programming_profiles(self, exact_icpn: str | None = None) -> list[dict[str, Any]]:
        """Current revision of every live Profile (optionally one Exact ICPN)."""
        if not self.path.is_file():
            raise DeviceCatalogIntegrityError("SQLite Catalog database missing")
        with closing(self._ro()) as conn:
            if not self._has_profile_tables(conn):
                return []  # a v3 database: no Profile was ever saved
            query, args = self._HEAD + " WHERE deleted_at IS NULL", ()
            if exact_icpn is not None:
                query, args = query + " AND icpn_key=?", (exact_icpn.strip().casefold(),)
            heads = conn.execute(query + " ORDER BY created_at, profile_id", args).fetchall()
            return [self._profile_view(head, conn.execute(
                self._REVISION, (head[0], head[2])).fetchone()) for head in heads]

    def programming_profile(self, profile_id: str, revision: int | None = None) -> dict[str, Any]:
        """One Profile: its current revision, or any historical revision
        (also of a deleted Profile, so history stays traceable)."""
        if not isinstance(profile_id, str) or not _PROFILE_ID.fullmatch(profile_id) or (
                revision is not None and (type(revision) is not int or revision < 1)):
            raise ProgrammingProfileNotFound("Programming Profile not found")
        if not self.path.is_file():
            raise DeviceCatalogIntegrityError("SQLite Catalog database missing")
        with closing(self._ro()) as conn:
            head = (conn.execute(self._HEAD + " WHERE profile_id=?", (profile_id,)).fetchone()
                    if self._has_profile_tables(conn) else None)
            if head is None or (revision is None and head[5] is not None):
                raise ProgrammingProfileNotFound("Programming Profile not found")
            row = conn.execute(self._REVISION, (profile_id, revision or head[2])).fetchone()
            if row is None:
                raise ProgrammingProfileNotFound("Programming Profile revision not found")
            return self._profile_view(head, row)

    def programming_profile_revisions(self, profile_id: str) -> list[dict[str, Any]]:
        current = self.programming_profile(profile_id)
        with closing(self._ro()) as conn:
            rows = conn.execute(
                "SELECT revision,display_name,base_route_id,snapshot_sha256,created_at "
                "FROM programming_profile_revisions WHERE profile_id=? ORDER BY revision",
                (current["profile_id"],)).fetchall()
        return [dict(zip(("revision", "display_name", "base_route_id", "snapshot_sha256",
                          "created_at"), row)) for row in rows]

    def _write_profile(self, profile_id: str | None, *, expected_revision: int | None,
                       exact_icpn: str | None, display_name: str, base_route_id: str,
                       snapshot_json: str, snapshot_sha256: str, actor: str) -> dict[str, Any]:
        self._profile_input(display_name, base_route_id, snapshot_json, snapshot_sha256, actor)
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        with closing(sqlite3.connect(self.path, timeout=10)) as conn:
            self._require_product_schema(conn)
            conn.execute("PRAGMA foreign_keys = ON")
            try:
                conn.execute("BEGIN IMMEDIATE")
                if profile_id is None:
                    if (not isinstance(exact_icpn, str) or not 0 < len(exact_icpn.strip()) <= 96
                            or exact_icpn != exact_icpn.strip()):
                        raise DeviceCatalogIntegrityError("invalid Programming Profile record")
                    live = conn.execute("SELECT COUNT(*) FROM programming_profiles "
                                        "WHERE deleted_at IS NULL").fetchone()[0]
                    if live >= MAX_PROGRAMMING_PROFILES:
                        raise DeviceCatalogIntegrityError("Programming Profile limit reached")
                    profile_id, revision, action = secrets.token_hex(16), 1, "PROFILE_CREATE"
                    conn.execute(
                        "INSERT INTO programming_profiles(profile_id,exact_icpn,icpn_key,"
                        "current_revision,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                        (profile_id, exact_icpn, exact_icpn.casefold(), revision, now, now))
                else:
                    head = conn.execute(self._HEAD + " WHERE profile_id=? AND deleted_at IS NULL",
                                        (profile_id,)).fetchone()
                    if head is None:
                        raise ProgrammingProfileNotFound("Programming Profile not found")
                    if expected_revision != head[2]:
                        raise ProgrammingProfileConflict("Programming Profile revision conflict")
                    revision, action = head[2] + 1, "PROFILE_UPDATE"
                    conn.execute("UPDATE programming_profiles SET current_revision=?, updated_at=? "
                                 "WHERE profile_id=?", (revision, now, profile_id))
                conn.execute(
                    "INSERT INTO programming_profile_revisions VALUES (?,?,?,?,?,?,?,?)",
                    (profile_id, revision, display_name, base_route_id, snapshot_json,
                     snapshot_sha256, actor, now))
                conn.execute("INSERT INTO catalog_audit_events(action,actor,predecessor,"
                             "revision_sha256,detail) VALUES (?,?,?,?,?)",
                             (action, actor, None, None, f"{profile_id}:r{revision}:{snapshot_sha256}"))
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return self.programming_profile(profile_id)

    def create_programming_profile(self, *, exact_icpn: str, display_name: str,
                                   base_route_id: str, snapshot_json: str,
                                   snapshot_sha256: str, actor: str) -> dict[str, Any]:
        return self._write_profile(None, expected_revision=None, exact_icpn=exact_icpn,
                                   display_name=display_name, base_route_id=base_route_id,
                                   snapshot_json=snapshot_json,
                                   snapshot_sha256=snapshot_sha256, actor=actor)

    def update_programming_profile(self, profile_id: str, *, expected_revision: int,
                                   display_name: str, base_route_id: str, snapshot_json: str,
                                   snapshot_sha256: str, actor: str) -> dict[str, Any]:
        """A new revision, only on top of the revision the caller edited."""
        if not isinstance(profile_id, str) or not _PROFILE_ID.fullmatch(profile_id):
            raise ProgrammingProfileNotFound("Programming Profile not found")
        if type(expected_revision) is not int:
            raise ProgrammingProfileConflict("Programming Profile revision conflict")
        return self._write_profile(profile_id, expected_revision=expected_revision,
                                   exact_icpn=None, display_name=display_name,
                                   base_route_id=base_route_id, snapshot_json=snapshot_json,
                                   snapshot_sha256=snapshot_sha256, actor=actor)

    def delete_programming_profile(self, profile_id: str, *, expected_revision: int,
                                   actor: str) -> None:
        """Retire a Profile from selection; every revision stays readable."""
        if not isinstance(profile_id, str) or not _PROFILE_ID.fullmatch(profile_id):
            raise ProgrammingProfileNotFound("Programming Profile not found")
        if not isinstance(actor, str) or not actor.strip():
            raise DeviceCatalogIntegrityError("actor required")
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        with closing(sqlite3.connect(self.path, timeout=10)) as conn:
            self._require_product_schema(conn)
            try:
                conn.execute("BEGIN IMMEDIATE")
                head = conn.execute(self._HEAD + " WHERE profile_id=? AND deleted_at IS NULL",
                                    (profile_id,)).fetchone()
                if head is None:
                    raise ProgrammingProfileNotFound("Programming Profile not found")
                if type(expected_revision) is not int or expected_revision != head[2]:
                    raise ProgrammingProfileConflict("Programming Profile revision conflict")
                conn.execute("UPDATE programming_profiles SET deleted_at=?, updated_at=? "
                             "WHERE profile_id=?", (now, now, profile_id))
                conn.execute("INSERT INTO catalog_audit_events(action,actor,predecessor,"
                             "revision_sha256,detail) VALUES (?,?,?,?,?)",
                             ("PROFILE_DELETE", actor, None, None, f"{profile_id}:r{head[2]}"))
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    # -------------------------------------------------------- backup / restore
    @staticmethod
    def _verify_database(conn: sqlite3.Connection) -> None:
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok" \
                or conn.execute("PRAGMA foreign_key_check").fetchall():
            raise DeviceCatalogIntegrityError("SQLite Catalog backup integrity failure")
        CatalogSqliteShadowRepository._require_product_schema(conn)
        for (revision,) in conn.execute("SELECT revision_sha256 FROM catalog_revisions"):
            CatalogSqliteShadowRepository._read_revision(conn, revision)

    def backup_to(self, target: Path) -> str:
        """Consistent offline backup artifact, no overwrite, with complete file digest.

        Retain the returned digest in trusted operator custody, independently of
        the backup being restored. The digest does not authenticate its author.
        """
        target = Path(target)
        if target.exists():
            raise DeviceCatalogIntegrityError("backup target already exists")
        with tempfile.TemporaryDirectory(prefix=".catalog-backup-", dir=target.parent) as directory:
            candidate = Path(directory) / "backup.sqlite3"
            with closing(self._ro()) as source, closing(sqlite3.connect(candidate)) as copy:
                source.backup(copy)
                self._verify_database(copy)
                # The complete file, not a WAL sidecar, is the recovery artifact.
                copy.execute("PRAGMA journal_mode=DELETE")
            with candidate.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            try:
                os.link(candidate, target)
            except FileExistsError as exc:
                raise DeviceCatalogIntegrityError("backup target already exists") from exc
        return digest

    def restore_from(self, source: Path, *, actor: str, expected_backup_sha256: str | None = None) -> None:
        """Restore a trusted backup. Product recovery is a local OS/operator action.

        The expected complete-file digest must be obtained from the trusted
        backup operation, not calculated from an untrusted file on receipt.
        A private copy prevents path replacement and WAL sidecar substitution
        after validation. The caller must quiesce conflicting writers.
        """
        if not isinstance(actor, str) or not actor.strip():
            raise DeviceCatalogIntegrityError("restore actor required")
        source = Path(source)
        if source.resolve() == self.path.resolve():
            raise DeviceCatalogIntegrityError("backup source must differ from target")
        if expected_backup_sha256 is not None and (
                not isinstance(expected_backup_sha256, str) or not _SHA256.fullmatch(expected_backup_sha256)):
            raise DeviceCatalogIntegrityError("trusted backup SHA-256 required")
        with tempfile.TemporaryDirectory(prefix="catalog-restore-") as directory:
            candidate = Path(directory) / "backup.sqlite3"
            shutil.copyfile(source, candidate)
            with candidate.open("rb") as stream:
                actual_digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if expected_backup_sha256 is not None and actual_digest != expected_backup_sha256:
                raise DeviceCatalogIntegrityError("trusted backup SHA-256 mismatch")
            with closing(sqlite3.connect(candidate.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as backup:
                self._verify_database(backup)
                active = backup.execute("SELECT revision_sha256 FROM active_catalog_revision WHERE singleton=1").fetchone()
                if active is None:
                    raise DeviceCatalogIntegrityError("backup has no active Catalog revision")
                target_version = 0
                if self.path.exists():
                    with closing(self._ro()) as existing:
                        target_version = existing.execute("PRAGMA user_version").fetchone()[0]
                        if target_version == 0 and existing.execute(
                                "SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                            raise DeviceCatalogIntegrityError("refusing to replace unknown SQLite schema")
                if target_version not in (0, PRODUCT_SCHEMA_VERSION):
                    raise DeviceCatalogIntegrityError("product restore requires current-format backup")
                if expected_backup_sha256 is None:
                    raise DeviceCatalogIntegrityError("trusted backup SHA-256 required")
                with closing(sqlite3.connect(self.path, timeout=10)) as target:
                    backup.backup(target)
                    self._verify_database(target)
                    target.execute("INSERT INTO catalog_audit_events(action,actor,predecessor,"
                                   "revision_sha256,detail) VALUES (?,?,?,?,?)",
                                   ("RESTORE", actor, None, active[0], "trusted verified backup"))
                    target.commit()

    def history(self) -> dict[str, Any]:
        with sqlite3.connect(self.path) as conn:
            self._require_product_schema(conn)
            active = conn.execute("SELECT revision_sha256 FROM active_catalog_revision WHERE singleton=1").fetchone()
            revisions = conn.execute("SELECT revision_sha256,row_count FROM catalog_revisions ORDER BY rowid DESC LIMIT 100").fetchall()
            audit = conn.execute("SELECT action,actor,predecessor,revision_sha256,detail,created_at FROM catalog_audit_events ORDER BY event_id DESC LIMIT 100").fetchall()
        return {"active_revision": active[0] if active else None, "revisions": [{"revision": r, "count": n} for r, n in revisions], "audit": [dict(zip(("action", "actor", "predecessor", "revision", "detail", "created_at"), row)) for row in audit]}

    def diff_revision(self, revision: str) -> list[dict[str, Any]]:
        with sqlite3.connect(self.path) as conn:
            self._require_product_schema(conn)
            active = conn.execute("SELECT revision_sha256 FROM active_catalog_revision WHERE singleton=1").fetchone()
            if active is None:
                raise DeviceCatalogIntegrityError("no active Catalog revision")
            current, target = self._read_revision(conn, active[0]), self._read_revision(conn, revision)
        before = {_identity(r): {"record": asdict(r), "qualification": current.qualifications.get(_identity(r))} for r in current.catalog.records}
        after = {_identity(r): {"record": asdict(r), "qualification": target.qualifications.get(_identity(r))} for r in target.catalog.records}
        return [{"vendor": k[0], "identifier": k[1], "status": "ADDED" if k not in before else "REMOVED" if k not in after else "MODIFIED", "before": before.get(k), "after": after.get(k)} for k in sorted(before.keys() | after.keys()) if before.get(k) != after.get(k)]


def main() -> int:
    parser = argparse.ArgumentParser(description="Product Catalog storage: install, backup and local Profiles")
    parser.add_argument("--db", type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--rollback", help="previous published revision digest")
    action.add_argument("--local-file", type=Path, help="JSON local Profile with namespace/manufacturer/icpn/profile")
    action.add_argument("--install-product", type=Path, help="install a trusted product artifact into an existing v5 Catalog")
    action.add_argument("--seed-product", type=Path, help="first install a trusted product artifact; never overwrite")
    parser.add_argument("--expected-product-revision", help="trusted revision for product installation")
    parser.add_argument("--expected-parent", help="expected active product revision")
    parser.add_argument("--expected-backup-sha256", help="trusted complete backup digest required for product restore")
    action.add_argument("--backup", type=Path,
                        help="consistent snapshot of the whole database (incl. Programming Profiles)")
    action.add_argument("--restore", type=Path, help="verified backup to restore over --db")
    parser.add_argument("--actor", help="authorized publisher identity (required for writes)")
    args = parser.parse_args()
    return run_storage_command(parser, args, CatalogSqliteShadowRepository(args.db))


def run_storage_command(parser: argparse.ArgumentParser, args: argparse.Namespace,
                        repository: CatalogSqliteShadowRepository) -> int:
    """Shared Product storage commands; the Research CLI reuses them."""
    if args.seed_product:
        if not args.actor or not args.expected_product_revision:
            parser.error("--actor and --expected-product-revision are required")
        revision = repository.seed_product_snapshot(args.seed_product, expected_revision=args.expected_product_revision, actor=args.actor)
        print(_encoded({"result": "PRODUCT_SEEDED", "revision_sha256": revision}))
        return 0
    if args.install_product:
        if not args.actor or not args.expected_product_revision or not args.expected_parent:
            parser.error("--actor, --expected-product-revision and --expected-parent are required")
        revision = repository.install_product_revision(args.install_product, expected_revision=args.expected_product_revision, expected_parent=args.expected_parent, actor=args.actor)
        print(_encoded({"result": "PRODUCT_INSTALLED", "revision_sha256": revision}))
        return 0
    if args.backup:
        digest = repository.backup_to(args.backup)
        print(_encoded({"result": "BACKUP_VERIFIED", "backup": str(args.backup), "backup_sha256": digest}))
        return 0
    if args.restore:
        if not args.actor:
            parser.error("--actor is required for restore")
        repository.restore_from(args.restore, actor=args.actor, expected_backup_sha256=args.expected_backup_sha256)
        print(_encoded({"result": "RESTORED", "db": str(args.db)}))
        return 0
    if not args.actor:
        parser.error("--actor is required for publication and local writes")
    if args.rollback:
        repository.rollback(args.rollback, actor=args.actor)
        result = {"result": "ROLLED_BACK", "revision_sha256": args.rollback}
    else:
        local = json.loads(args.local_file.read_text(encoding="utf-8"))
        repository.put_local_profile(local["namespace"], local["manufacturer"],
                                     local["exact_icpn"], local["profile"], actor=args.actor)
        result = {"result": "LOCAL_PROFILE_STORED", "namespace": local["namespace"]}
    print(_encoded(result))
    return 0
