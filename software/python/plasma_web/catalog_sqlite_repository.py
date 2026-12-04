"""Manager-owned SQLite Catalog snapshots and data-only publication."""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import io
import json
import re
import sqlite3
import os
import tempfile
import secrets
import shutil
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TYPE_CHECKING
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .device_catalog import (
    DeviceCatalog,
    DeviceCatalogIntegrityError,
    DeviceCatalogRecord,
    default_catalog_manifest_path,
)

if TYPE_CHECKING:
    from .programming_qualification import ProgrammingQualificationRegistry


SCHEMA_VERSION = 3
# Schema v4 adds the Controller-local Programming Profile tables (Programming
# Profile v2 Phase 3). They are created additively on the first Profile write
# only, so a Manager that never saves a Profile keeps a v3 database.
PROFILE_SCHEMA_VERSION = 4
# CQES product schema: engineering-only tables are excluded.
PRODUCT_SCHEMA_VERSION = 5
READABLE_SCHEMA_VERSIONS = (1, 2, SCHEMA_VERSION, PROFILE_SCHEMA_VERSION)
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
    """Import a verified source revision and compare it without live cutover.

    Full rows are deliberately retained as canonical JSON for this first
    shadow-migration milestone. Query serving and data-only publication are
    *not* switched on; later work can replace this read path after parity.
    """

    def __init__(self, database_path: Path) -> None:
        self.path = Path(database_path)

    @staticmethod
    def _init_schema(conn: sqlite3.Connection) -> None:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, *READABLE_SCHEMA_VERSIONS):
            raise DeviceCatalogIntegrityError("unsupported SQLite Catalog schema")
        if version == 0 and conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
        ).fetchone()[0]:
            raise DeviceCatalogIntegrityError("refusing to adopt unknown SQLite schema")
        CatalogSqliteShadowRepository._init_catalog_tables(conn, engineering=True)
        if version < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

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

    @classmethod
    def _init_local_schema(cls, conn: sqlite3.Connection) -> None:
        if conn.execute("PRAGMA user_version").fetchone()[0] == PRODUCT_SCHEMA_VERSION:
            cls._require_product_schema(conn)
            return
        if os.environ.get("PLASMA_CATALOG_PRODUCT_ONLY") == "1":
            raise DeviceCatalogIntegrityError("unsupported product Catalog schema; clean replacement required")
        cls._init_schema(conn)

    def is_product_database(self) -> bool:
        """Identify the configured database role without reading engineering data."""
        with closing(self._ro()) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == PRODUCT_SCHEMA_VERSION:
                self._require_product_schema(conn)
                return True
            if version not in READABLE_SCHEMA_VERSIONS or os.environ.get("PLASMA_CATALOG_PRODUCT_ONLY") == "1":
                raise DeviceCatalogIntegrityError("unsupported product Catalog schema; clean replacement required")
            return False

    def _require_engineering_database(self) -> None:
        with closing(self._ro()) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == PRODUCT_SCHEMA_VERSION:
                raise DeviceCatalogIntegrityError("engineering Catalog operation requires engineering database")
            if version not in READABLE_SCHEMA_VERSIONS:
                raise DeviceCatalogIntegrityError("unsupported SQLite Catalog schema")

    @staticmethod
    def _init_catalog_tables(conn: sqlite3.Connection, *, engineering: bool) -> None:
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
        if not engineering:
            return
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS catalog_staging (
                stage_id TEXT PRIMARY KEY,
                parent_revision TEXT NOT NULL REFERENCES catalog_revisions(revision_sha256),
                actor TEXT NOT NULL,
                changes_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS catalog_evidence (
                evidence_id TEXT PRIMARY KEY,
                source_authority TEXT NOT NULL,
                source_reference TEXT NOT NULL,
                source_revision TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                acquired_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                verification_status TEXT NOT NULL CHECK (verification_status = 'VERIFIED'),
                content_location TEXT NOT NULL,
                UNIQUE(source_authority, source_reference, source_revision)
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
    def _prepared_rows(
        catalog: DeviceCatalog,
        qualification_registry: ProgrammingQualificationRegistry | None,
    ) -> list[tuple[str, str, str, str | None]]:
        seen: set[tuple[str, str]] = set()
        result: list[tuple[str, str, str, str | None]] = []
        if qualification_registry is not None:
            # The qualifier must come from exactly the same admitted source.
            source = qualification_registry._catalog
            if source.revision_sha256 != catalog.revision_sha256 or source.records != catalog.records:
                raise DeviceCatalogIntegrityError("qualification source/Catalog mismatch")
        for record in catalog.records:
            key = _identity(record)
            if not all(key) or key in seen or record.icpn != record.identifier or not record.production_admitted:
                raise DeviceCatalogIntegrityError("duplicate or unadmitted exact ICPN in shadow input")
            seen.add(key)
            qualification = None
            if qualification_registry is not None:
                qualification = qualification_registry.describe(record.vendor, record.identifier)
                level = qualification.get("catalog_level")
                if (type(level) is not int or level not in (0, 1, 2, 3)
                        or qualification.get("execution_authorized") is not False
                        or qualification.get("job_selectable") is not (level >= 2)):
                    raise DeviceCatalogIntegrityError("unsafe shadow qualification projection")
            result.append((
                key[0], key[1], _encoded(asdict(record)),
                _encoded(qualification) if qualification is not None else None,
            ))
        return result

    @classmethod
    def prepare_product_rows(
        cls,
        catalog: DeviceCatalog,
        qualification_registry: ProgrammingQualificationRegistry,
    ) -> list[tuple[str, str, str, str]]:
        """Engineering-side input to the new product snapshot publication.

        Reuse canonical source/registry matching and exact identity checks.
        This prepares rows only: it does not authorize or activate publication.
        Existing live paths are not switched until the product validators,
        trusted Publisher and packaging cutover are complete.
        """
        from .catalog_product_projection import project_product_qualification, project_product_record

        if qualification_registry is None:
            raise DeviceCatalogIntegrityError("product projection requires qualified source")
        prepared = cls._prepared_rows(catalog, qualification_registry)
        records = {_identity(record): record for record in catalog.records}
        result = []
        for vendor, icpn, record_json, qualification_json in prepared:
            if qualification_json is None:
                raise DeviceCatalogIntegrityError("product qualification missing")
            product = project_product_qualification(
                records[(vendor, icpn)], json.loads(qualification_json)
            )
            result.append((vendor, icpn, _encoded(asdict(project_product_record(records[(vendor, icpn)]))), _encoded(product)))
        return result

    @staticmethod
    def _fingerprint(
        metadata: dict[str, Any],
        rows: list[tuple[str, str, str, str | None]],
    ) -> str:
        return _digest({"metadata": metadata, "rows": rows})

    @classmethod
    def _read_revision(
        cls,
        conn: sqlite3.Connection,
        revision: str,
    ) -> CatalogShadowSnapshot:
        row = conn.execute(
            "SELECT metadata_json, row_count, source_revision_sha256 "
            "FROM catalog_revisions WHERE revision_sha256 = ?", (revision,)
        ).fetchone()
        if row is None:
            raise DeviceCatalogIntegrityError("missing SQLite Catalog revision")
        metadata = json.loads(row[0])
        raw = conn.execute(
            "SELECT vendor_key, icpn_key, record_json, qualification_json "
            "FROM catalog_records WHERE revision_sha256 = ? ORDER BY ordinal",
            (revision,),
        ).fetchall()
        if len(raw) != row[1] or cls._fingerprint(metadata, raw) != revision:
            raise DeviceCatalogIntegrityError("SQLite Catalog snapshot digest/row count mismatch")
        records: list[DeviceCatalogRecord] = []
        qualifications: dict[tuple[str, str], dict[str, Any]] = {}
        seen: set[tuple[str, str]] = set()
        product = conn.execute("PRAGMA user_version").fetchone()[0] == PRODUCT_SCHEMA_VERSION
        for vendor, icpn, record_json, qualification_json in raw:
            data = json.loads(record_json)
            data["cpu_architectures"] = tuple(data["cpu_architectures"])
            record = DeviceCatalogRecord(**data)
            key = _identity(record)
            if key != (vendor, icpn) or key in seen or record.icpn != record.identifier:
                raise DeviceCatalogIntegrityError("SQLite Catalog exact identity drift")
            seen.add(key)
            records.append(record)
            if qualification_json is not None:
                value = json.loads(qualification_json)
                if value.get("execution_authorized") is not False:
                    raise DeviceCatalogIntegrityError("SQLite Catalog must not authorize execution")
                if product:
                    from .catalog_product_projection import project_product_record, validate_product_qualification
                    if project_product_record(record) != record:
                        raise DeviceCatalogIntegrityError("engineering provenance in product record")
                    validate_product_qualification(record, value)
                    if "product_display" not in value:
                        raise DeviceCatalogIntegrityError("product Catalog display metadata missing")
                qualifications[key] = value
            elif product:
                raise DeviceCatalogIntegrityError("product Catalog qualification missing")
        if product:
            # A family-derived assertion must refer to a real direct PPU
            # configuration in the same approved immutable revision.
            anchors = {
                cfg["configuration_id"]
                for q in qualifications.values()
                for cfg in q["verified_configurations"]
                if cfg.get("verification_type") == "PPU_SITE"
            }
            for q in qualifications.values():
                family = q.get("family_ready")
                if family is not None and family["anchor_configuration_id"] not in anchors:
                    raise DeviceCatalogIntegrityError("product Family Ready anchor missing")
        if metadata.get("source_revision_sha256") != row[2]:
            raise DeviceCatalogIntegrityError("SQLite source revision drift")
        catalog = DeviceCatalog(
            records,
            catalog_id=metadata["catalog_id"],
            catalog_version=metadata["catalog_version"],
            status=metadata["status"],
            revision_sha256=metadata["source_revision_sha256"],
            source_count=metadata["source_count"],
        )
        return CatalogShadowSnapshot(revision, catalog, qualifications)

    def import_verified_manifest(
        self,
        manifest_path: Path,
        *,
        qualification_registry: ProgrammingQualificationRegistry | None = None,
    ) -> str:
        """Atomic, idempotent *shadow-only* import of verified manifest bytes."""
        if os.environ.get("PLASMA_CATALOG_PRODUCT_ONLY") == "1":
            raise DeviceCatalogIntegrityError("engineering Catalog import forbidden in product runtime")
        if self.path.exists():
            self._require_engineering_database()
        catalog = DeviceCatalog.from_manifest(Path(manifest_path))
        metadata = self._metadata(catalog)
        rows = self._prepared_rows(catalog, qualification_registry)
        revision = self._fingerprint(metadata, rows)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path, timeout=10) as conn:
            conn.execute("PRAGMA busy_timeout = 10000")
            conn.execute("PRAGMA journal_mode = WAL")
            self._init_schema(conn)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute("SELECT revision_sha256 FROM active_catalog_revision WHERE singleton=1").fetchone()
            if (active is not None and conn.execute(
                "SELECT 1 FROM catalog_audit_events WHERE action='PUBLISH' LIMIT 1"
            ).fetchone() is not None):
                if active[0] != revision:
                    raise DeviceCatalogIntegrityError("manifest import cannot replace published active revision")
            found = conn.execute(
                "SELECT 1 FROM catalog_revisions WHERE revision_sha256 = ?", (revision,)
            ).fetchone()
            if found is None:
                conn.execute(
                    "INSERT INTO catalog_revisions VALUES (?, ?, ?, ?)",
                    (revision, catalog.revision_sha256, _encoded(metadata), len(rows)),
                )
                conn.executemany(
                    "INSERT INTO catalog_records VALUES (?, ?, ?, ?, ?, ?)",
                    ((revision, index, *row) for index, row in enumerate(rows)),
                )
            else:
                # A matching digest cannot be treated as success if the DB was altered.
                self._read_revision(conn, revision)
            conn.execute(
                "INSERT INTO active_catalog_revision VALUES (1, ?) "
                "ON CONFLICT(singleton) DO UPDATE SET revision_sha256 = excluded.revision_sha256",
                (revision,),
            )
        return revision

    def export_product_snapshot(self, target: Path, *, expected_source_revision: str, actor: str) -> str:
        """Trusted engineering-side export to a fresh, independent product artifact.

        The caller must be the trusted Publisher OS identity. No HTTP input,
        arbitrary qualification registry, live replacement or migration is accepted.
        """
        from .catalog_product_projection import project_product_display, project_product_qualification, project_product_record
        from .legacy_device_selector import prepare_product_display
        from .programming_qualification import get_default_programming_qualification_registry

        if not isinstance(actor, str) or not actor.strip():
            raise DeviceCatalogIntegrityError("publisher actor required")
        target = Path(target)
        if target.exists():
            raise DeviceCatalogIntegrityError("product artifact target already exists")
        self._require_engineering_database()
        source = self.read_active()
        if source.revision_sha256 != expected_source_revision:
            raise DeviceCatalogIntegrityError("engineering source revision mismatch")
        self._verify_snapshot_evidence(source, strict=True)
        registry = get_default_programming_qualification_registry()
        rows = []
        for record in source.catalog.records:
            key = _identity(record)
            q = source.qualifications.get(key)
            if not isinstance(q, dict):
                raise DeviceCatalogIntegrityError("engineering qualification missing")
            canonical = registry._catalog.resolve(record.vendor, record.identifier)
            canonical_q = registry.describe(record.vendor, record.identifier) if canonical is not None else None
            if q.get("data_only_publication") is True:
                # Reuse full existing publication checks. Evidence remains in
                # the engineering database/CAS, not in the resulting artifact.
                self._validate_publication(record, q)
            elif canonical != record or canonical_q != q:
                raise DeviceCatalogIntegrityError("unapproved engineering qualification drift")
            projected = project_product_qualification(record, q)
            display = prepare_product_display(
                record, q, canonical_record=canonical, canonical_qualification=canonical_q)
            projected["product_display"] = project_product_display(record, display)
            rows.append((*key, _encoded(asdict(project_product_record(record))), _encoded(projected)))
        metadata = self._metadata(source.catalog)
        return self._write_product_artifact(target, metadata, rows, actor=actor, action="PRODUCT_EXPORT")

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
                cls._init_catalog_tables(conn, engineering=False)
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
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version == PRODUCT_SCHEMA_VERSION:
                    self._require_product_schema(conn)
                elif version not in READABLE_SCHEMA_VERSIONS or os.environ.get("PLASMA_CATALOG_PRODUCT_ONLY") == "1":
                    raise DeviceCatalogIntegrityError("unsupported SQLite Catalog schema; clean replacement required")
                row = conn.execute(
                    "SELECT revision_sha256 FROM active_catalog_revision WHERE singleton = 1"
                ).fetchone()
                if row is None:
                    raise DeviceCatalogIntegrityError("SQLite Catalog has no published shadow revision")
                snapshot = self._read_revision(conn, row[0])
                if version != PRODUCT_SCHEMA_VERSION:
                    self._verify_snapshot_evidence(snapshot)
                return snapshot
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

    def _evidence_file(self, digest: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise DeviceCatalogIntegrityError("invalid Evidence content digest")
        return Path(f"{self.path}.evidence") / "sha256" / digest[:2] / digest

    def _read_evidence(self, evidence_id: str) -> tuple[tuple[str, str, str, str], bytes]:
        if not isinstance(evidence_id, str) or not re.fullmatch(r"[0-9a-f]{64}", evidence_id):
            raise DeviceCatalogIntegrityError("Evidence Revision missing")
        with sqlite3.connect(f"file:{self.path.resolve().as_posix()}?mode=ro", uri=True) as conn:
            row = conn.execute(
                "SELECT source_authority,source_reference,source_revision,content_sha256,"
                "verification_status,content_location FROM catalog_evidence WHERE evidence_id=?",
                (evidence_id,),
            ).fetchone()
        location = f"sha256/{row[3][:2]}/{row[3]}" if row is not None else None
        if row is None or row[4] != "VERIFIED" or row[5] != location:
            raise DeviceCatalogIntegrityError("Evidence Revision missing or invalid")
        try:
            content = self._evidence_file(row[3]).read_bytes()
        except OSError as exc:
            raise DeviceCatalogIntegrityError("Evidence content missing") from exc
        if hashlib.sha256(content).hexdigest() != row[3]:
            raise DeviceCatalogIntegrityError("Evidence content digest mismatch")
        return (row[0], row[1], row[2], row[3]), content

    def _store_evidence(self, authority: str, reference: str, revision: str, content: bytes,
                        *, actor: str = "publisher") -> str:
        """Durable CAS write precedes its SQLite reference; orphan bytes are reusable."""
        if not all(isinstance(x, str) and x.strip() for x in (authority, reference, revision)):
            raise DeviceCatalogIntegrityError("Evidence source identity/revision required")
        digest = hashlib.sha256(content).hexdigest()
        evidence_id = _digest([authority, reference, revision, digest])
        with sqlite3.connect(self.path, timeout=10) as conn:
            self._init_schema(conn)
            existing = conn.execute(
                "SELECT evidence_id,content_sha256 FROM catalog_evidence "
                "WHERE source_authority=? AND source_reference=? AND source_revision=?",
                (authority, reference, revision),
            ).fetchone()
        if existing is not None:
            if existing != (evidence_id, digest):
                raise DeviceCatalogIntegrityError("Evidence source revision is immutable")
            self._read_evidence(evidence_id)
            return evidence_id
        target = self._evidence_file(digest)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".acquire-", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            if target.exists():
                if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                    raise DeviceCatalogIntegrityError("Evidence content digest mismatch")
            else:
                os.replace(temporary, target)
                directory_fd = os.open(target.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            with sqlite3.connect(self.path, timeout=10) as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT evidence_id,content_sha256 FROM catalog_evidence "
                    "WHERE source_authority=? AND source_reference=? AND source_revision=?",
                    (authority, reference, revision),
                ).fetchone()
                if row is None:
                    conn.execute("INSERT INTO catalog_evidence "
                                 "(evidence_id,source_authority,source_reference,source_revision,"
                                 "content_sha256,verification_status,content_location) "
                                 "VALUES (?,?,?,?,?,'VERIFIED',?)",
                                 (evidence_id, authority, reference, revision, digest,
                                  f"sha256/{digest[:2]}/{digest}"))
                    conn.execute("INSERT INTO catalog_audit_events"
                                 "(action,actor,revision_sha256,detail) VALUES (?,?,?,?)",
                                 ("ACQUIRE_EVIDENCE", actor, evidence_id, reference))
                elif row != (evidence_id, digest):
                    raise DeviceCatalogIntegrityError("Evidence source revision is immutable")
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        self._read_evidence(evidence_id)
        return evidence_id

    def acquire_exact_evidence(self, record: DeviceCatalogRecord, *, kind: str,
                               source_revision: str, actor: str = "publisher") -> str:
        """Acquire and authenticate one official source revision; repeat calls stay offline."""
        self._require_engineering_database()
        from .openocd_software_qualification import _git_blob_sha1
        from .runtime_evidence_root import default_runtime_evidence_root
        if not isinstance(source_revision, str) or not source_revision.strip():
            raise DeviceCatalogIntegrityError("Evidence source revision required")
        root = default_runtime_evidence_root()
        url = ("https://www.st.com/en/microcontrollers-microprocessors/"
               f"{record.base_device.lower()}.html")
        if kind == "manufacturer_https":
            if record.vendor != "STMicroelectronics":
                raise DeviceCatalogIntegrityError("official HTTPS authority unsupported")
            reference = url
            authority = f"{record.vendor} HTTPS"
        elif kind == "locked_production_identity":
            matches = []
            for path in (root / "release/openocd-qualification").glob("*.json"):
                try:
                    document = json.loads(path.read_text(encoding="utf-8"))
                    locks = [document.get("production_catalog")]
                    locks.append(document.get("manufacturer_authority", {}).get(
                        "production_exact_identity"))
                    for lock in locks:
                        if (isinstance(lock, dict) and lock.get("git_blob_sha1") == source_revision
                                and isinstance(lock.get("path"), str)):
                            source = (root / lock["path"]).resolve()
                            if not source.is_relative_to(root.resolve()) or not source.is_file():
                                continue
                            content = source.read_bytes()
                            if _git_blob_sha1(content) != source_revision:
                                continue
                            self._validate_exact_content(record, kind, content, source_revision)
                            matches.append((lock["path"], content))
                except (OSError, ValueError, TypeError, KeyError, DeviceCatalogIntegrityError):
                    continue
            if not matches or len(set(path for path, _ in matches)) != 1:
                raise DeviceCatalogIntegrityError("official Exact identity lock mismatch")
            reference, locked_content = matches[0]
            authority = f"{record.vendor} production identity lock"
        else:
            raise DeviceCatalogIntegrityError("official Exact source kind unsupported")
        with sqlite3.connect(self.path, timeout=10) as conn:
            self._init_schema(conn)
            row = conn.execute("SELECT evidence_id FROM catalog_evidence WHERE "
                               "source_authority=? AND source_reference=? AND source_revision=?",
                               (authority, reference, source_revision)).fetchone()
        if row is not None:
            metadata, content = self._read_evidence(row[0])
            self._validate_exact_content(record, kind, content, source_revision)
            return row[0]
        content = (self._fetch_official_exact_source(url) if kind == "manufacturer_https"
                   else locked_content)
        self._validate_exact_content(record, kind, content, source_revision)
        return self._store_evidence(authority, reference, source_revision, content, actor=actor)

    @staticmethod
    def _validate_exact_content(record: DeviceCatalogRecord, kind: str, content: bytes,
                                source_revision: str) -> None:
        if kind == "manufacturer_https":
            source_text = html.unescape(content.decode("utf-8", errors="replace")).upper()
            if (re.search(r"<TITLE[^>]*>[^<]*" + re.escape(record.base_device), source_text) is None
                    or re.search(r"PART[\s_-]*NUMBER", source_text) is None
                    or re.search(r"(?<![A-Z0-9])" + re.escape(record.identifier) + r"(?![A-Z0-9])",
                                 source_text) is None):
                raise DeviceCatalogIntegrityError("L2 official Exact source bytes or identity mismatch")
        elif kind == "locked_production_identity":
            from .openocd_software_qualification import _git_blob_sha1
            try:
                rows = [row for row in csv.DictReader(io.StringIO(content.decode("utf-8")))
                        if row["icpn"] == record.identifier]
            except (UnicodeError, ValueError, KeyError) as exc:
                raise DeviceCatalogIntegrityError("L2 official Exact identity source unavailable") from exc
            expected = {"manufacturer": record.vendor, "icpn": record.identifier,
                        "family": record.family, "series": record.subfamily,
                        "base_device": record.base_device, "package": record.package,
                        "pin_count": record.pin_count, "flash_size": record.flash_size,
                        "temperature_grade": record.temperature_grade,
                        "option_suffix": record.option_suffix or "",
                        "openocd_target_config": record.target_config,
                        "source_type": record.source_type,
                        "source_reference": record.source_reference,
                        "source_authority": record.source_authority,
                        "verification_status": record.verification_status}
            if (_git_blob_sha1(content) != source_revision or len(rows) != 1
                    or any(rows[0].get(key) != value for key, value in expected.items())):
                raise DeviceCatalogIntegrityError("L2 official Exact identity source drift")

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
            if geometry.get("erase_unit") == "sector":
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
                from .catalog_product_projection import project_page_bank_variants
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

    def _validate_l2_applicability(self, record: DeviceCatalogRecord, q: dict[str, Any],
                                   reviewed: dict[str, Any]) -> None:
        """Bind an exact part to source-validated provider semantics and manufacturer facts."""
        applicability = reviewed.get("applicability")
        if (isinstance(applicability, dict)
                and applicability.get("exact_applicability_git_blob_sha1")):
            self._validate_locked_l2(record, q, reviewed)
            return
        if isinstance(applicability, dict) and applicability.get("ordering_authority_id"):
            self._validate_data_only_l2(record, q, reviewed)
            return
        from .programming_qualification import get_default_programming_qualification_registry

        registry = get_default_programming_qualification_registry()
        canonical = registry._catalog.resolve(record.vendor, record.identifier)
        if canonical is not None and any(
            getattr(record, field) != getattr(canonical, field)
            for field in ("vendor", "identifier", "family", "subfamily", "plasma_series",
                          "package", "pin_count", "flash_size", "temperature_grade",
                          "option_suffix", "base_device", "target_config",
                          "source_authority", "source_reference", "source_type")
        ):
            raise DeviceCatalogIntegrityError("L2 exact ICPN/source applicability is not admitted")
        admitted = registry.describe(record.vendor, record.identifier)
        if admitted.get("state") == "SUPPORTED" and admitted.get("catalog_level") in (2, 3):
            if (canonical is None
                    or any(q.get(field) != admitted.get(field)
                           for field in ("schema_version", "registry_id", "provider", "programming",
                                         "operations", "qualification_gaps"))
                    or (q.get("catalog_level") == 3
                        and any(q.get(field) != admitted.get(field) for field in
                                ("verified_configurations", "ppu_ready", "socket_ready",
                                 "ppu_readiness_source", "family_ready")))):
                raise DeviceCatalogIntegrityError("L2 Provider/Profile/geometry/operations lack exact applicability")
            return
        raise DeviceCatalogIntegrityError("L2 exact applicability authority missing")

    def _validate_locked_l2(self, record: DeviceCatalogRecord, q: dict[str, Any],
                            reviewed: dict[str, Any]) -> None:
        """Resolve a reviewed exact part through versioned source and Profile locks."""
        from .openocd_software_qualification import _git_blob_sha1
        from .runtime_evidence_root import default_runtime_evidence_root

        root = default_runtime_evidence_root()
        def read_locked(lock: dict[str, str]) -> bytes:
            if (not isinstance(lock, dict) or not isinstance(lock.get("path"), str)
                    or not isinstance(lock.get("git_blob_sha1"), str)):
                raise DeviceCatalogIntegrityError("L2 source lock malformed")
            path = (root / lock["path"]).resolve()
            if not path.is_relative_to(root.resolve()):
                raise DeviceCatalogIntegrityError("L2 source lock outside authority root")
            content = path.read_bytes()
            if _git_blob_sha1(content) != lock["git_blob_sha1"]:
                raise DeviceCatalogIntegrityError("L2 source lock drift")
            return content

        try:
            candidates = []
            for path in (root / "release/openocd-qualification").glob("*.json"):
                source_bytes = path.read_bytes()
                source_document = json.loads(source_bytes)
                if not isinstance(source_document, dict):
                    continue
                lock = source_document.get("applicability")
                if (isinstance(lock, dict) and lock.get("git_blob_sha1") ==
                        reviewed["applicability"]["exact_applicability_git_blob_sha1"]
                        and hashlib.sha256(source_bytes).hexdigest() ==
                        reviewed["applicability"].get("qualification_sha256")):
                    candidates.append(source_document)
            if len(candidates) != 1:
                raise DeviceCatalogIntegrityError("L2 qualification authority missing or ambiguous")
            qualification = candidates[0]
            locks = (qualification["source_lock"], qualification["applicability"],
                     qualification["programming_profile"])
            source, applicability, profile = [json.loads(read_locked(lock)) for lock in locks]
            identity_lock = applicability["production_catalog"]
            identity_bytes = read_locked(identity_lock)
            exact_rows = [row for row in applicability["records"] if row["icpn"] == record.identifier]
            if len(exact_rows) != 1 or record.identifier in applicability["excluded_exact_icpns"]:
                raise DeviceCatalogIntegrityError("L2 Exact ICPN is outside reviewed applicability")
            exact = exact_rows[0]
            qualified_rows = [row for row in qualification["records"]
                              if row["icpn"] == record.identifier]
            if len(qualified_rows) != 1:
                raise DeviceCatalogIntegrityError("L2 Exact ICPN lacks Provider qualification")
            qualified = qualified_rows[0]
            geometry_lock = {"path": exact["geometry_profile_path"],
                             "git_blob_sha1": exact["geometry_git_blob_sha1"]}
            geometry = json.loads(read_locked(geometry_lock))
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise DeviceCatalogIntegrityError("L2 source/Profile unavailable") from exc
        group = qualification["manufacturer_programming_group"]
        shared = group["shared_flash_geometry"]
        source_proof = source["evidence"]["official_datasheet"]
        profile_data = profile["data"]
        geom = geometry["data"]
        from .openocd_software_qualification import get_default_openocd_software_qualification_registry
        admitted_provider = get_default_openocd_software_qualification_registry()
        provider_keys = ("provider_id", "version", "source_commit", "runtime_id",
                         "target_config", "flash_driver")
        # The packet is historical evidence re-bound by the current (Unified)
        # provider's source lock; it is checked against that historical lock.
        if (admitted_provider is None
                or qualification.get("provider_source_lock_id")
                != admitted_provider.historical_source_lock_id
                or not isinstance(qualification.get("provider"), dict)
                or any(qualification["provider"].get(key)
                       != admitted_provider.historical_provider.get(key) for key in provider_keys)):
            raise DeviceCatalogIntegrityError("L2 Provider release is not qualified")
        if (qualification.get("status") != "reviewed_source_only"
                or source.get("status") != "REVIEWED_DOCUMENTARY_EVIDENCE"
                or source_proof.get("documentary_review", {}).get("status") != "VERIFIED"
                or profile.get("schema_version") != "0.1.0"
                or profile.get("kind") != "programming"
                or profile.get("status") != "reviewed_source_only"
                or profile.get("profile_id") != locks[2]["profile_id"]
                or profile.get("provider_source_lock_id") != qualification["provider_source_lock_id"]
                or geometry.get("schema_version") != "0.1.0"
                or geometry.get("kind") != "memory_geometry"
                or geometry.get("status") != "reviewed_source_only"
                or geometry.get("profile_id") != exact["geometry_profile_id"]
                or geometry.get("scope", {}).get("base_device") != record.base_device
                or geometry.get("provider_source_lock_id") != qualification["provider_source_lock_id"]
                or group.get("manufacturer") != record.vendor
                or group.get("series") != record.subfamily
                or group.get("density_class") != reviewed["applicability"].get("density_class")
                or group["manufacturer_evidence"]["direct_applicability_id"] != applicability["applicability_id"]
                or group["manufacturer_evidence"]["source_lock_path"] != locks[0]["path"]
                or group["manufacturer_evidence"]["programming_profile_id"] != profile["profile_id"]
                or profile_data["expected_device_id"] != group["silicon_identity"]["openocd_device_id"]
                or profile_data["page_size_bytes"] != shared["erase_unit_bytes"]
                or profile_data["program_granularity_bytes"] != shared["program_unit_bytes"]
                or not profile_data["flash_size_read_fail_closed"]
                or profile_data["user_flash_size_override_as_authority"]
                or not profile_data["prohibit_full_bank_erase_until_separately_approved"]):
            raise DeviceCatalogIntegrityError("L2 Provider/Profile source contract drift")
        self._validate_exact_content(record, "locked_production_identity", identity_bytes,
                                     identity_lock["git_blob_sha1"])
        if (record.vendor != exact["manufacturer"] or record.base_device != exact["base_device"]
                or record.package != exact["package"] or record.pin_count != str(exact["pin_count"])
                or record.flash_size != f"{exact['flash_size_bytes'] // 1024} KiB"
                or record.temperature_grade != exact["temperature_grade"]
                or record.target_config != qualification["provider"]["target_config"]
                or exact["software_state"] != "SUPPORTED"
                or exact["programming_profile_id"] != profile["profile_id"]
                or exact["blockers"] or exact["runtime_execution_authorized"]
                or qualified["manufacturer"] != record.vendor
                or qualified["base_device"] != record.base_device
                or qualified["software_state"] != "SUPPORTED"
                or qualified["programming_profile_id"] != profile["profile_id"]
                or qualified["memory_geometry_profile_id"] != geometry["profile_id"]
                or qualified["qualification_blockers"]
                or any(item.get("state") != "SUPPORTED"
                       or item.get("source_implementation_present") is not True
                       or item.get("exact_icpn_qualified") is not True
                       for item in qualified["operations"].values())
                or qualified["main_flash_size_bytes"] != exact["flash_size_bytes"]
                or qualified["page_count"] != geom["page_count"]
                or geom["main_flash_size_bytes"] != exact["flash_size_bytes"]
                or geom["page_count"] * geom["page_size_bytes"] != exact["flash_size_bytes"]
                or geom["page_size_bytes"] != shared["erase_unit_bytes"]
                or geom["program_granularity_bytes"] != shared["program_unit_bytes"]
                or exact["flash_size_bytes"] not in profile_data["supported_flash_sizes_bytes"]):
            raise DeviceCatalogIntegrityError("L2 exact identity/Geometry conflict")
        official = reviewed.get("official_exact_source")
        if (not isinstance(official, dict) or official.get("kind") != "locked_production_identity"
                or official.get("path") != identity_lock["path"]
                or official.get("git_blob_sha1") != identity_lock["git_blob_sha1"]
                or official.get("exact_icpn") != record.identifier):
            raise DeviceCatalogIntegrityError("L2 official Exact identity lock mismatch")
        metadata, saved = self._read_evidence(official.get("evidence_id"))
        if (metadata[:3] != (f"{record.vendor} production identity lock", identity_lock["path"],
                            identity_lock["git_blob_sha1"]) or saved != identity_bytes):
            raise DeviceCatalogIntegrityError("L2 official Exact identity lock mismatch")
        expected_provider = {k: admitted_provider.provider[k] for k in provider_keys}
        expected_operations = {op: {"state": item["state"], "scope": item.get("scope")}
                               for op, item in group["operation_qualification"].items()}
        expected_programming = {
            "programming_profile_id": profile["profile_id"],
            "memory_geometry_profile_id": geometry["profile_id"],
            "debug_transport": group["debug_transport"],
            "electrical": {"vdd_programming_v": group["programming_electrical"]["vdd_programming_v"],
                           "external_vpp_required": group["programming_electrical"]["external_vpp_required"]},
            "flash_geometry": {"main_flash_start": shared["main_flash_start"],
                               "main_flash_size_bytes": geom["main_flash_size_bytes"],
                               "page_count": geom["page_count"],
                               **{k: shared[k] for k in ("erase_unit", "erase_unit_bytes",
                                                        "program_unit", "program_unit_bytes")}},
            "blocked_operations": group["blocked_operations"],
            "backend_constraints": group["backend_constraints"],
        }
        expected_applicability = {
            "base_device": record.base_device, "density_class": group["density_class"],
            "provider_source_lock_id": qualification["provider_source_lock_id"],
            "programming_group_id": group["group_id"],
            "qualification_sha256": reviewed["applicability"]["qualification_sha256"],
            "profile_git_blob_sha1": locks[2]["git_blob_sha1"],
            "geometry_git_blob_sha1": geometry_lock["git_blob_sha1"],
            "exact_applicability_git_blob_sha1": locks[1]["git_blob_sha1"],
        }
        expected_references = {
            "identity": f"{identity_lock['path']}#{record.identifier}",
            "route": f"{admitted_provider.source_lock_id}#{record.target_config}",
            "geometry": f"{geometry_lock['path']}#{geometry_lock['git_blob_sha1']}",
            "operations": f"{qualification['qualification_id']}#{group['group_id']}",
        }
        if (q.get("catalog_level") != 2 or q.get("schema_version") != "2.0.0"
                or q.get("provider") != expected_provider
                or q.get("programming") != expected_programming
                or q.get("operations") != expected_operations
                or q.get("qualification_gaps") != []
                or reviewed.get("applicability") != expected_applicability
                or reviewed.get("fact_references") != expected_references):
            raise DeviceCatalogIntegrityError("L2 Provider/Profile/geometry/operations lack exact applicability")

    @staticmethod
    def _fetch_official_exact_source(url: str) -> bytes:
        """Acquire official Exact identity over verified HTTPS, including redirect scope."""
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.netloc != "www.st.com"
                or parsed.query or parsed.fragment or parsed.username
                or not re.fullmatch(r"/en/microcontrollers-microprocessors/stm32f103[a-z0-9]+\.html",
                                    parsed.path)):
            raise DeviceCatalogIntegrityError("official Exact source URL is outside admitted manufacturer scope")
        try:
            request = Request(url, headers={"User-Agent": "PLASMA-Catalog-Publisher/1.0"})
            with urlopen(request, timeout=15) as response:
                final = urlsplit(response.geturl())
                if final.scheme != "https" or final.netloc != parsed.netloc or final.path != parsed.path:
                    raise DeviceCatalogIntegrityError("official Exact source redirected outside manufacturer scope")
                content = response.read(5_000_001)
        except (OSError, ValueError) as exc:
            raise DeviceCatalogIntegrityError("official Exact source could not be acquired") from exc
        if not content or len(content) > 5_000_000:
            raise DeviceCatalogIntegrityError("official Exact source has invalid size")
        return content

    def _validate_data_only_l2(self, record: DeviceCatalogRecord, q: dict[str, Any],
                               reviewed: dict[str, Any]) -> None:
        """Data-only medium-density applicability; no exact static qualification allowlist."""
        from .openocd_software_qualification import (
            APPLICABILITY_REL, get_default_openocd_software_qualification_registry,
            _git_blob_sha1,
        )

        provider = get_default_openocd_software_qualification_registry()
        if provider is None or q.get("catalog_level") != 2:
            raise DeviceCatalogIntegrityError("L2 requires a source-validated Provider applicability")
        profile_id = q.get("programming", {}).get("programming_profile_id")
        group = provider._programming_groups_by_profile.get(profile_id)
        if not isinstance(group, dict):
            raise DeviceCatalogIntegrityError("L2 Provider/Profile/geometry/operations lack exact applicability")
        if (group.get("manufacturer") != record.vendor
                or group.get("series") != record.subfamily):
            raise DeviceCatalogIntegrityError("L2 Provider programming group drift")
        root = provider._root
        route_lock = reviewed.get("applicability", {}).get("package_route_source")
        if (not isinstance(route_lock, dict) or not isinstance(route_lock.get("path"), str)
                or not isinstance(route_lock.get("sha256"), str)):
            raise DeviceCatalogIntegrityError("L2 package route authority missing")
        route_path = (root / route_lock["path"]).resolve()
        if not route_path.is_relative_to(root.resolve()):
            raise DeviceCatalogIntegrityError("L2 package route authority outside source root")
        try:
            route_bytes = route_path.read_bytes()
            route_authority = json.loads(route_bytes)
            if hashlib.sha256(route_bytes).hexdigest() != route_lock["sha256"]:
                raise DeviceCatalogIntegrityError("L2 package route source lock drift")
            if not isinstance(route_authority, dict):
                raise DeviceCatalogIntegrityError("L2 package route authority malformed")
            applicability = json.loads((root / APPLICABILITY_REL).read_text(encoding="utf-8"))
            ordering_lock = applicability["manufacturer_authority"]["ordering"]
            ordering_blob = ordering_lock["git_blob_sha1"]
            ordering_path = root / ordering_lock["path"]
            ordering_bytes = ordering_path.read_bytes()
            authority = json.loads(ordering_bytes)
            bands = authority["records"][record.subfamily]["bands"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise DeviceCatalogIntegrityError("L2 manufacturer applicability source unavailable") from exc
        if _git_blob_sha1(ordering_bytes) != ordering_blob:
            raise DeviceCatalogIntegrityError("L2 manufacturer ordering source lock drift")
        band = next((item for item in bands
                     if item["name"] == group["density_class"]), None)
        match = re.fullmatch(re.escape(record.subfamily) +
                             r"([A-Z0-9])([A-Z0-9])([A-Z0-9])([A-Z0-9])(TR)?",
                             record.identifier)
        if band is None or match is None:
            raise DeviceCatalogIntegrityError("L2 Exact ICPN is outside reviewed ordering applicability")
        pin_code, flash_code, package_code, temperature_code, tail = match.groups()
        flash_kib = band["flash_kib"].get(flash_code)
        package = band.get("package_pin_overrides", {}).get(f"{package_code}/{pin_code}",
                                                   band["package"].get(package_code))
        if (record.vendor != applicability["manufacturer"]
                or record.family != applicability["family"]
                or record.base_device != f"{record.subfamily}{pin_code}{flash_code}"
                or record.pin_count != str(band["pin_count"].get(pin_code))
                or record.package != package or record.flash_size != f"{flash_kib} KiB"
                or record.temperature_grade != band["temperature_c"].get(temperature_code)
                or (record.option_suffix or "") != (tail or "")
                or record.source_authority != applicability["manufacturer_authority"][
                    "production_exact_identity"]["source_authority"]
                or record.source_reference != band["source_url"]
                or record.target_config != provider.provider["target_config"]):
            raise DeviceCatalogIntegrityError("L2 manufacturer identity/geometry conflicts with ordering authority")
        # A separate, digest-locked package review must cover this exact part.
        if (route_authority.get("schema_version") != "catalog-package-route-authority-v1"
                or route_authority.get("status") != "reviewed_source_only"
                or route_authority.get("manufacturer") != record.vendor
                or route_authority.get("series") != record.subfamily
                or route_authority.get("density_class") != group["density_class"]
                or route_authority.get("provider_source_lock_id") != provider.historical_source_lock_id
                or route_authority.get("catalog_package") != record.package
                or route_authority.get("pin_count") != record.pin_count
                or not isinstance(route_authority.get("exact_icpns"), list)
                or record.identifier not in route_authority["exact_icpns"]):
            raise DeviceCatalogIntegrityError("L2 package route lacks data-only applicability review")
        package_route = route_authority.get("package_route")
        geometry_source_key = route_authority.get("geometry_source_lock_key")
        if (not isinstance(package_route, dict)
                or not package_route.get("package")
                or package_route.get("transport") != "SWD"
                or not isinstance(package_route.get("swdio"), dict)
                or not isinstance(package_route.get("swclk"), dict)
                or package_route.get("source_sha256") != group[
                    "manufacturer_evidence"]["source_lock"].get(
                        route_authority.get("source_lock_key"))
                or not isinstance(geometry_source_key, str)
                or not group["manufacturer_evidence"]["source_lock"].get(geometry_source_key)):
            raise DeviceCatalogIntegrityError("L2 package route source mismatch")
        exact_source = reviewed.get("official_exact_source")
        if not isinstance(exact_source, dict):
            raise DeviceCatalogIntegrityError("L2 official Exact source missing")
        if exact_source.get("kind") == "locked_production_identity":
            identity_lock = applicability["manufacturer_authority"]["production_exact_identity"]
            identity_reference = f"{identity_lock['path']}#{record.identifier}"
            if exact_source != {
                "kind": "locked_production_identity",
                "path": identity_lock["path"],
                "git_blob_sha1": identity_lock["git_blob_sha1"],
                "exact_icpn": record.identifier,
                "evidence_id": exact_source.get("evidence_id"),
            }:
                raise DeviceCatalogIntegrityError("L2 official Exact identity lock mismatch")
            metadata, identity_bytes = self._read_evidence(exact_source.get("evidence_id"))
            if metadata[:3] != (f"{record.vendor} production identity lock", identity_lock["path"],
                                identity_lock["git_blob_sha1"]):
                raise DeviceCatalogIntegrityError("L2 official Exact identity lock mismatch")
            self._validate_exact_content(record, "locked_production_identity", identity_bytes, metadata[2])
        elif exact_source.get("kind") == "manufacturer_https":
            expected_url = exact_source.get("url")
            identity_reference = f"{expected_url}#{record.identifier}"
            source_page = urlsplit(band["source_url"])
            identity_page = urlsplit(expected_url) if isinstance(expected_url, str) else None
            if (identity_page is None or identity_page.scheme != "https"
                    or identity_page.netloc != source_page.netloc
                    or record.base_device.lower() not in identity_page.path.lower()
                    or identity_page.query or identity_page.fragment
                    or not isinstance(exact_source.get("sha256"), str)):
                raise DeviceCatalogIntegrityError("L2 official Exact source missing")
            metadata, source_bytes = self._read_evidence(exact_source.get("evidence_id"))
            if (metadata[0] != f"{record.vendor} HTTPS" or metadata[1] != expected_url
                    or metadata[3] != exact_source["sha256"]):
                raise DeviceCatalogIntegrityError("L2 official Exact source bytes or identity mismatch")
            self._validate_exact_content(record, "manufacturer_https", source_bytes, metadata[2])
        else:
            raise DeviceCatalogIntegrityError("L2 official Exact source kind unsupported")
        geometry_id = q["programming"].get("memory_geometry_profile_id")
        if not isinstance(geometry_id, str) or not re.fullmatch(
            rf"{record.base_device.lower()}-{flash_kib}k-catalog-v[1-9][0-9]*", geometry_id
        ):
            raise DeviceCatalogIntegrityError("L2 Geometry revision is not scoped to this base device")
        shared = group["shared_flash_geometry"]
        expected_programming = {
            "programming_profile_id": profile_id,
            "memory_geometry_profile_id": geometry_id,
            "debug_transport": group["debug_transport"],
            "electrical": {
                "vdd_programming_v": group["programming_electrical"]["vdd_programming_v"],
                "external_vpp_required": group["programming_electrical"]["external_vpp_required"],
            },
            "flash_geometry": {
                "main_flash_start": shared["main_flash_start"],
                "main_flash_size_bytes": flash_kib * 1024,
                "page_count": flash_kib * 1024 // shared["erase_unit_bytes"],
                **{key: shared[key] for key in ("erase_unit", "erase_unit_bytes",
                                                  "program_unit", "program_unit_bytes")},
            },
            "blocked_operations": group["blocked_operations"],
            "backend_constraints": group["backend_constraints"],
        }
        expected_provider = {key: provider.provider[key] for key in (
            "provider_id", "version", "source_commit", "runtime_id",
            "target_config", "flash_driver")}
        expected_operations = {op: {"state": item["state"], "scope": item.get("scope")}
                               for op, item in group["operation_qualification"].items()}
        expected_applicability = {
            "base_device": record.base_device,
            "density_class": band["name"],
            "ordering_authority_id": authority["authority_id"],
            "ordering_source_blob": ordering_blob,
            "provider_source_lock_id": provider.historical_source_lock_id,
            "programming_group_id": group["group_id"],
            "geometry_id": geometry_id,
            "package_route_source": route_lock,
            "package_route": package_route,
        }
        expected_references = {
            "identity": identity_reference,
            "route": f"{provider.source_lock_id}#{provider.provider['target_config']}",
            "geometry": (f"{band['source_url']}#{band['document']};"
                         f"{geometry_source_key}:{group['manufacturer_evidence']['source_lock'][geometry_source_key]}"),
            "operations": f"{provider.qualification_id}#{group['group_id']}",
        }
        if (q.get("schema_version") != "2.0.0"
                or q.get("provider") != expected_provider
                or q.get("programming") != expected_programming
                or q.get("operations") != expected_operations
                or q.get("qualification_gaps") != []
                or reviewed.get("applicability") != expected_applicability
                or reviewed.get("fact_references") != expected_references):
            raise DeviceCatalogIntegrityError("L2 Provider/Profile/geometry/operations lack exact applicability")

    def _validate_l2_source(self, record: DeviceCatalogRecord, q: dict[str, Any]) -> dict[str, Any]:
        """Bind reviewed documentary facts to the exact published qualification."""
        evidence = q["publication_evidence"]
        source_path = evidence.get("source_path")
        evidence_id = evidence.get("reviewed_evidence_id")
        if not source_path and not evidence_id:
            raise DeviceCatalogIntegrityError("L2 reviewed evidence file missing")
        try:
            if evidence_id:
                metadata, source_bytes = self._read_evidence(evidence_id)
                if metadata[:2] != ("PLASMA reviewed qualification", record.identifier):
                    raise DeviceCatalogIntegrityError("L2 reviewed Evidence identity mismatch")
            else:
                source_bytes = Path(source_path).read_bytes()
            if hashlib.sha256(source_bytes).hexdigest() != evidence["source_sha256"]:
                raise DeviceCatalogIntegrityError("L2 documentary evidence bytes unavailable or mismatched")
            reviewed = json.loads(source_bytes)
        except (OSError, ValueError, TypeError, UnicodeDecodeError) as exc:
            raise DeviceCatalogIntegrityError("L2 reviewed evidence file unavailable or malformed") from exc
        provider, programming = q["provider"], q["programming"]
        expected_provider = {key: provider.get(key) for key in (
            "provider_id", "version", "source_commit", "target_config", "flash_driver"
        )}
        expected_profile = {
            "programming_profile_id": programming.get("programming_profile_id"),
            "memory_geometry_profile_id": programming.get("memory_geometry_profile_id"),
            "flash_geometry": programming.get("flash_geometry"),
        }
        references = reviewed.get("fact_references") if isinstance(reviewed, dict) else None
        if (not isinstance(reviewed, dict)
                or set(reviewed) != {"schema_version", "manufacturer", "exact_icpn",
                                     "exact_applicability", "source_authority", "source_reference",
                                     "provider", "profile", "operations", "review_status",
                                     "reviewer", "fact_references", "official_exact_source",
                                     "applicability"}
                or reviewed.get("schema_version") != "catalog-l2-reviewed-evidence-v2"
                or reviewed.get("manufacturer") != record.vendor
                or reviewed.get("exact_icpn") != record.identifier
                or reviewed.get("exact_applicability") != record.identifier
                or reviewed.get("source_authority") != record.source_authority
                or reviewed.get("source_reference") != record.source_reference
                or reviewed.get("provider") != expected_provider
                or reviewed.get("profile") != expected_profile
                or reviewed.get("operations") != q["operations"]
                or reviewed.get("review_status") != "ADMITTED"
                or not isinstance(reviewed.get("reviewer"), str)
                or not reviewed["reviewer"].strip()
                or not isinstance(references, dict)
                or any(not isinstance(references.get(key), str) or not references[key].strip()
                       for key in ("identity", "route", "geometry", "operations"))):
            raise DeviceCatalogIntegrityError("L2 reviewed facts do not match exact Provider/Profile/geometry")
        return reviewed

    def _verify_snapshot_evidence(self, snapshot: CatalogShadowSnapshot, *, strict: bool = False) -> None:
        for record in snapshot.catalog.records:
            q = snapshot.qualifications.get(_identity(record))
            if not q or not q.get("data_only_publication") or q.get("catalog_level", 0) < 2:
                continue
            evidence = q.get("publication_evidence", {})
            if not evidence.get("reviewed_evidence_id"):
                if strict:
                    raise DeviceCatalogIntegrityError("published L2 requires durable Evidence Revision")
                # Schema v2 snapshots remain readable for explicit migration.
                continue
            reviewed = self._validate_l2_source(record, q)
            self._validate_l2_applicability(record, q, reviewed)

    @staticmethod
    def _stage_fingerprint(parent_revision: str, actor: str, changes: list[dict[str, Any]]) -> str:
        # Integrity binding within the trusted Publisher/OS boundary. This is
        # not an authentication mechanism for untrusted writers.
        return _digest({"parent_revision": parent_revision, "actor": actor, "changes": changes})

    def stage_revision(self, changes: list[dict[str, Any]], *, actor: str) -> str:
        """Stage exact records against the current active revision; staging is never public."""
        self._require_engineering_database()
        if not isinstance(actor, str) or not actor.strip() or not isinstance(changes, list) or not 1 <= len(changes) <= 1000:
            raise DeviceCatalogIntegrityError("publisher actor and 1-1000 changes required")
        staged_changes = json.loads(_encoded(changes))
        seen: set[tuple[str, str]] = set()
        for change in staged_changes:
            try:
                data = dict(change["record"])
                data["cpu_architectures"] = tuple(data["cpu_architectures"])
                record = DeviceCatalogRecord(**data)
                q = change["qualification"]
            except (KeyError, TypeError, ValueError) as exc:
                raise DeviceCatalogIntegrityError("malformed staged Catalog record") from exc
            if not isinstance(q, dict):
                raise DeviceCatalogIntegrityError("malformed staged qualification")
            self._validate_publication(record, q)
            if q.get("catalog_level", 0) >= 2:
                reviewed = self._validate_l2_source(record, q)
                self._validate_l2_applicability(record, q, reviewed)
                if q["publication_evidence"].get("source_path"):
                    packet = Path(q["publication_evidence"]["source_path"]).read_bytes()
                    packet_digest = hashlib.sha256(packet).hexdigest()
                    if packet_digest != q["publication_evidence"]["source_sha256"]:
                        raise DeviceCatalogIntegrityError("reviewed packet changed during staging")
                    packet_id = self._store_evidence("PLASMA reviewed qualification", record.identifier,
                                                     packet_digest, packet, actor=actor)
                    q["publication_evidence"].pop("source_path")
                    q["publication_evidence"]["reviewed_evidence_id"] = packet_id
            key = _identity(record)
            if key in seen:
                raise DeviceCatalogIntegrityError("duplicate exact ICPN in staging")
            seen.add(key)
        with sqlite3.connect(self.path, timeout=10) as conn:
            self._init_schema(conn)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE")
            parent = conn.execute("SELECT revision_sha256 FROM active_catalog_revision WHERE singleton=1").fetchone()
            if parent is None:
                raise DeviceCatalogIntegrityError("no active Catalog revision")
            self._read_revision(conn, parent[0])
            stage_id = self._stage_fingerprint(parent[0], actor, staged_changes)
            existing = conn.execute(
                "SELECT parent_revision,actor,changes_json FROM catalog_staging WHERE stage_id=?", (stage_id,)
            ).fetchone()
            staged_row = (parent[0], actor, _encoded(staged_changes))
            if existing is not None:
                if existing != staged_row:
                    raise DeviceCatalogIntegrityError("staging fingerprint collision or altered payload")
                return stage_id
            conn.execute("INSERT INTO catalog_staging VALUES (?, ?, ?, ?)", (stage_id, *staged_row))
            conn.execute("INSERT INTO catalog_audit_events(action,actor,predecessor,revision_sha256,detail) VALUES (?,?,?,?,?)",
                         ("STAGE", actor, parent[0], stage_id, "validated input"))
        return stage_id

    def validate_changes(self, changes: list[dict[str, Any]]) -> list[dict[str, str]]:
        """Preview an official batch without staging or changing the active snapshot."""
        self._require_engineering_database()
        if not isinstance(changes, list) or not changes or len(changes) > 1000:
            raise DeviceCatalogIntegrityError("1-1000 official changes required")
        active = self.read_active()
        seen: set[tuple[str, str]] = set()
        preview = []
        for change in changes:
            try:
                data = dict(change["record"])
                data["cpu_architectures"] = tuple(data["cpu_architectures"])
                record = DeviceCatalogRecord(**data)
                q = change["qualification"]
            except (KeyError, TypeError, ValueError) as exc:
                raise DeviceCatalogIntegrityError("malformed official candidate") from exc
            if not isinstance(q, dict):
                raise DeviceCatalogIntegrityError("malformed official qualification")
            self._validate_publication(record, q)
            if q["catalog_level"] >= 2:
                reviewed = self._validate_l2_source(record, q)
                self._validate_l2_applicability(record, q, reviewed)
            key = _identity(record)
            if key in seen:
                raise DeviceCatalogIntegrityError("duplicate exact ICPN in official batch")
            seen.add(key)
            old = active.qualifications.get(key)
            if old and old.get("catalog_level") == 3 and (old != q or active.catalog.resolve(record.vendor, record.identifier) != record):
                raise DeviceCatalogIntegrityError("L3 revision requires separately authorized revocation")
            preview.append({"vendor": record.vendor, "identifier": record.identifier, "status": "MODIFIED" if old else "ADDED"})
        return preview

    def publish_staged(self, stage_id: str, *, actor: str) -> str:
        self._require_engineering_database()
        with sqlite3.connect(self.path, timeout=10) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE")
            stage = conn.execute("SELECT parent_revision,actor,changes_json FROM catalog_staging WHERE stage_id=?", (stage_id,)).fetchone()
            active = conn.execute("SELECT revision_sha256 FROM active_catalog_revision WHERE singleton=1").fetchone()
            if stage is None and active is not None:
                prior = conn.execute(
                    "SELECT revision_sha256 FROM catalog_audit_events WHERE action='PUBLISH' AND actor=? AND detail=? ORDER BY event_id DESC LIMIT 1",
                    (actor, stage_id),
                ).fetchone()
                if prior is not None and prior[0] == active[0]:
                    return active[0]
            if stage is None or active is None or stage[0] != active[0] or stage[1] != actor:
                raise DeviceCatalogIntegrityError("staging missing, stale or actor mismatch")
            changes = json.loads(stage[2])
            if not isinstance(changes, list) or not changes or self._stage_fingerprint(stage[0], stage[1], changes) != stage_id:
                raise DeviceCatalogIntegrityError("staged approval fingerprint mismatch")
            parent = self._read_revision(conn, active[0])
            self._verify_snapshot_evidence(parent)
            source_revision = _digest({"parent": active[0], "stage": stage_id})
            records = {_identity(row): row for row in parent.catalog.records}
            qualifications = dict(parent.qualifications)
            for change in changes:
                data = dict(change["record"])
                data["cpu_architectures"] = tuple(data["cpu_architectures"])
                record = DeviceCatalogRecord(**data)
                q = dict(change["qualification"])
                self._validate_publication(record, q)
                if q["catalog_level"] >= 2:
                    reviewed = self._validate_l2_source(record, q)
                    self._validate_l2_applicability(record, q, reviewed)
                key = _identity(record)
                old = qualifications.get(key)
                if old and old.get("catalog_level") == 3:
                    if q != old or records.get(key) != record:
                        raise DeviceCatalogIntegrityError("L3 revision requires separately authorized revocation")
                    # An unchanged L3 is not a new promotion. Preserve its
                    # approved identity, readiness, and qualification bytes.
                    continue
                # This marker prevents legacy display enrichers from claiming authority
                # over data they have never reviewed.
                if q["catalog_level"] >= 2:
                    q["publication_evidence"] = {
                        field: value for field, value in q["publication_evidence"].items()
                        if field != "source_path"
                    }
                    q["publication_evidence"]["reviewer"] = reviewed["reviewer"]
                    q["publication_evidence"]["fact_references"] = reviewed["fact_references"]
                    q["publication_evidence"]["official_exact_source"] = reviewed["official_exact_source"]
                    q["publication_evidence"]["applicability"] = reviewed["applicability"]
                q["data_only_publication"] = True
                records[key], qualifications[key] = replace(
                    record, catalog_revision_sha256=source_revision
                ), q
            ordered = sorted(records.values(), key=lambda r: _identity(r))
            catalog = DeviceCatalog(ordered, catalog_id=parent.catalog.catalog_id,
                                    catalog_version=parent.catalog.catalog_version,
                                    status=parent.catalog.status,
                                    revision_sha256=source_revision,
                                    source_count=parent.catalog.source_count)
            rows = [(key[0], key[1], _encoded(asdict(row)), _encoded(qualifications[key]))
                    for row in ordered for key in [_identity(row)]]
            if any(q.get("data_only_publication") and q.get("catalog_level", 0) >= 2
                   and not q.get("publication_evidence", {}).get("reviewed_evidence_id")
                   for q in qualifications.values()):
                raise DeviceCatalogIntegrityError("published L2 requires durable Evidence Revision")
            metadata = self._metadata(catalog)
            revision = self._fingerprint(metadata, rows)
            if conn.execute("SELECT 1 FROM catalog_revisions WHERE revision_sha256=?", (revision,)).fetchone() is None:
                conn.execute("INSERT INTO catalog_revisions VALUES (?,?,?,?)",
                             (revision, catalog.revision_sha256, _encoded(metadata), len(rows)))
                conn.executemany("INSERT INTO catalog_records VALUES (?,?,?,?,?,?)",
                                 ((revision, i, *row) for i, row in enumerate(rows)))
            self._read_revision(conn, revision)
            conn.execute("UPDATE active_catalog_revision SET revision_sha256=? WHERE singleton=1", (revision,))
            conn.execute("DELETE FROM catalog_staging WHERE stage_id=?", (stage_id,))
            conn.execute("INSERT INTO catalog_audit_events(action,actor,predecessor,revision_sha256,detail) VALUES (?,?,?,?,?)",
                         ("PUBLISH", actor, active[0], revision, stage_id))
        return revision

    def rollback(self, revision: str, *, actor: str) -> None:
        if not actor.strip():
            raise DeviceCatalogIntegrityError("rollback actor required")
        with sqlite3.connect(self.path, timeout=10) as conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute("SELECT revision_sha256 FROM active_catalog_revision WHERE singleton=1").fetchone()
            if previous is None:
                raise DeviceCatalogIntegrityError("no active Catalog revision")
            target = self._read_revision(conn, revision)
            current = self._read_revision(conn, previous[0])
            if conn.execute("PRAGMA user_version").fetchone()[0] == PRODUCT_SCHEMA_VERSION:
                self._require_product_schema(conn)
            else:
                self._verify_snapshot_evidence(target, strict=True)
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
            self._init_local_schema(conn)
            rows = conn.execute("SELECT profile_json FROM controller_overlays WHERE namespace='user_catalog' ORDER BY vendor_key,icpn_key").fetchall()
        return [json.loads(row[0]) for row in rows]

    def linked_customer_profiles(
        self, official_keys: set[tuple[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        """Read customer-owned links without granting Job authority.

        An optional caller-owned snapshot keyset keeps Selector origin labels
        consistent with the exact Catalog revision searched, without a second
        full SQLite Catalog scan.
        """
        if official_keys is None:
            snapshot = self.read_active()
            official_keys = {_identity(row) for row in snapshot.catalog.records}
        with sqlite3.connect(self.path) as conn:
            self._init_local_schema(conn)
            rows = conn.execute(
                "SELECT profile_json FROM controller_overlays "
                "WHERE namespace='official_profile_link' ORDER BY vendor_key,icpn_key"
            ).fetchall()
        linked = []
        for (payload,) in rows:
            entry = json.loads(payload)
            identity = entry["record"]
            is_official = (identity["vendor"].casefold(), identity["identifier"].casefold()) in official_keys
            linked.append({
                **entry,
                "ic_origin": "OFFICIAL" if is_official else "CUSTOMER",
                "profile_origin": "CUSTOMER",
                "link_status": "ACTIVE" if is_official else "PENDING_OFFICIAL",
                "verification": "UNVERIFIED",
            })
        return linked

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
            self._init_local_schema(conn)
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
            self._init_local_schema(conn)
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
            self._init_local_schema(conn)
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

    # ------------------------------------------------ Programming Profiles (v4)
    #
    # Controller-local Programming Profile v2 configurations: a separate
    # authority from the Official Catalog in the same database. Official
    # Publication and Rollback only touch catalog_* rows and the active
    # revision pointer, so they never rewrite, roll back or delete a Profile.
    # A Profile names its IC by the stable Exact ICPN, never a revision row.
    # Every save is a new immutable revision; delete only marks the Profile,
    # so a Batch, Receipt or Recovery can always read the snapshot it ran.

    @staticmethod
    def _init_profile_schema(conn: sqlite3.Connection) -> None:
        CatalogSqliteShadowRepository._init_local_schema(conn)
        if conn.execute("PRAGMA user_version").fetchone()[0] == PRODUCT_SCHEMA_VERSION:
            return
        CatalogSqliteShadowRepository._init_profile_tables(conn)
        if conn.execute("PRAGMA user_version").fetchone()[0] < PROFILE_SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {PROFILE_SCHEMA_VERSION}")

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
            self._init_profile_schema(conn)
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
            self._init_profile_schema(conn)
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
                or conn.execute("PRAGMA foreign_key_check").fetchall() \
                or conn.execute("PRAGMA user_version").fetchone()[0] not in (*READABLE_SCHEMA_VERSIONS, PRODUCT_SCHEMA_VERSION):
            raise DeviceCatalogIntegrityError("SQLite Catalog backup integrity failure")
        if conn.execute("PRAGMA user_version").fetchone()[0] == PRODUCT_SCHEMA_VERSION:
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
                source_version = backup.execute("PRAGMA user_version").fetchone()[0]
                target_version = 0
                if self.path.exists():
                    with closing(self._ro()) as existing:
                        target_version = existing.execute("PRAGMA user_version").fetchone()[0]
                        if target_version == 0 and existing.execute(
                                "SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                            raise DeviceCatalogIntegrityError("refusing to replace unknown SQLite schema")
                product = (source_version == PRODUCT_SCHEMA_VERSION or target_version == PRODUCT_SCHEMA_VERSION
                           or os.environ.get("PLASMA_CATALOG_PRODUCT_ONLY") == "1")
                if product:
                    if source_version != PRODUCT_SCHEMA_VERSION or target_version not in (0, PRODUCT_SCHEMA_VERSION):
                        raise DeviceCatalogIntegrityError("product restore requires current-format backup")
                    if expected_backup_sha256 is None:
                        raise DeviceCatalogIntegrityError("trusted backup SHA-256 required")
                    self._read_revision(backup, active[0])
                with closing(sqlite3.connect(self.path, timeout=10)) as target:
                    backup.backup(target)
                    self._verify_database(target)
                    target.execute("INSERT INTO catalog_audit_events(action,actor,predecessor,"
                                   "revision_sha256,detail) VALUES (?,?,?,?,?)",
                                   ("RESTORE", actor, None, active[0], "trusted verified backup" if product else "verified backup"))
                    target.commit()

    def history(self) -> dict[str, Any]:
        with sqlite3.connect(self.path) as conn:
            self._init_local_schema(conn)
            active = conn.execute("SELECT revision_sha256 FROM active_catalog_revision WHERE singleton=1").fetchone()
            revisions = conn.execute("SELECT revision_sha256,row_count FROM catalog_revisions ORDER BY rowid DESC LIMIT 100").fetchall()
            audit = conn.execute("SELECT action,actor,predecessor,revision_sha256,detail,created_at FROM catalog_audit_events ORDER BY event_id DESC LIMIT 100").fetchall()
        return {"active_revision": active[0] if active else None, "revisions": [{"revision": r, "count": n} for r, n in revisions], "audit": [dict(zip(("action", "actor", "predecessor", "revision", "detail", "created_at"), row)) for row in audit]}

    def evidence_history(self) -> list[dict[str, str]]:
        with sqlite3.connect(self.path) as conn:
            self._init_schema(conn)
            rows = conn.execute("SELECT evidence_id,source_authority,source_reference,source_revision,acquired_at FROM catalog_evidence ORDER BY acquired_at DESC LIMIT 100").fetchall()
        result = []
        for evidence_id, authority, reference, source_revision, acquired_at in rows:
            self._read_evidence(evidence_id)
            result.append({"evidence_id": evidence_id, "authority": authority, "reference": reference, "source_revision": source_revision, "acquired_at": acquired_at})
        return result

    def diff_revision(self, revision: str) -> list[dict[str, Any]]:
        with sqlite3.connect(self.path) as conn:
            self._init_local_schema(conn)
            active = conn.execute("SELECT revision_sha256 FROM active_catalog_revision WHERE singleton=1").fetchone()
            if active is None:
                raise DeviceCatalogIntegrityError("no active Catalog revision")
            current, target = self._read_revision(conn, active[0]), self._read_revision(conn, revision)
        before = {_identity(r): {"record": asdict(r), "qualification": current.qualifications.get(_identity(r))} for r in current.catalog.records}
        after = {_identity(r): {"record": asdict(r), "qualification": target.qualifications.get(_identity(r))} for r in target.catalog.records}
        return [{"vendor": k[0], "identifier": k[1], "status": "ADDED" if k not in before else "REMOVED" if k not in after else "MODIFIED", "before": before.get(k), "after": after.get(k)} for k in sorted(before.keys() | after.keys()) if before.get(k) != after.get(k)]

    def verify_parity(
        self, manifest_path: Path, *, qualification_registry: ProgrammingQualificationRegistry | None = None
    ) -> CatalogShadowSnapshot:
        """Compare full canonical rows, source lock, qualification and representative search."""
        reference = DeviceCatalog.from_manifest(Path(manifest_path))
        snapshot = self.read_active()
        if reference.records != snapshot.catalog.records or reference.metadata != snapshot.catalog.metadata:
            raise DeviceCatalogIntegrityError("SQLite and canonical manifest full-record parity mismatch")
        expected = self._prepared_rows(reference, qualification_registry)
        stored = [
            (_identity(r)[0], _identity(r)[1], _encoded(asdict(r)),
             _encoded(snapshot.qualifications[_identity(r)]) if _identity(r) in snapshot.qualifications else None)
            for r in snapshot.catalog.records
        ]
        if expected != stored or snapshot.revision_sha256 != self._fingerprint(self._metadata(reference), expected):
            raise DeviceCatalogIntegrityError("SQLite qualification source/projection parity mismatch")
        return snapshot


def main() -> int:
    parser = argparse.ArgumentParser(description="Manager-owned SQLite Catalog import and data-only publisher")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, default=default_catalog_manifest_path())
    parser.add_argument("--with-qualification", action="store_true")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--stage-file", type=Path, help="JSON list of exact record/qualification changes")
    action.add_argument("--publish-stage", help="validated stage digest")
    action.add_argument("--rollback", help="previous published revision digest")
    action.add_argument("--acquire-evidence", type=Path,
                        help="JSON official source request: manufacturer, exact_icpn, kind, source_revision")
    action.add_argument("--local-file", type=Path, help="JSON local Profile with namespace/manufacturer/icpn/profile")
    action.add_argument("--export-product", type=Path, help="export an approved engineering revision to a fresh product artifact")
    action.add_argument("--install-product", type=Path, help="install a trusted product artifact into an existing v5 Catalog")
    action.add_argument("--seed-product", type=Path, help="first install a trusted product artifact; never overwrite")
    parser.add_argument("--expected-product-revision", help="trusted revision for product installation")
    parser.add_argument("--expected-parent", help="expected active product revision")
    parser.add_argument("--expected-source-revision", help="trusted engineering revision required for product export")
    parser.add_argument("--expected-backup-sha256", help="trusted complete backup digest required for product restore")
    action.add_argument("--backup", type=Path,
                        help="consistent snapshot of the whole database (incl. Programming Profiles)")
    action.add_argument("--restore", type=Path, help="verified backup to restore over --db")
    parser.add_argument("--actor", help="authorized publisher identity (required for writes)")
    args = parser.parse_args()
    repository = CatalogSqliteShadowRepository(args.db)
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
    if args.export_product:
        if not args.actor or not args.expected_source_revision:
            parser.error("--actor and --expected-source-revision are required for product export")
        revision = repository.export_product_snapshot(args.export_product, expected_source_revision=args.expected_source_revision, actor=args.actor)
        print(_encoded({"result": "PRODUCT_EXPORTED", "revision_sha256": revision, "runtime_cutover": False}))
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
    if args.stage_file or args.publish_stage or args.rollback or args.local_file or args.acquire_evidence:
        if not args.actor:
            parser.error("--actor is required for publication and local writes")
        if args.acquire_evidence:
            request = json.loads(args.acquire_evidence.read_text(encoding="utf-8"))
            record = repository.read_active().catalog.resolve(request["manufacturer"], request["exact_icpn"])
            if record is None:
                raise DeviceCatalogIntegrityError("official Exact ICPN not in active Catalog")
            evidence_id = repository.acquire_exact_evidence(
                record, kind=request["kind"], source_revision=request["source_revision"], actor=args.actor
            )
            result = {"result": "EVIDENCE_VERIFIED", "evidence_id": evidence_id}
        elif args.stage_file:
            stage_id = repository.stage_revision(json.loads(args.stage_file.read_text(encoding="utf-8")), actor=args.actor)
            result = {"result": "STAGED", "stage_id": stage_id, "active_revision": repository.read_active().revision_sha256}
        elif args.publish_stage:
            revision = repository.publish_staged(args.publish_stage, actor=args.actor)
            result = {"result": "PUBLISHED", "revision_sha256": revision}
        elif args.rollback:
            repository.rollback(args.rollback, actor=args.actor)
            result = {"result": "ROLLED_BACK", "revision_sha256": args.rollback}
        else:
            local = json.loads(args.local_file.read_text(encoding="utf-8"))
            repository.put_local_profile(local["namespace"], local["manufacturer"],
                                         local["exact_icpn"], local["profile"], actor=args.actor)
            result = {"result": "LOCAL_PROFILE_STORED", "namespace": local["namespace"]}
        print(_encoded(result))
        return 0
    qualifications = None
    if args.with_qualification:
        from .programming_qualification import get_default_programming_qualification_registry
        qualifications = get_default_programming_qualification_registry()
    revision = repository.import_verified_manifest(args.manifest, qualification_registry=qualifications)
    snapshot = repository.verify_parity(args.manifest, qualification_registry=qualifications)
    print(_encoded({
        "result": "SHADOW_PARITY_PASS",
        "revision_sha256": revision,
        "exact_icpn_count": snapshot.size,
        "qualification_count": len(snapshot.qualifications),
        "runtime_cutover": False,
        "physical_validation": "NOT_RUN",
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
