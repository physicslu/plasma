"""Source-only Catalog publication and Evidence operations, reused by the existing SQLite repository.

Not shipped in Controller Wheel or PPU ZIPAPP. Product validation and v5
storage remain in catalog_sqlite_repository / catalog_product_projection.
"""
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

from .catalog_sqlite_repository import (CatalogShadowSnapshot, CatalogSqliteShadowRepository,
                                        _encoded, _digest, _identity, SCHEMA_VERSION,
                                        PROFILE_SCHEMA_VERSION, PRODUCT_SCHEMA_VERSION,
                                        READABLE_SCHEMA_VERSIONS, _SHA256)

from .device_catalog import (
    DeviceCatalog,
    DeviceCatalogIntegrityError,
    DeviceCatalogRecord,
    default_catalog_manifest_path,
)

if TYPE_CHECKING:
    from .programming_qualification import ProgrammingQualificationRegistry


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
    from .catalog_engineering_display import prepare_product_display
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


def evidence_history(self) -> list[dict[str, str]]:
    with sqlite3.connect(self.path) as conn:
        self._init_schema(conn)
        rows = conn.execute("SELECT evidence_id,source_authority,source_reference,source_revision,acquired_at FROM catalog_evidence ORDER BY acquired_at DESC LIMIT 100").fetchall()
    result = []
    for evidence_id, authority, reference, source_revision, acquired_at in rows:
        self._read_evidence(evidence_id)
        result.append({"evidence_id": evidence_id, "authority": authority, "reference": reference, "source_revision": source_revision, "acquired_at": acquired_at})
    return result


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


def init_engineering_tables(conn: sqlite3.Connection) -> None:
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
