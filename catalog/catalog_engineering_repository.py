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
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

from plasma_web.catalog_sqlite_repository import (CatalogShadowSnapshot, CatalogSqliteShadowRepository,
                                        _encoded, _digest, _identity, SCHEMA_VERSION,
                                        PROFILE_SCHEMA_VERSION, PRODUCT_SCHEMA_VERSION,
                                        READABLE_SCHEMA_VERSIONS, _SHA256)

from plasma_web.device_catalog import (
    DeviceCatalog,
    DeviceCatalogIntegrityError,
    DeviceCatalogRecord,
    default_catalog_manifest_path,
)

if TYPE_CHECKING:
    from catalog.qualification.programming_qualification import ProgrammingQualificationRegistry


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


def import_verified_manifest(
    self,
    manifest_path: Path,
    *,
    qualification_registry: ProgrammingQualificationRegistry | None = None,
) -> str:
    """Atomic, idempotent *shadow-only* import of verified manifest bytes."""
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
    from plasma_web.catalog_product_projection import project_product_display, project_product_qualification, project_product_record
    from catalog.catalog_engineering_display import prepare_product_display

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
    manifest = default_catalog_manifest_path()
    canonical_catalog = DeviceCatalog.from_manifest(manifest)
    accepted = _read_accepted_results(manifest, canonical_catalog)
    rows = []
    for record in source.catalog.records:
        key = _identity(record)
        q = source.qualifications.get(key)
        if not isinstance(q, dict):
            raise DeviceCatalogIntegrityError("engineering qualification missing")
        canonical = canonical_catalog.resolve(record.vendor, record.identifier)
        entry = accepted.get(key)
        canonical_q = entry[4] if entry is not None else None
        projected = project_product_qualification(record, q)
        if q.get("data_only_publication") is True:
            # Engineering stages retain their independent exact evidence
            # validation above. They do not grant a runtime authorization.
            self._validate_publication(record, q)
            display = prepare_product_display(
                record, q, canonical_record=canonical, canonical_qualification=canonical_q)
            projected["product_display"] = project_product_display(record, display)
        else:
            expected = None if canonical_q is None else {
                name: val for name, val in canonical_q.items() if name != "product_display"
            }
            if (record != canonical or entry is None or
                    entry[2] != _accepted_identity_digest(record) or
                    {name: val for name, val in projected.items() if name != "product_display"} != expected):
                raise DeviceCatalogIntegrityError("unapproved engineering qualification drift")
            # Only committed accepted information crosses the Product boundary.
            projected = canonical_q
            record = replace(record, catalog_revision_sha256=entry[3]["source_revision_sha256"])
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
    from catalog.qualification.openocd_software_qualification import _git_blob_sha1
    from plasma_web.runtime_evidence_root import default_runtime_evidence_root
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
        from catalog.qualification.openocd_software_qualification import _git_blob_sha1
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
    from plasma_web.device_catalog import get_default_device_catalog
    from catalog.qualification.programming_qualification import get_default_programming_qualification_registry

    catalog = get_default_device_catalog()
    canonical = catalog.resolve(record.vendor, record.identifier)
    if canonical is None:
        raise DeviceCatalogIntegrityError("L2 exact applicability authority missing")
    if any(
        getattr(record, field) != getattr(canonical, field)
        for field in ("vendor", "identifier", "family", "subfamily", "plasma_series",
                      "package", "pin_count", "flash_size", "temperature_grade",
                      "option_suffix", "base_device", "target_config",
                      "source_authority", "source_reference", "source_type")
    ):
        raise DeviceCatalogIntegrityError("L2 exact ICPN/source applicability is not admitted")
    admitted = None
    if q.get("catalog_level") == 2:
        admitted = _source_locked_existing_vfq_l2(canonical) or _data_owned_existing_l2(catalog, canonical)
    elif q.get("catalog_level") == 3:
        admitted = _source_locked_f1_hil(catalog, canonical)
        if admitted is None:
            raise DeviceCatalogIntegrityError("L3 lacks a locked Exact software and physical authority")
    if admitted is None:
        admitted = get_default_programming_qualification_registry().describe(record.vendor, record.identifier)
    if admitted.get("state") == "SUPPORTED" and admitted.get("catalog_level") in (2, 3):
        if (any(q.get(field) != admitted.get(field)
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
    from catalog.qualification.openocd_software_qualification import _git_blob_sha1
    from plasma_web.runtime_evidence_root import default_runtime_evidence_root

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
    from types import SimpleNamespace
    from catalog.qualification.openocd_software_qualification import (
        HISTORICAL_PROVIDER, SOURCE_LOCK_REL, OpenOCDSoftwareQualificationRegistry,
    )

    # The Exact packet locks the documentary source, which in turn locks
    # its historical OpenOCD authority. Reuse the existing Unified rebind
    # check on the resulting metadata without opening the historical cohorts.
    try:
        # The immutable v1 source metadata is shared with the reviewed
        # historical STM32F1 cohort. A new packet cannot replace that anchor.
        historical_blob = "cd51329857250a24fcb5cc34b14d20076f648462"
        if source["evidence"]["openocd"]["source_lock_git_blob_sha1"] != historical_blob:
            raise DeviceCatalogIntegrityError("L2 historical Provider source lock drift")
        historical_lock = json.loads(read_locked({
            "path": SOURCE_LOCK_REL, "git_blob_sha1": historical_blob,
        }))
        files = historical_lock["files"]
        historical = {
            **HISTORICAL_PROVIDER, "version": HISTORICAL_PROVIDER["source_tag"].removeprefix("v"),
            "target_config": files["target_config"]["path"],
            "flash_driver": Path(files["flash_driver"]["path"]).stem,
        }
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise DeviceCatalogIntegrityError("L2 historical Provider source lock unavailable") from exc
    provider_keys = ("provider_id", "version", "source_commit", "runtime_id",
                     "target_config", "flash_driver")
    if (historical_lock.get("provider") != HISTORICAL_PROVIDER
            or qualification.get("provider_source_lock_id") != historical_lock.get("source_lock_id")
            or not isinstance(qualification.get("provider"), dict)
            or any(qualification["provider"].get(key) != historical[key] for key in provider_keys)):
        raise DeviceCatalogIntegrityError("L2 Provider release is not qualified")
    admitted_provider = SimpleNamespace()
    OpenOCDSoftwareQualificationRegistry._rebind_to_unified_provider(
        admitted_provider, root, historical_lock, historical,
    )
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


def _read_f1_evidence(root: Path, lock: dict[str, str]) -> bytes:
    from catalog.qualification.openocd_software_qualification import _git_blob_sha1

    path = (root / lock["path"]).resolve()
    if not path.is_relative_to(root.resolve()):
        raise DeviceCatalogIntegrityError("L2 F1 source outside authority root")
    data = path.read_bytes()
    if _git_blob_sha1(data) != lock["git_blob_sha1"]:
        raise DeviceCatalogIntegrityError(f"L2 F1 source lock drift: {lock['path']}")
    return data


def _data_owned_existing_l2(catalog: DeviceCatalog, record: DeviceCatalogRecord):
    """Use the canonical delta resolver for a single data-owned engineering Exact."""
    from catalog.qualification.data_qualification import affected_source_qualification
    from catalog.qualification.physical_compatibility import get_default_physical_compatibility_registry
    from catalog.qualification.family_ready import get_default_family_ready_registry
    from plasma_web.runtime_evidence_root import default_runtime_evidence_root

    root = default_runtime_evidence_root()
    if root is None:
        return None
    key = record.vendor, record.identifier
    candidates, _ = affected_source_qualification(
        root, root, catalog, catalog, set(), (), identity_changes={key},
    )
    loads = [load for exact, load, is_candidate, _ in candidates
             if key in exact and load is not None and not is_candidate]
    if not loads or get_default_physical_compatibility_registry().verified_for(*key) or (
            get_default_family_ready_registry().for_exact(*key)):
        return None
    if len(loads) != 1:
        raise DeviceCatalogIntegrityError("L2 ambiguous data-owned Exact source")
    provider = loads[0]()
    if set(provider.reviewed_exact_keys) != {key}:
        raise DeviceCatalogIntegrityError("L2 Provider outside selected Exact source scope")
    raw = provider.describe(*key)
    return {**raw, "schema_version": "2.0.0", "state": raw["software_state"],
            "catalog_level": 2 if raw["software_state"] == "SUPPORTED" else 1,
            "qualification_gaps": raw.get("qualification_gaps", [])}


def _source_locked_existing_vfq_l2(record: DeviceCatalogRecord):
    """Reconstitute an existing medium-density VFQFPN Exact from original engineering evidence."""
    from catalog.qualification.openocd_software_qualification import (
        VFQFPN36_QUALIFICATION_REL, OpenOCDSoftwareQualificationRegistry,
    )
    from catalog.qualification.physical_compatibility import get_default_physical_compatibility_registry
    from catalog.qualification.family_ready import get_default_family_ready_registry
    from plasma_web.runtime_evidence_root import default_runtime_evidence_root

    if (record.vendor, record.subfamily, record.package, record.pin_count) != (
            "STMicroelectronics", "STM32F103", "VFQFPN", "36"):
        return None
    root = default_runtime_evidence_root()
    try:
        packet = json.loads(_read_f1_evidence(root, {
            "path": VFQFPN36_QUALIFICATION_REL, "git_blob_sha1": "20732afcb8dcd6bdec709c9f429c3281b58742a5",
        }))
        exact = next((row for row in packet["records"] if row["icpn"] == record.identifier), None)
        if exact is None or exact["density"] != "medium":
            return None
        identity_bytes = _read_f1_evidence(root, packet["production_catalog"])
        CatalogEngineeringRepository._validate_exact_content(
            record, "locked_production_identity", identity_bytes, packet["production_catalog"]["git_blob_sha1"],
        )
        for lock in packet["source_locks"]:
            _read_f1_evidence(root, lock)
        geometry_id = exact["geometry_profile_id"]
        _read_f1_evidence(root, {
            "path": f"data/ic-support/profiles/memory-geometry/{geometry_id}.json",
            "git_blob_sha1": exact["geometry_git_blob_sha1"],
        })
        key = record.vendor, record.identifier
        if (get_default_physical_compatibility_registry().verified_for(*key)
                or get_default_family_ready_registry().for_exact(*key)):
            return None
        profile = exact["programming_profile_id"]
        authority = _source_locked_f1_provider(record, profile)
        if authority.historical_source_lock_id != packet["provider_source_lock_id"]:
            raise DeviceCatalogIntegrityError("L2 VFQFPN source Provider binding mismatch")
        group = authority._programming_groups_by_profile[profile]
        authority._operation_qualification_by_profile = {profile: group["operation_qualification"]}
        authority._records = {key: {
            **exact, "software_state": "SUPPORTED", "memory_geometry_profile_id": geometry_id,
        }}
        raw = OpenOCDSoftwareQualificationRegistry.describe(authority, *key)
        return {**raw, "schema_version": "2.0.0", "state": raw["software_state"],
                "catalog_level": 2, "qualification_gaps": raw.get("qualification_gaps", [])}
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise DeviceCatalogIntegrityError("L2 VFQFPN source authority unavailable") from exc


def _source_locked_f1_provider(record: DeviceCatalogRecord, profile_id: str, *, hil: bool = False):
    """Resolve one STM32F103 route through immutable reviewed release sources."""
    from types import SimpleNamespace
    from catalog.qualification.openocd_software_qualification import (
        HISTORICAL_PROVIDER, SOURCE_LOCK_REL, QUALIFICATION_V11_REL, XL_QUALIFICATION_REL,
        HIGH_QUALIFICATION_REL, MEDIUM_NONLQFP_QUALIFICATION_REL, MEDIUM_QUALIFICATION_REL,
        OpenOCDSoftwareQualificationRegistry, _git_blob_sha1,
    )
    from plasma_web.runtime_evidence_root import default_runtime_evidence_root

    root = default_runtime_evidence_root()

    def read(lock):
        return _read_f1_evidence(root, lock)

    try:
        source = json.loads(read({"path": SOURCE_LOCK_REL,
                                  "git_blob_sha1": "cd51329857250a24fcb5cc34b14d20076f648462"}))
        # This is the same reviewed v11 Git identity used by the
        # F102 release's predecessor lock. It grants no runtime access.
        v11 = json.loads(read({"path": QUALIFICATION_V11_REL,
                               "git_blob_sha1": "8e2307dfa1f0b36b17d7ba32a3671d4ba5e98498"}))
        v10 = json.loads(read(v11["existing_qualification"]))
        xl = profile_id == "stm32f1-xl-density-flash-v0"
        if xl:
            if v11["xl_qualification"]["path"] != XL_QUALIFICATION_REL:
                raise DeviceCatalogIntegrityError("L2 XL qualification source mismatch")
            packet = json.loads(read(v11["xl_qualification"]))
        else:
            path = (HIGH_QUALIFICATION_REL if hil and profile_id == "stm32f1-high-density-flash-v0"
                    else MEDIUM_QUALIFICATION_REL)
            v9 = json.loads(read(v10["predecessor_qualification"]))
            v8 = json.loads(read(v9["predecessor_qualification"]))
            cohort = next(item for item in v8["cohorts"] if item["qualification_path"] == path)
            packet = json.loads(read({**cohort, "path": path}))
        group = packet["manufacturer_programming_group"]
        if group["manufacturer_evidence"]["programming_profile_id"] != profile_id:
            raise DeviceCatalogIntegrityError("L2 F1 qualified source profile mismatch")
        matches = [row for row in packet["records"] if row["icpn"] == record.identifier]
        if hil and not matches and path == MEDIUM_QUALIFICATION_REL:
            added_lock = v9["added_cohort"]
            if added_lock["path"] != MEDIUM_NONLQFP_QUALIFICATION_REL:
                raise DeviceCatalogIntegrityError("L2 F1 package cohort source mismatch")
            added = json.loads(read(added_lock))
            matches = [row for row in added["records"] if row["icpn"] == record.identifier]
            if matches:
                if (added["reference_medium_qualification"]["path"] != path
                        or json.loads(read(added["reference_medium_qualification"])) != packet
                        or added["reference_programming_group_id"] != group["group_id"]
                        or added["provider"] != packet["provider"]
                        or added["provider_source_lock_id"] != packet["provider_source_lock_id"]):
                    raise DeviceCatalogIntegrityError("L2 F1 package reference lock mismatch")
                extra_applicability = json.loads(read(added["applicability_authority"]))
                for lock in extra_applicability["manufacturer_authority"].values():
                    if isinstance(lock, dict) and "path" in lock and "git_blob_sha1" in lock:
                        read(lock)
        if len(matches) > 1:
            raise DeviceCatalogIntegrityError("L2 ambiguous reviewed F1 Exact ICPN")
        exact = matches[0] if matches else None
        if exact and (exact["manufacturer"], exact["base_device"], exact["programming_profile_id"]) != (
                record.vendor, record.base_device, profile_id):
            raise DeviceCatalogIntegrityError("L2 reviewed F1 Exact identity mismatch")
        if xl:
            for key in ("target_extension_source_lock", "catalog_source_lock",
                        "ordering_source_lock", "programming_profile"):
                read(packet[key])
            read(json.loads(read(packet["manufacturer_source_lock"]))["documentary_review"])
            if exact:
                for key in ("geometry", "package_route"):
                    read(exact[key])
        else:
            exact_geometry = (f"data/ic-support/profiles/memory-geometry/"
                              f"{exact['memory_geometry_profile_id']}.json") if exact else None
            for key in ("local_evidence_locks", "authority_artifact_locks"):
                for rel, digest in packet[key].items():
                    if "/memory-geometry/" in rel and rel != exact_geometry:
                        continue
                    read({"path": rel, "git_blob_sha1": digest})
            if exact_geometry and exact_geometry not in packet["local_evidence_locks"]:
                raise DeviceCatalogIntegrityError("L2 F1 reviewed Exact geometry lock missing")
        # Other orders still require their independently reviewed Exact identity
        # and digest-locked package route in _validate_data_only_l2.
        historical = packet["provider"]
        if (source["provider"] != HISTORICAL_PROVIDER
                or packet["provider_source_lock_id"] != source["source_lock_id"]):
            raise DeviceCatalogIntegrityError("L2 F1 Provider source lock mismatch")
        holder = SimpleNamespace(_root=root,
                                 qualification_id="adr0002-phase2-openocd-012-stm32f103-vfqfpn36-10-v1",
                                 _programming_groups_by_profile={profile_id: group})
        OpenOCDSoftwareQualificationRegistry._rebind_to_unified_provider(holder, root, source, historical)
        key = record.vendor, record.identifier
        holder._records = {key: exact} if exact is not None else {}
        holder.reviewed_exact_keys = tuple(holder._records)
        holder._operation_qualification_by_profile = {profile_id: group["operation_qualification"]}
        holder.lookup = OpenOCDSoftwareQualificationRegistry.lookup.__get__(holder)
        holder.describe = OpenOCDSoftwareQualificationRegistry.describe.__get__(holder)
        return holder
    except (OSError, KeyError, StopIteration, TypeError, ValueError) as exc:
        raise DeviceCatalogIntegrityError("L2 scoped F1 Provider source unavailable") from exc


def _source_locked_f1_hil(catalog, record):
    """Resolve the reviewed Exact and, if derived, its original direct HIL anchor."""
    if (record.vendor, record.subfamily) != ("STMicroelectronics", "STM32F103"):
        return None
    from catalog.qualification.family_ready import (
        FamilyReadyRegistry, MANIFEST_REL, get_default_family_ready_registry,
    )
    from catalog.qualification.physical_compatibility import (
        PhysicalCompatibilityRegistry, get_default_physical_compatibility_registry,
    )
    from plasma_web.runtime_evidence_root import default_runtime_evidence_root
    from catalog.qualification.programming_qualification import ProgrammingQualificationRegistry

    scope = [record]
    medium = "stm32f1-medium-density-flash-v0"
    profile = medium
    key = record.vendor, record.identifier
    physical = get_default_physical_compatibility_registry()
    family = get_default_family_ready_registry()
    derived = family.for_exact(*key)
    if derived:
        profile = derived["programming_profile_id"]
        if profile not in (medium, "stm32f1-high-density-flash-v0"):
            return None
        anchor_id = derived["anchor_configuration_id"]
        anchors = [k for k in physical.exact_keys for q in physical.verified_for(*k)
                   if q["configuration_id"] == anchor_id and q["verification_type"] == "PPU_SITE"]
        if len(anchors) != 1 or (anchor := catalog.resolve(*anchors[0])) is None:
            raise DeviceCatalogIntegrityError("L3 Exact lacks a unique admitted direct HIL anchor")
        scope.append(anchor)
    elif not physical.verified_for(*key):
        return None
    providers = tuple(_source_locked_f1_provider(row, profile if row == record else medium, hil=True)
                      for row in scope)
    if any(not provider.reviewed_exact_keys for provider in providers):
        return None
    root = default_runtime_evidence_root()
    scoped_family = []
    if derived:
        # The loaded factory already verified the current manifest. Retain only
        # the target from that same original group, with its real guide and anchor.
        try:
            manifest = json.loads((root / MANIFEST_REL).read_bytes())
            source = next(g for g in manifest["family_groups"] if g["group_id"] == derived["group_id"])
            source_profile = next(p for p in source["profiles"]
                                  if p["programming_profile_id"] == profile and record.identifier in p["exact_icpns"])
        except (OSError, ValueError, KeyError, StopIteration, TypeError) as exc:
            raise DeviceCatalogIntegrityError("L3 Exact Family Ready source unavailable") from exc
        scoped_family = [{**source, "profiles": [{**source_profile, "exact_icpns": [record.identifier]}]}]
    configurations = [item for row in scope for item in physical.verified_for(row.vendor, row.identifier)]
    return ProgrammingQualificationRegistry(
        DeviceCatalog(scope, status="production"), providers,
        physical_compatibility=PhysicalCompatibilityRegistry(configurations, root=root),
        family_ready=FamilyReadyRegistry(scoped_family, root=root),
    ).describe(*key)


def _validate_data_only_l2(self, record: DeviceCatalogRecord, q: dict[str, Any],
                           reviewed: dict[str, Any]) -> None:
    """Data-only medium-density applicability; no exact static qualification allowlist."""
    from catalog.qualification.openocd_software_qualification import (
        APPLICABILITY_REL, _git_blob_sha1,
    )

    if q.get("catalog_level") != 2:
        raise DeviceCatalogIntegrityError("L2 requires a source-validated Provider applicability")
    from plasma_web.runtime_evidence_root import default_runtime_evidence_root

    # Do not initialize an OpenOCD provider to learn whether an unauthenticated
    # package / ordering assertion even belongs to this Exact ICPN.
    root = default_runtime_evidence_root()
    if root is None:
        raise DeviceCatalogIntegrityError("L2 manufacturer applicability source unavailable")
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
    if (record.vendor != applicability["manufacturer"] or record.family != applicability["family"]
            or route_authority.get("catalog_package") != record.package
            or route_authority.get("pin_count") != record.pin_count):
        raise DeviceCatalogIntegrityError("L2 manufacturer identity/geometry conflicts with ordering authority")
    if (route_authority.get("schema_version") != "catalog-package-route-authority-v1"
            or route_authority.get("status") != "reviewed_source_only"
            or route_authority.get("manufacturer") != record.vendor
            or route_authority.get("series") != record.subfamily
            or not isinstance(route_authority.get("exact_icpns"), list)
            or record.identifier not in route_authority["exact_icpns"]):
        raise DeviceCatalogIntegrityError("L2 package route lacks data-only applicability review")

    profile_id = q.get("programming", {}).get("programming_profile_id")
    provider = _source_locked_f1_provider(record, profile_id)
    group = provider._programming_groups_by_profile.get(profile_id)
    if not isinstance(group, dict):
        raise DeviceCatalogIntegrityError("L2 Provider/Profile/geometry/operations lack exact applicability")
    if (group.get("manufacturer") != record.vendor
            or group.get("series") != record.subfamily):
        raise DeviceCatalogIntegrityError("L2 Provider programming group drift")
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
    if (record.base_device != f"{record.subfamily}{pin_code}{flash_code}"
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
    if (route_authority.get("density_class") != group["density_class"]
            or route_authority.get("provider_source_lock_id") != provider.historical_source_lock_id):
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
    self._require_engineering_database()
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


class CatalogEngineeringRepository(CatalogSqliteShadowRepository):
    """Research-owned engineering Catalog (schema v1-v4).

    Extends the Product SQLite storage with source-manifest import, durable
    source Evidence, official staging/publication and the trusted export of
    the independent Product v5 artifact. The Product package never imports
    this class; the Product runtime reads only the published artifact.
    """

    ENGINEERING_SCHEMA = True

    def _require_engineering_database(self) -> None:
        with closing(self._ro()) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == PRODUCT_SCHEMA_VERSION:
                raise DeviceCatalogIntegrityError("engineering Catalog operation requires engineering database")
            if version not in READABLE_SCHEMA_VERSIONS:
                raise DeviceCatalogIntegrityError("unsupported SQLite Catalog schema")

    _init_engineering_tables = staticmethod(init_engineering_tables)
    _prepared_rows = staticmethod(_prepared_rows)
    import_verified_manifest = import_verified_manifest
    export_product_snapshot = export_product_snapshot
    verify_parity = verify_parity
    _evidence_file = _evidence_file
    _read_evidence = _read_evidence
    _store_evidence = _store_evidence
    acquire_exact_evidence = acquire_exact_evidence
    _validate_exact_content = staticmethod(_validate_exact_content)
    _validate_l2_applicability = _validate_l2_applicability
    _validate_locked_l2 = _validate_locked_l2
    _fetch_official_exact_source = staticmethod(_fetch_official_exact_source)
    _validate_data_only_l2 = _validate_data_only_l2
    _validate_l2_source = _validate_l2_source
    _verify_snapshot_evidence = _verify_snapshot_evidence
    _stage_fingerprint = staticmethod(_stage_fingerprint)
    stage_revision = stage_revision
    validate_changes = validate_changes
    publish_staged = publish_staged
    evidence_history = evidence_history


def _accepted_identity_digest(record: DeviceCatalogRecord) -> str:
    # The manifest revision covers every family and changes on any admission.
    return _digest(asdict(replace(record, catalog_revision_sha256=None)))


def accepted_result_shard(manifest: Path, manufacturer: str, family: str) -> Path:
    """Canonical Git accepted-result owner; a manufacturer and family form the key."""
    for segment in (manufacturer, family):
        if not segment or segment in {".", ".."} or "/" in segment or "\\" in segment:
            raise DeviceCatalogIntegrityError("invalid accepted result owner")
    return manifest.parent / "accepted" / manufacturer.casefold() / (family.casefold() + ".json")


def _read_accepted_results(path: Path, catalog: DeviceCatalog):
    from catalog.qualification.data_qualification import _strict_json
    from plasma_web.device_catalog import _git_blob_sha

    root = path.parents[3]
    accepted = {}
    verified = {}
    expected = {
        (row.vendor.casefold(), row.family.casefold()): accepted_result_shard(path, row.vendor, row.family)
        for row in catalog.records
    }
    actual = set((path.parent / "accepted").glob("*/*.json"))
    if actual != set(expected.values()):
        raise DeviceCatalogIntegrityError("missing or unexpected accepted result file")
    for (vendor, family), file in sorted(expected.items()):
        grouped = _strict_json(file.read_bytes())
        if not isinstance(grouped, list) or not grouped:
            raise DeviceCatalogIntegrityError(f"invalid accepted result file: {file.name}")
        for result, proof, exact_rows in grouped:
            if (not exact_rows or "product_display" in result
                    or not isinstance(proof, dict) or set(proof) != {"data", "binding", "source_revision_sha256"}
                    or not isinstance(proof["data"], dict) or not isinstance(proof["binding"], str)
                    or not isinstance(proof["source_revision_sha256"], str)
                    or not _SHA256.fullmatch(proof["source_revision_sha256"])):
                raise DeviceCatalogIntegrityError("missing stored qualification binding")
            for relative, sha in proof["data"].items():
                evidence = Path(relative)
                if (evidence.is_absolute() or ".." in evidence.parts or not evidence.parts
                        or evidence.parts[0] not in {"data", "release", "docs"}):
                    raise DeviceCatalogIntegrityError("invalid accepted result source path")
                if relative not in verified:
                    locked = (root / evidence).resolve()
                    if not locked.is_relative_to(root.resolve()):
                        raise DeviceCatalogIntegrityError("accepted result evidence outside Catalog source root")
                    verified[relative] = _git_blob_sha(locked.read_bytes())
                if verified[relative] != sha:
                    raise DeviceCatalogIntegrityError("accepted result source lock drift: " + relative)
            for exact, identity_digest, display in exact_rows:
                key = (vendor, exact.casefold())
                if key in accepted:
                    raise DeviceCatalogIntegrityError(f"duplicate accepted result: {key}")
                accepted[key] = (exact, family, identity_digest, proof,
                                 {**result, "product_display": display})
    return accepted


def _canonical_input_delta(base_manifest, manifest, old, current, changed):
    """Find changed Exact inputs in the authenticated canonical sources."""
    from catalog.qualification.data_qualification import _strict_json

    before_root, after_root = base_manifest.parents[3], manifest.parents[3]
    base, candidate = (_strict_json(p.read_bytes()) for p in (base_manifest, manifest))
    before, after = (m.pop("sources") for m in (base, candidate))
    if base != candidate:
        raise DeviceCatalogIntegrityError("unproved Catalog metadata change")

    def source_rows(entries, root, parent):
        inputs, rows = {}, {}
        for entry in entries:
            path = (parent / entry["path"]).resolve().relative_to(root).as_posix()
            scope = (entry["manufacturer"].casefold(), entry["family"].casefold())
            if (scope in inputs or not path.startswith("data/device-catalog/research/")
                    or entry.keys() != {"manufacturer", "family", "path", "row_count",
                                        "git_blob_sha", "sha256"}
                    or any(path == x[0] for x in inputs.values())):
                raise DeviceCatalogIntegrityError("ambiguous canonical source ownership")
            inputs[scope] = (path, entry)
            with (root / path).open(encoding="utf-8", newline="") as stream:
                for fields in csv.DictReader(stream, strict=True):
                    if None in fields or None in fields.values():
                        raise DeviceCatalogIntegrityError("ill-formed canonical source row")
                    key = (scope[0], fields["icpn"].strip().casefold())
                    rows[key] = fields
        return inputs, rows

    before_inputs, before_rows = source_rows(before, before_root, base_manifest.parent)
    after_inputs, after_rows = source_rows(after, after_root, manifest.parent)
    if old.keys() != before_rows.keys() or current.keys() != after_rows.keys():
        raise DeviceCatalogIntegrityError("canonical source identity set drift")
    changed_exact = {k for k in current if after_rows[k] != before_rows.get(k)
                     or k not in old or _accepted_identity_digest(old[k]) != _accepted_identity_digest(current[k])}
    withdrawn = old.keys() - current.keys()
    if not (changed_exact or withdrawn):
        if before != after:
            raise DeviceCatalogIntegrityError("canonical source changed without an Exact delta")
        return set(), set(), set()

    scopes = {(current[k].vendor.casefold(), current[k].family.casefold()) for k in changed_exact}
    scopes |= {(old[k].vendor.casefold(), old[k].family.casefold())
               for k in (changed_exact & old.keys()) | withdrawn}
    altered = {key for key in before_inputs.keys() | after_inputs.keys()
               if before_inputs.get(key) != after_inputs.get(key)}
    if altered != scopes:
        raise DeviceCatalogIntegrityError("collateral canonical source change")
    owned = {manifest.relative_to(after_root).as_posix()}
    for scope in altered:
        for path, _ in (table[scope] for table in (before_inputs, after_inputs) if scope in table):
            if path in changed:
                owned.add(path)
    if not owned <= changed:
        raise DeviceCatalogIntegrityError("unauthenticated Catalog manifest delta")
    return owned, changed_exact, withdrawn


# These existing CI consumers read Catalog evidence; they do not own it.
# A path that is claimed as an input on either side is still verified.
_CATALOG_CI_CONSUMERS = frozenset({
    "data/device-catalog/research/adr0002_st_phase1_information_v1.py",
    "data/device-catalog/research/test_adr0002_st_phase1_information_v1.py",
    "data/device-catalog/research/test_validate_st_c5_exact_loader_matrix_v1.py",
    "data/ic-support/coverage_inventory.py",
    "data/ic-support/test_coverage_inventory.py",
})


def _candidate_binding_matches_source(binding, owner, changed_sources, root):
    return owner in changed_sources and _candidate_binding_has_locked_owner(binding, owner, root)


def _candidate_binding_has_locked_owner(binding, owner, root):
    from plasma_web.device_catalog import _git_blob_sha

    path, sep, digest = binding.partition("@")
    if not sep or path != owner:
        return False
    source = root / path
    if not source.is_file() and Path(path).parent == Path("catalog/qualification") and Path(path).suffix == ".py":
        # Engineering modules are not copied into the exported Catalog tree.
        from importlib.resources import files
        source = files("catalog.qualification").joinpath(Path(path).name)
    return source.is_file() and _git_blob_sha(source.read_bytes()) == digest


_MICROCHIP_ORIGINAL_IDENTITIES = {
    "PIC32MX": ("catalog/qualification/microchip_pic32mx_route_evidence.py",
                "data/device-catalog/research/microchip-phase1-remaining2441-exact-identity-v1.csv"),
    "SAML1X": ("catalog/qualification/microchip_saml1x_route_evidence.py",
               "data/device-catalog/research/microchip-saml1x-122-original-mcp-identity-v1.csv"),
}
_SAML1X_ORIGINAL_BLOB = "78aed7469e0edea4bcd0aa13d77aea3631796ede"


def _retained_microchip_exact_route(row, previous, binding, accepted_binding, changed_sources, root):
    """Retain a verified route only after independently checking unchanged Exact identity."""
    owner, original = _MICROCHIP_ORIGINAL_IDENTITIES.get(row.family, (None, None))
    if (row.vendor != "Microchip" or not owner or binding != accepted_binding
            or not previous.source_reference or not row.source_reference):
        return False
    prefix = previous.source_reference + "; "
    return (row.source_reference.startswith(prefix)
            and re.fullmatch(r"https://(?:www[.]microchip[.]com|ww1[.]microchip[.]com)/[^;|\s]+",
                             row.source_reference[len(prefix):]) is not None
            and replace(row, source_reference=previous.source_reference,
                        catalog_revision_sha256=previous.catalog_revision_sha256) == previous
            and not changed_sources.intersection({
                owner, "catalog/qualification/microchip_phase1_admission_guard.py",
                "catalog/qualification/route_evidence_admission.py", original,
            })
            and _candidate_binding_has_locked_owner(accepted_binding["binding"], owner, root))


def _original_mcp_identity(root, family, exact, cache):
    """Read independent frozen manufacturer identity; a catalog candidate cannot supply it."""
    from catalog.qualification.data_qualification import locked_csv
    from catalog.qualification.microchip_phase1_admission_guard import PIC32_SOURCE_INDEX_BLOB
    def read(source, digest):
        if source not in cache:
            _, path = _MICROCHIP_ORIGINAL_IDENTITIES[source]
            cache[source] = locked_csv(root, path, digest)
        return cache[source]

    original = read("PIC32MX", PIC32_SOURCE_INDEX_BLOB)
    if family == "SAML1X":
        reviewed = read("SAML1X", _SAML1X_ORIGINAL_BLOB)
        if exact in reviewed:
            if exact in original:
                raise DeviceCatalogIntegrityError("ambiguous original Microchip Exact identity")
            return reviewed[exact]
    return original.get(exact, {})

def _validate_exact_identity_source(row, previous, authority_hosts, known_routes, engine,
                                    *, mcp_identity=None):
    """Reuse reviewed canonical identity provenance; it cannot grant L2."""
    def url(value):
        try:
            item = urlsplit(value)
            if item.scheme == "https" and item.hostname and item.username is None and item.password is None:
                return item
        except ValueError:
            pass
        return None

    authority = url(row.source_authority or "")
    trusted_hosts = authority_hosts or ({authority.hostname} if authority else set())
    links = [item for value in re.findall(r"https://[^;|\s]+", row.source_reference or "")
             if (item := url(value)) is not None]
    if authority:
        links.append(authority)
    exact = re.compile(r"(?<![a-z0-9])" + re.escape(row.identifier.casefold()) + r"(?![a-z0-9])")
    direct = any(any(link.hostname == host or link.hostname.endswith("." + host) for host in trusted_hosts)
                 and exact.search(unquote(link.path + "?" + link.query).casefold()) for link in links)
    if mcp_identity is not None:
        # A valid route binding is not proof of manufacturer identity. The
        # original MCP index, not the candidate CSV, owns the complete tuple.
        reference = row.source_reference or ""
        part, base_part, digest = (
            re.findall(r"(?:^|[;\s])" + field + r"=([^;\s]+)", reference)
            for field in ("partNumber", "basePartNumber", "original_response_sha256"))
        if not (
            row.vendor == mcp_identity.get("manufacturer") == "Microchip"
            and part == [row.identifier] == [mcp_identity.get("icpn")]
            and row.base_device and base_part == [row.base_device] == [mcp_identity.get("base_device")]
            and mcp_identity.get("phase1_identity_status") == "IDENTIFIED"
            and mcp_identity.get("source_scope") == "official_mcp_search_products_exact_partNumber_row"
            and mcp_identity.get("official_material_source_uri") == "https://api.microchip.com/mcp/resources"
            and len(digest) == 1 and digest[0] in mcp_identity["original_mcp_response_sha256_refs"].split("|")
        ):
            raise DeviceCatalogIntegrityError("MCP candidate identity differs from the original locked Exact record")
        # The trusted product URL can identify the base instead of each packing suffix.
        base = re.compile(r"(?<![a-z0-9])" + re.escape(row.base_device.casefold()) + r"(?![a-z0-9])")
        direct = direct or any(link.hostname in {"www.microchip.com", "ww1.microchip.com"}
                               and base.search(unquote(link.path + "?" + link.query).casefold()) for link in links)
    # An existing verified identity can keep its locked origin when correcting
    # URL-independent metadata; a changed identity/route still needs its own source.
    retained = previous is not None and all(
        getattr(previous, k) == getattr(row, k) for k in (
            "vendor", "identifier", "family", "subfamily", "base_device", "package",
            "pin_count", "flash_size", "temperature_grade", "source_reference", "source_authority"))
    if not (direct or retained):
        raise DeviceCatalogIntegrityError("new or corrected Exact lacks independently attributable manufacturer identity")
    if row.mapping_status != "mapped":
        return
    if (not re.fullmatch(r"tcl/target/(?:[a-zA-Z0-9_.+-]+/)*[a-zA-Z0-9_.+-]+[.]cfg", row.target_config)
            or ".." in Path(row.target_config).parts):
        raise DeviceCatalogIntegrityError("Exact lacks a valid source-backed programming route")
    if (row.vendor, row.family, row.subfamily, row.base_device, row.target_config) in known_routes:
        return  # A reviewed base route is applicable; no Exact peer or level requirement.
    source = f"{engine['source_repository'].removesuffix('.git')}/blob/{engine['source_commit']}/{row.target_config}"
    if source not in [link.geturl().split("#", 1)[0] for link in links]:
        raise DeviceCatalogIntegrityError("new or corrected Exact lacks version-pinned route evidence")


def _canonical_display_delta(before_root, after_root, old, current, exact, removed, touched):
    """Use existing Device Basic validation without loading a catalog-wide Provider."""
    from catalog.qualification.data_qualification import _strict_json
    from catalog.research.manufacturer_device_basic import DEVICE_BASIC_GLOB, ManufacturerDeviceBasicResolver

    known, changed = set(), {}
    for path in sorted(touched):
        profile = Path(path)
        if profile.parent != Path("data/ic-support/device-basic") or not profile.match(DEVICE_BASIC_GLOB):
            continue
        old_profile, new_profile = (root / profile for root in (before_root, after_root))
        before, after = (_strict_json(p.read_bytes()) if p.is_file() else None
                         for p in (old_profile, new_profile))
        scope = {(doc["manufacturer"], doc["family"]) for doc in (before, after) if doc is not None}
        if len(scope) != 1:
            raise DeviceCatalogIntegrityError("changed manufacturer display ownership")
        vendor, family = next(iter(scope))
        keys = {k for k in exact if (current[k].vendor, current[k].family) == (vendor, family)}
        keys |= {k for k in removed if (old[k].vendor, old[k].family) == (vendor, family)}
        mutable = {k[1] for k in keys}
        old_bindings = before["bindings"] if before else {}
        new_bindings = after["bindings"] if after else {}
        for document, bindings in ((before, old_bindings), (after, new_bindings)):
            if document is not None and document["binding_count"] != len(bindings):
                raise DeviceCatalogIntegrityError("manufacturer display binding count mismatch")
        retained = {name: group for name, group in old_bindings.items() if name.casefold() not in mutable}
        if (not keys or retained != {name: group for name, group in new_bindings.items()
                                    if name.casefold() not in mutable}
                or any(name.casefold() in {k[1] for k in removed} for name in new_bindings)
                or (before and after and retained and
                    ({k: v for k, v in before.items() if k not in ("bindings", "binding_count", "groups")} !=
                     {k: v for k, v in after.items() if k not in ("bindings", "binding_count", "groups")}
                     or any(before["groups"].get(group) != after["groups"].get(group)
                            for group in retained.values())))):
            raise DeviceCatalogIntegrityError("collateral manufacturer display changes")
        resolver = ManufacturerDeviceBasicResolver.from_file(new_profile) if after else None
        for key in keys:
            if key in changed:
                raise DeviceCatalogIntegrityError("ambiguous changed manufacturer display")
            changed[key] = resolver
        known.add(path)
    return known, changed


def validate_accepted_catalog_delta(base_manifest: Path, manifest: Path, changed_sources: set[str]) -> dict[str, Any]:
    """Verify accepted data against the independently selected Git predecessor.

    The caller determines changed source paths from the actual Git trees, never
    from the candidate's qualification data. Publication remains read-only.
    """
    from plasma_web.catalog_product_projection import project_product_qualification

    base_manifest, manifest = Path(base_manifest), Path(manifest)
    previous = DeviceCatalog.from_manifest(base_manifest)
    catalog = DeviceCatalog.from_manifest(manifest)
    old = {_identity(row): row for row in previous.records}
    current = {_identity(row): row for row in catalog.records}
    before_results = _read_accepted_results(base_manifest, previous)
    if old.keys() != before_results.keys():
        raise DeviceCatalogIntegrityError("accepted base does not cover the canonical exact catalog")
    removed = old.keys() - current.keys()
    if any(before_results[key][4]["catalog_level"] == 3 for key in removed):
        raise DeviceCatalogIntegrityError("L3 revision requires separately authorized revocation")
    results = _read_accepted_results(manifest, catalog)
    if current.keys() != results.keys():
        raise DeviceCatalogIntegrityError("accepted data does not cover the canonical exact catalog")
    for identity, entries in ((old, before_results), (current, results)):
        for key, row in identity.items():
            if entries[key][:3] != (row.identifier, row.family.casefold(), _accepted_identity_digest(row)):
                raise DeviceCatalogIntegrityError(f"accepted exact identity lock drift: {key}")

    added = current.keys() - old.keys()
    changed = {key for key in current.keys() & old.keys() if results[key] != before_results[key]}
    touched = set(changed_sources)
    old_root, new_root = base_manifest.parents[3], manifest.parents[3]
    changed_exact = set()
    display_sources = {}
    canonical = manifest.relative_to(new_root).as_posix()
    if canonical in touched or added or removed:
        owned, changed_exact, withdrawn = _canonical_input_delta(base_manifest, manifest, old, current, touched)
        if withdrawn != removed:
            raise DeviceCatalogIntegrityError("unauthenticated Exact withdrawal")
        touched -= owned
        displays, display_sources = _canonical_display_delta(
            old_root, new_root, old, current, changed_exact, removed, touched)
        touched -= displays
    from catalog.qualification.backend_source_reference import load_pinned_upstream
    engine = load_pinned_upstream(new_root) if changed_exact else None
    if changed_exact:
        from collections import defaultdict
        authority_hosts = defaultdict(set)
        known_routes = set()
        fallback_hosts = defaultdict(set)
        for row in old.values():
            if row.mapping_status == "mapped":
                known_routes.add((row.vendor, row.family, row.subfamily, row.base_device, row.target_config))
            source = urlsplit(row.source_authority or "")
            if source.scheme == "https" and source.hostname and source.username is None and source.password is None:
                authority_hosts[row.vendor].add(source.hostname.removeprefix("www."))
            else:
                link = re.search(r"https://[^;|\s]+", row.source_reference or "")
                if link:
                    parsed = urlsplit(link.group())
                    if parsed.hostname and parsed.username is None and parsed.password is None:
                        fallback_hosts[row.vendor].add(parsed.hostname.removeprefix("www."))
    original_mcp = {}
    # Register the original identity source as evidence, not a new route.
    # The new archive cannot change the predecessor identity or its route owner.
    saml_owner, saml_original = _MICROCHIP_ORIGINAL_IDENTITIES["SAML1X"]
    if saml_original in touched:
        from catalog.qualification.data_qualification import locked_csv
        source = locked_csv(new_root, saml_original, _SAML1X_ORIGINAL_BLOB)
        trusted = {old[k].identifier: (old[k], proof) for k, (_, _, _, proof, q) in before_results.items()
                   if q["catalog_level"] == 1 and old[k].vendor == "Microchip" and old[k].family == "SAML1X"
                   and _candidate_binding_has_locked_owner(proof["binding"], saml_owner, old_root)}
        if not source or source.keys() != trusted.keys() or saml_owner in touched:
            raise DeviceCatalogIntegrityError("original SAML1X identity archive lacks trusted Exact ownership")
        for name, (row, _) in trusted.items():
            _validate_exact_identity_source(row, row, set(), set(), None, mcp_identity=source[name])
        touched.remove(saml_original)
    load_scope, refreshed = (), {}
    if touched or changed_exact:
        from catalog.qualification.data_qualification import affected_source_qualification, qualification_dependency_owners
        from catalog.qualification.programming_qualification import qualification_source_bindings

        standalone = tuple(qualification_source_bindings(catalog, new_root))
        ci_consumers = touched & _CATALOG_CI_CONSUMERS
        if ci_consumers:
            # Test/report status does not override a manifest, receipt or
            # engineering dependency on either side of the Delta.
            for entries in (before_results, results):
                for entry in entries.values():
                    proof = entry[3]
                    ci_consumers.difference_update(proof["data"])
                    ci_consumers.discard(proof["binding"].partition("@")[0])
            for root, manifest_path, identity in ((old_root, base_manifest, previous), (new_root, manifest, catalog)):
                for item in json.loads(manifest_path.read_bytes())["sources"]:
                    source = (manifest_path.parent / item["path"]).resolve()
                    ci_consumers.discard(source.relative_to(root).as_posix())
                owners = {(r.vendor, r.family) for r in identity.records if r.identity_state == "IDENTIFIED"}
                ci_consumers.difference_update(
                    qualification_dependency_owners(lambda path: (root / path).read_bytes(), owners))
            for paths, *_ in (*standalone, *qualification_source_bindings(previous, old_root)):
                ci_consumers.difference_update(paths)
            touched -= ci_consumers
        prior = []
        for paths, _, _, _ in standalone:
            if not touched.intersection(paths):
                continue
            # Use the predecessor's actual accepted binding, not the current
            # registration code run against retired engineering inputs.
            primary = paths[0]
            members = [
                (old[k].vendor, old[k].identifier) for k, (_, _, _, proof, _) in before_results.items()
                if primary in proof["data"] or proof["binding"].partition("@")[0] == primary
            ]
            if members:
                prior.append((tuple(sorted(paths)), sorted(members)))
        load_scope, refreshed = affected_source_qualification(
            old_root, new_root, previous, catalog, touched, prior,
            identity_changes={(current[k].vendor, current[k].identifier) for k in changed_exact},
            identity_sources=changed_sources - touched)

    proven = set().union(*(exact for exact, _, _, _ in load_scope))
    affected = {key for key, row in current.items() if (row.vendor, row.identifier) in proven} | changed_exact
    for key in changed - affected:
        paths = refreshed.get((current[key].vendor, current[key].identifier), set())
        _, _, _, prior_proof, prior_q = before_results[key]
        _, _, _, proof, q = results[key]
        if (q != prior_q or proof["binding"] != prior_proof["binding"]
                or proof["source_revision_sha256"] != prior_proof["source_revision_sha256"]
                or proof["data"].keys() != prior_proof["data"].keys()
                or any(path not in paths and digest != proof["data"][path]
                       for path, digest in prior_proof["data"].items())):
            raise DeviceCatalogIntegrityError("stored result changed without applicable engineering evidence")
    if any(before_results[k][4]["catalog_level"] == 3 for k in affected & old.keys()):
        raise DeviceCatalogIntegrityError("L3 revision requires separately authorized revocation")
    report = {
        "qualified": [],
        "unchanged": len((old.keys() & current.keys()) - affected),
        "software_provider_initializations": sum(
            load is not None and not candidate for _, load, candidate, _ in load_scope),
        "candidate_route_initializations": sum(
            load is not None and candidate for _, load, candidate, _ in load_scope),
    }
    if removed:
        report["withdrawn"] = [[old[k].vendor, old[k].identifier] for k in sorted(removed)]
    if not (added or affected):
        return report

    from catalog.qualification.programming_qualification import ProgrammingQualificationRegistry

    providers, candidates = [], []
    dependency_paths, candidate_owners = {}, {}
    for exact, load, candidate, paths in load_scope:
        for vendor, icpn in exact:
            key = (vendor.casefold(), icpn.casefold())
            if key in dependency_paths:
                raise DeviceCatalogIntegrityError("overlapping qualified Exact source bindings")
            dependency_paths[key] = set(paths)
        if load is None:
            continue
        binding = load()
        if candidate:
            candidates.append(binding)
            for vendor, icpn in exact:
                key = (vendor.casefold(), icpn.casefold())
                if key in current and binding.lookup(current[key]) is not None:
                    candidate_owners[key] = paths[0]  # The first path is the standalone route owner.
        else:
            if not set(binding.reviewed_exact_keys) <= exact:
                raise DeviceCatalogIntegrityError("actual Provider Exact scope differs from locked source")
            providers.append(binding)
    scoped = DeviceCatalog((current[k] for k in sorted(added | affected)), status="production")
    registry = ProgrammingQualificationRegistry(scoped, tuple(providers), candidate_registries=tuple(candidates))
    nxp_display = None
    for key in sorted(added | affected):
        row = current[key]
        q = registry.describe(row.vendor, row.identifier)
        proof = results[key][3]
        old_proof, prior_q = before_results[key][3:] if key in old else ({}, {})
        stamp = row.catalog_revision_sha256 if key in added else old_proof["source_revision_sha256"]
        if proof["source_revision_sha256"] != stamp:
            raise DeviceCatalogIntegrityError("Exact source revision stamp mismatch")
        new_candidate = False
        retained_microchip_mcp = (key in changed_exact and key not in dependency_paths
                              and prior_q.get("catalog_level") == 1 and q["catalog_level"] == 0
                              and _retained_microchip_exact_route(row, old[key], proof, old_proof,
                                                              changed_sources, new_root))
        if retained_microchip_mcp:
            q = {**prior_q, "route_evidence": "backend_candidate_registry"}
        if q["catalog_level"] >= 2:
            permitted = dependency_paths.get(key, set())
            prior_files = set(old_proof.get("data", ()))
            current_files = set(proof["data"])
            matched = (current_files & permitted) - {"release/plasma-openocd-engine.json",
                                                       "release/plasma-openocd-engine-artifacts.json"}
            if (proof["binding"] != q["registry_id"] or not matched
                    or not current_files - prior_files <= permitted
                    or not prior_files <= current_files):
                raise DeviceCatalogIntegrityError("stored source proof differs from qualified Exact binding")
        else:
            if not row.target_config and q.get("route_evidence"):
                # Existing candidate Registry established the route independently.
                CatalogSqliteShadowRepository._validate_publication(
                    row, {**q, "route_evidence": row.source_reference})
            else:
                CatalogSqliteShadowRepository._validate_publication(row, q)
            verified = dependency_paths.get(key, set())
            promoted_route = (prior_q.get("catalog_level") == 0 and q["catalog_level"] == 1
                              and q.get("route_evidence") == "backend_candidate_registry")
            if promoted_route:
                path, sep, digest = proof["binding"].partition("@")
                if not sep or path not in verified or proof["data"].get(path) != digest:
                    raise DeviceCatalogIntegrityError("stored candidate binding differs from verified route evidence")
            if not old_proof and q["catalog_level"] == 1 and q.get("route_evidence") == "backend_candidate_registry":
                new_candidate = (not proof["data"] and _candidate_binding_matches_source(
                    proof["binding"], candidate_owners.get(key), changed_sources, new_root))
                if not new_candidate:
                    raise DeviceCatalogIntegrityError("stored candidate binding differs from verified route evidence")
            if (not old_proof and not new_candidate and (proof["data"] or proof["binding"])
                    or old_proof and (set(proof["data"]) - set(old_proof["data"])) - verified
                    or prior_q.get("catalog_level", 0) >= 2 and (not verified or proof["binding"])
                    or old_proof and prior_q["catalog_level"] < 2 and not promoted_route
                    and proof["binding"] != old_proof["binding"]):
                raise DeviceCatalogIntegrityError("unproved lower-level source evidence change")
        expected_display = prior_q.get("product_display")
        if (prior_q.get("catalog_level") == 0 and q["catalog_level"] == 1
                and q.get("route_evidence") == "backend_candidate_registry" and row.vendor == "NXP"):
            # A newly visible Exact also exposes its independent manufacturer evidence.
            from catalog.qualification.nxp_manufacturer_device_evidence import (
                EVIDENCE_RELATIVE_PATH, EXPECTED_FAMILIES, NXPManufacturerDeviceEvidence,
            )
            if row.family in EXPECTED_FAMILIES:
                if nxp_display is None:
                    nxp_display = NXPManufacturerDeviceEvidence.from_file(new_root / EVIDENCE_RELATIVE_PATH)
                from plasma_web.catalog_product_projection import project_product_display
                expected_display = project_product_display(row, {
                    **(expected_display or {}), "nxp_manufacturer_device_profile": nxp_display.resolve_exact(row),
                })
        if key in changed_exact:
            # A validated exact Provider result already proves its locked
            # Manufacturer/route applicability. Simpler L0/L1 inputs must
            # independently prove their own official identity and route.
            if q["catalog_level"] < 2:
                mcp_identity = None
                # MCP Exact identity is also valid at L0. It must match the
                # predecessor's independent original index, not a route or URL
                # inferred from the candidate order code.
                new_mcp_identity = (key in added and q["catalog_level"] == 0
                                    and "original_response_sha256=" in (row.source_reference or ""))
                if row.vendor == "Microchip" and (new_candidate or retained_microchip_mcp or new_mcp_identity):
                    mcp_identity = _original_mcp_identity(old_root, row.family, row.identifier, original_mcp)
                _validate_exact_identity_source(
                    row, old.get(key), authority_hosts[row.vendor] or fallback_hosts[row.vendor],
                    known_routes, engine, mcp_identity=mcp_identity)
            from catalog.qualification.backend_source_reference import backend_source_reference
            from catalog.qualification.openocd_provider_registry import mapped_source_description
            from catalog.research.manufacturer_device_basic import _registry_for_root
            from plasma_web.catalog_product_projection import project_product_display

            # Keep exact-specific display proof only while the underlying
            # route/identity remains applicable; recompute mapped metadata
            # and manufacturer bounds from their own existing inputs.
            prior_row = old.get(key)
            same_display_identity = prior_row is not None and all(
                getattr(row, field) == getattr(prior_row, field) for field in
                ("vendor", "family", "subfamily", "base_device", "package", "pin_count",
                 "flash_size", "target_config", "mapping_status", "temperature_grade"))
            display = dict(expected_display or {}) if same_display_identity else {}
            resolver = (display_sources[key] if key in display_sources
                        else _registry_for_root(str(new_root / "data/ic-support")))
            basic = resolver.resolve_exact(
                row.identifier, manufacturer=row.vendor, family=row.family, series=row.subfamily,
                base_device=row.base_device, package=row.package, pin_count=row.pin_count,
                flash_size=row.flash_size, temperature_grade=row.temperature_grade) if resolver else None
            display["manufacturer_device_basic_profile"] = (
                basic.to_payload() if basic is not None and q["catalog_level"] >= 1 else None)
            if row.mapping_status == "mapped":
                display["backend_source_reference"] = backend_source_reference(row, None, engine)
                display["backend_providers"] = [mapped_source_description(row, engine)]
            display.setdefault("backend_providers", [])
            expected_display = project_product_display(row, display)
            if new_candidate:
                from catalog.catalog_engineering_display import prepare_product_display
                expected_display = project_product_display(row, prepare_product_display(row, q))
        projected = project_product_qualification(row, q)
        projected["product_display"] = expected_display
        if projected != results[key][4]:
            raise DeviceCatalogIntegrityError(f"stored qualification differs from exact source verification: {key}")
        report["qualified"].append([row.vendor, row.identifier])
    return report


def publish_product_catalog(manifest_path: Path, target: Path, *, actor: str) -> str:
    """Project reviewed, committed catalog results into a fresh Product v5 database."""
    from plasma_web.catalog_product_projection import project_product_record, project_product_qualification
    from catalog.qualification.physical_compatibility import get_default_physical_compatibility_registry
    from catalog.qualification.family_ready import get_default_family_ready_registry

    if not isinstance(actor, str) or not actor.strip():
        raise DeviceCatalogIntegrityError("publisher actor required")
    target = Path(target)
    if target.exists():
        raise DeviceCatalogIntegrityError("product artifact target already exists")
    path = Path(manifest_path)
    catalog = DeviceCatalog.from_manifest(path)
    accepted = _read_accepted_results(path, catalog)
    physical = get_default_physical_compatibility_registry()
    family_ready = get_default_family_ready_registry()
    raw_physical = physical.exact_keys | family_ready.exact_keys
    seen_physical = set()
    rows = []
    for record in catalog.records:
        key = _identity(record)
        entry = accepted.pop(key, None)
        if entry is None or entry[:3] != (record.identifier, record.family.casefold(), _accepted_identity_digest(record)):
            raise DeviceCatalogIntegrityError(f"missing or stale accepted qualification: {key}")
        _, _, _, proof, q = entry
        if q["catalog_level"] >= 2 and not proof["data"]:
            raise DeviceCatalogIntegrityError(f"qualified result missing source evidence: {key}")
        if q["catalog_level"] == 3 or key in raw_physical:
            raw = {**q, "verified_configurations": physical.verified_for(*key),
                   "family_ready": family_ready.for_exact(*key)}
            if project_product_qualification(record, raw) != q:
                raise DeviceCatalogIntegrityError(f"accepted L3 differs from locked source evidence: {key}")
            seen_physical.add(key)
        published_record = replace(record, catalog_revision_sha256=proof["source_revision_sha256"])
        rows.append((*key, _encoded(asdict(project_product_record(published_record))), _encoded(q)))
    if accepted or seen_physical != raw_physical:
        raise DeviceCatalogIntegrityError("accepted result or L3 evidence without matching Exact identity")
    return CatalogSqliteShadowRepository._write_product_artifact(
        target, CatalogSqliteShadowRepository._metadata(catalog), rows,
        actor=actor, action="PRODUCT_EXPORT",
    )


def main() -> int:
    """Research Catalog CLI: source import/parity, Evidence, official staging and Product export."""
    from plasma_web.catalog_sqlite_repository import run_storage_command
    parser = argparse.ArgumentParser(description="Research engineering Catalog import, Evidence and official publication")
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
    action.add_argument("--backup", type=Path, help="consistent snapshot of the whole database")
    action.add_argument("--restore", type=Path, help="verified backup to restore over --db")
    parser.add_argument("--expected-source-revision", help="trusted engineering revision required for product export")
    parser.add_argument("--expected-backup-sha256", help="trusted complete backup digest required for restore")
    parser.add_argument("--actor", help="authorized publisher identity (required for writes)")
    args = parser.parse_args()
    args.seed_product = args.install_product = None
    repository = CatalogEngineeringRepository(args.db)
    if args.export_product:
        if not args.actor or not args.expected_source_revision:
            parser.error("--actor and --expected-source-revision are required for product export")
        revision = repository.export_product_snapshot(args.export_product, expected_source_revision=args.expected_source_revision, actor=args.actor)
        print(_encoded({"result": "PRODUCT_EXPORTED", "revision_sha256": revision, "runtime_cutover": False}))
        return 0
    if args.stage_file or args.publish_stage or args.acquire_evidence:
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
        else:
            revision = repository.publish_staged(args.publish_stage, actor=args.actor)
            result = {"result": "PUBLISHED", "revision_sha256": revision}
        print(_encoded(result))
        return 0
    if args.rollback or args.local_file or args.backup or args.restore:
        return run_storage_command(parser, args, repository)
    qualifications = None
    if args.with_qualification:
        from catalog.qualification.programming_qualification import get_default_programming_qualification_registry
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
