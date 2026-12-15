"""Engineering Catalog database: Profile rows survive engineering schema
migration and Official publish/rollback (research-side storage only; the
Product Controller receives Official changes as installed v5 artifacts)."""
from __future__ import annotations

import copy
import json
import sqlite3
from dataclasses import asdict
from pathlib import Path

from catalog.catalog_engineering_repository import CatalogEngineeringRepository
from conftest import _accepted_describe
from plasma_opf import bundle_v3, profile_v2
from plasma_web.device_catalog import default_catalog_manifest_path

ROOT = Path(__file__).resolve().parents[2]
ROUTES = ROOT / "data/opf/programming-routes"
PHYSICAL = "z2-site2-stm32f103c8t6-operations"
ICPN = "STM32F103C8T6"


def route(name: str = PHYSICAL) -> bundle_v3.ProgrammingRoute:
    return bundle_v3.parse_route(json.loads((ROUTES / f"{name}.json").read_text()))


def edited(base: bundle_v3.ProgrammingRoute, *, clock=None) -> dict:
    document = copy.deepcopy(profile_v2.builtin_profile(base).data)
    if clock is not None:
        document["provider"]["settings"] = {"swd_clock_hz": clock}
    return document


def _save(repo, document, name="Fast SWD", route_id=PHYSICAL):
    snap = profile_v2.parse_profile_v2(document)
    return repo.create_programming_profile(
        exact_icpn=ICPN, display_name=name, base_route_id=route_id,
        snapshot_json=snap.canonical_json.decode(), snapshot_sha256=snap.sha256, actor="test")


def _catalog_rows(path: Path) -> dict:
    with sqlite3.connect(path) as conn:
        return {table: conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
                for table in ("catalog_revisions", "catalog_records", "active_catalog_revision",
                              "controller_overlays", "catalog_evidence")}


def _engineering_db(tmp_path: Path) -> Path:
    path = tmp_path / "catalog.sqlite3"
    CatalogEngineeringRepository(path).import_verified_manifest(default_catalog_manifest_path())
    return path


def test_v3_database_migrates_additively_on_the_first_profile_write(tmp_path):
    catalog_db = _engineering_db(tmp_path)
    repo = CatalogEngineeringRepository(catalog_db)
    repo.put_local_profile("user_catalog", "ST", "LOCAL-ONLY-1", {
        "profile_id": "local", "official": False, "execution_authorized": False}, actor="test")
    before = _catalog_rows(catalog_db)
    active = repo.read_active()
    with sqlite3.connect(catalog_db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    assert repo.programming_profiles() == []          # a read never migrates
    with sqlite3.connect(catalog_db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    _save(repo, edited(route()))
    with sqlite3.connect(catalog_db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    # Official Catalog, Qualification, Evidence and Local overlays unchanged.
    assert _catalog_rows(catalog_db) == before
    after = repo.read_active()
    assert after.revision_sha256 == active.revision_sha256
    assert after.qualifications == active.qualifications


def test_official_publish_and_rollback_never_touch_profiles(publisher_fixture):
    repo, initial, record, l1, _ = publisher_fixture
    levels = {k: q.get("catalog_level") for k, q in repo.read_active().qualifications.items()}
    created = _save(repo, edited(route(), clock=4_000_000))

    def profiles():
        with sqlite3.connect(repo.path) as conn:
            return (conn.execute("SELECT * FROM programming_profiles").fetchall(),
                    conn.execute("SELECT * FROM programming_profile_revisions").fetchall())

    stored = profiles()
    published = repo.publish_staged(
        repo.stage_revision([{"record": asdict(record), "qualification": l1}], actor="owner"),
        actor="owner")
    assert published != initial and profiles() == stored
    repo.rollback(initial, actor="owner")
    assert repo.read_active().revision_sha256 == initial and profiles() == stored
    # L0-L3 of the Official Catalog are exactly what they were.
    assert {k: q.get("catalog_level")
            for k, q in repo.read_active().qualifications.items()} == levels
    assert repo.programming_profile(created["profile_id"])["revision"] == 1


def test_qualification_publish_and_rollback_keep_v4_profiles(tmp_path, monkeypatch):
    """A scoped L2 publish and rollback leave every v4 Profile revision intact."""
    from collections import Counter

    from plasma_web.device_catalog import get_default_device_catalog
    from catalog.catalog_engineering_repository import _read_accepted_results
    from catalog.qualification.openocd_software_qualification import OpenOCDSoftwareQualificationRegistry
    from catalog.qualification.programming_qualification import ProgrammingQualificationRegistry

    from test_catalog_sqlite_repository import _reviewed_l2_packet

    def unscoped(*args, **kwargs):
        raise AssertionError("whole Registry initialized for a Profile transaction")
    monkeypatch.setattr(OpenOCDSoftwareQualificationRegistry, "__init__", unscoped)
    monkeypatch.setattr(ProgrammingQualificationRegistry, "__init__", unscoped)
    catalog = get_default_device_catalog()
    accepted = _read_accepted_results(default_catalog_manifest_path(), catalog)
    row = catalog.resolve("STMicroelectronics", "STM32F205RBT6")
    assert row is not None
    key = (row.vendor.casefold(), row.identifier.casefold())

    class BeforeL2:
        _catalog = catalog

        def describe(self, manufacturer, exact_icpn):
            q = _accepted_describe(manufacturer, exact_icpn)
            if (manufacturer.casefold(), exact_icpn.casefold()) != key:
                return q
            q.update(state="CANDIDATE", reviewed=False, catalog_level=1,
                     catalog_level_state="PROGRAMMING_CANDIDATE", job_selectable=False,
                     provider=None, programming=None, operations={})
            q.pop("qualification_gaps", None)
            return q

    database = tmp_path / "scoped-l2.sqlite3"
    repo = CatalogEngineeringRepository(database)
    initial = repo.import_verified_manifest(default_catalog_manifest_path(),
                                            qualification_registry=BeforeL2())
    l2_before = Counter(q["catalog_level"] for q in repo.read_active().qualifications.values())[2]
    created = _save(repo, edited(route(), clock=2_000_000))   # v3 -> v4

    def profile_rows():
        with sqlite3.connect(database) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
            return (conn.execute("SELECT * FROM programming_profiles").fetchall(),
                    conn.execute("SELECT * FROM programming_profile_revisions").fetchall())

    stored = profile_rows()
    q = dict(accepted[key][4])
    q.pop("product_display")
    q["qualification_gaps"] = []
    _reviewed_l2_packet(row, q, tmp_path / f"{row.identifier}-reviewed.json")
    stage = repo.stage_revision([{"record": asdict(row), "qualification": q}], actor="owner")
    published = repo.publish_staged(stage, actor="owner")
    after = CatalogEngineeringRepository(database).read_active()      # Manager restart
    assert published != initial and profile_rows() == stored
    # Relative to the imported Catalog: later qualifications on main move the total.
    assert Counter(q["catalog_level"] for q in after.qualifications.values())[2] == l2_before + 1
    assert after.qualifications[key]["job_selectable"]
    # A Profile belongs to its exact ICPN: the staged record has none.
    assert repo.programming_profiles(row.identifier) == []
    repo.rollback(initial, actor="owner")
    assert repo.read_active().revision_sha256 == initial and profile_rows() == stored
    assert repo.programming_profile(created["profile_id"])["snapshot_sha256"] == \
        created["snapshot_sha256"]
