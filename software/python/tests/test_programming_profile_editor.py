"""Programming Profile v2 Phase 3: Profile Editor, SQLite Profile Store and
managed Profile selection. Host-only / Mock / fake OpenOCD recorder.

Covered end to end without hardware:
* Profile -> effective Route -> Bundle v3 bytes -> PPU Resource re-derivation;
* the SQLite Catalog database v4 Profile tables (CRUD, revisions, restart,
  conflict, migration, Official Publish / Rollback, backup / restore);
* Manager REST CRUD and validation;
* Batch: one frozen revision for every Site / Cycle, Receipt traceability;
* a changed SWD clock reaching the ABI-v5 ``adapter speed`` argv.
Nothing here is physical HIL or proves a real SWD speed.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import shutil
import sqlite3
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from plasma_manager.programming import BundleProgrammingWorkflow, ProgrammingError
from plasma_manager.programming_batch import ProgrammingBatchCoordinator
from plasma_manager.programming_profiles import ProgrammingProfileService
from plasma_manager.programming_projects import ProjectService
from plasma_manager.server import PPUOperationGate
from plasma_opf import bundle_v3, profile_v2
from plasma_web.catalog_sqlite_repository import (
    CatalogSqliteShadowRepository, ProgrammingProfileConflict, ProgrammingProfileNotFound,
)
from product_catalog_fixture import seed_product_catalog

from .test_manager_bundle_programming_rest import manager  # noqa: F401,E402 - HTTP fixture

ROOT = Path(__file__).resolve().parents[3]
ROUTES = ROOT / "data/opf/programming-routes"
PHYSICAL = "z2-site2-stm32f103c8t6-operations"
ICPN = "STM32F103C8T6"
BASE = 0x08000000
BASELINE = {"manufacturer_baseline_id": "stm32f103c8t6-manufacturer-only-v1",
            "sha256": "3fd230e73e9f72db62199ed73a56311d25fb0d3c5623cba22d0ba5301794b6c7",
            "icpn": ICPN}


def route(name: str = PHYSICAL, **profile_change) -> bundle_v3.ProgrammingRoute:
    data = json.loads((ROUTES / f"{name}.json").read_text())
    data["profile"].update(profile_change)
    return bundle_v3.parse_route(data)


def edited(base: bundle_v3.ProgrammingRoute, *, clock=None, region=None, operations=None,
           permitted=None, electrical=False, **changes) -> dict:
    document = copy.deepcopy(profile_v2.builtin_profile(base).data)
    flash = document["memory"]["regions"][0]
    if clock is not None:
        document["provider"]["settings"] = {"swd_clock_hz": clock}
    if region is not None:
        flash["address"], flash["size"] = region
    if operations is not None:
        flash["operations"] = operations
        if "read" not in operations:
            document["workflows"].pop("read", None)
    if permitted is not None:
        document["completion"]["permitted"] = permitted
    if electrical:
        document["electrical_evidence"] = {k: BASELINE[k] for k in ("manufacturer_baseline_id",
                                                                       "sha256")}
    document.update(changes)
    return document


def snapshot(document) -> profile_v2.Snapshot:
    return profile_v2.parse_profile_v2(document)


# ------------------------------------------------------- Profile -> Route

def test_builtin_profile_is_the_route_itself_and_keeps_its_resource_identity():
    for path in sorted(ROUTES.glob("*.json")):
        base = bundle_v3.load_route(path)
        builtin = profile_v2.builtin_profile(base)
        effective = profile_v2.apply_profile(base, builtin)
        assert effective == base
        assert bundle_v3.resource_set_sha256(bundle_v3.resource_set_descriptor(effective)) == \
            bundle_v3.resource_set_sha256(bundle_v3.resource_set_descriptor(base))
        assert "programming_profile" not in bundle_v3.resource_set_descriptor(effective)


def test_user_profile_narrows_the_route_into_its_effective_resource():
    base = route(completion={"permitted": ["NO_RESET", "RESET_HALT", "RESET_RUN"]})
    document = edited(base, clock=2_000_000, region=(BASE + 0x1000, 0x4000),
                      operations=["erase", "program", "verify"], permitted=["NO_RESET", "RESET_HALT"])
    user = snapshot(document)
    effective = profile_v2.apply_profile(base, user)
    assert effective.flash_profile["transport_settings"] == {"protocol": "swd", "clock_hz": 2_000_000}
    assert (effective.flash_profile["flash_base"], effective.flash_profile["flash_size"]) == \
        (BASE + 0x1000, 0x4000)
    assert effective.capabilities["operations"] == ["erase", "program", "verify"]
    assert effective.capabilities["max_image_bytes"] == 0x4000
    assert effective.completion_permitted == ("NO_RESET", "RESET_HALT")
    resource = bundle_v3.resource_set_descriptor(effective)
    assert resource["constraints"]["transport_clock_hz"] == 2_000_000
    assert bundle_v3.resource_set_sha256(resource) != bundle_v3.resource_set_sha256(
        bundle_v3.resource_set_descriptor(base))
    # The PPU re-derives exactly this Profile from the Bundle bytes.
    built = bundle_v3.build_user_image_bundle(effective, b"\x5a" * 512)
    stored, _image = bundle_v3.identity_from_archive(built.archive)
    assert stored == resource
    assert profile_v2.profile_from_resource_set(stored).sha256 == user.sha256


def test_electrical_reference_travels_in_the_profile_package_and_round_trips():
    base = route()
    user = snapshot(edited(base, clock=1_000_000, electrical=True))
    effective = profile_v2.apply_profile(base, user)
    built = bundle_v3.build_user_image_bundle(effective, b"\x11" * 256)
    with zipfile.ZipFile(io.BytesIO(built.archive)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        member = f"payload/packages/{base.profile_id}/data/{bundle_v3.PROGRAMMING_PROFILE_FILE}"
        raw = archive.read(member)
    entry = next(f for p in manifest["packages"] for f in p["files"] if f["path"] == member)
    assert entry["sha256"] == hashlib.sha256(raw).hexdigest()
    assert json.loads(raw) == user.data
    resource, _ = bundle_v3.identity_from_archive(built.archive)
    assert resource["programming_profile"] == user.data
    assert profile_v2.profile_from_resource_set(resource).sha256 == user.sha256


def _tamper_member(archive: bytes, path: str, change) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(archive)) as source, zipfile.ZipFile(out, "w") as target:
        for info in source.infolist():
            data = source.read(info.filename)
            target.writestr(info, change(data) if info.filename == path else data)
    return out.getvalue()


def test_tampered_profile_resource_or_bundle_member_is_refused():
    base = route()
    user = snapshot(edited(base, electrical=True))
    effective = profile_v2.apply_profile(base, user)
    resource = bundle_v3.resource_set_descriptor(effective)
    # The embedded document must agree with every Route field.
    forged = copy.deepcopy(resource)
    forged["programming_profile"]["memory"]["regions"][0]["size"] = 1024
    with pytest.raises(profile_v2.ProfileV2Error, match="PROFILE_RESOURCE_MISMATCH"):
        profile_v2.profile_from_resource_set(forged)
    forged = copy.deepcopy(resource)
    forged["programming_profile"].pop("completion")
    with pytest.raises(profile_v2.ProfileV2Error, match="PROFILE_NOT_CANONICAL"):
        profile_v2.profile_from_resource_set(forged)
    forged = copy.deepcopy(resource)
    forged["constraints"]["transport_clock_hz"] = 4_000_000
    with pytest.raises(profile_v2.ProfileV2Error, match="PROFILE_RESOURCE_MISMATCH"):
        profile_v2.profile_from_resource_set(forged)
    # Member bytes that do not match the manifest SHA256 never load.
    built = bundle_v3.build_user_image_bundle(effective, b"\x22" * 256)
    member = f"payload/packages/{base.profile_id}/data/{bundle_v3.PROGRAMMING_PROFILE_FILE}"
    archive = _tamper_member(built.archive, member, lambda raw: raw.replace(b"external", b"fixture"))
    with pytest.raises(bundle_v3.BundleBuildError, match="BUNDLE_FILE_MISMATCH"):
        bundle_v3.identity_from_archive(archive)


@pytest.mark.parametrize("change, code", [
    (dict(region=(BASE - 0x400, 0x800)), "MEMORY_REGION_OUTSIDE_FLASH_WINDOW"),
    (dict(region=(BASE, 0x20000)), "MEMORY_REGION_OUTSIDE_FLASH_WINDOW"),
    (dict(region=(BASE + 0x200, 0x400)), "MEMORY_REGION_GEOMETRY_INVALID"),
    (dict(operations=["read"]), "REGION_OPERATION_NOT_IN_ROUTE"),
    (dict(permitted=["NO_RESET", "RESET_RUN"]), "COMPLETION_NOT_PERMITTED_BY_ROUTE"),
    (dict(clock=999), "PROVIDER_SETTING_INVALID"),
    (dict(clock=13_000_000), "PROVIDER_SETTING_INVALID"),
    (dict(clock=2_000_500), "PROVIDER_SETTING_INVALID"),
    (dict(hardware={"power_source": "ppu"}), "POWER_SOURCE_UNSUPPORTED"),
])
def test_a_profile_may_narrow_but_never_widen_its_route(change, code):
    base = route(completion={"permitted": ["NO_RESET"]})      # a NO_RESET-only Route
    with pytest.raises(profile_v2.ProfileV2Error, match=code):
        profile_v2.apply_profile(base, snapshot(edited(base, **change)))


def test_geometry_settings_regions_and_identity_are_bounded():
    base = route()
    document = edited(base)
    document["memory"]["regions"][0]["program_unit"] = 4
    with pytest.raises(profile_v2.ProfileV2Error, match="MEMORY_GEOMETRY_READ_ONLY"):
        profile_v2.apply_profile(base, snapshot(document))
    document = edited(base)
    document["provider"]["settings"] = {"tcl": "reset run"}
    with pytest.raises(profile_v2.ProfileV2Error, match="PROVIDER_SETTING_UNSUPPORTED"):
        profile_v2.apply_profile(base, snapshot(document))
    document = edited(base, region=(BASE, 0x4000))
    document["memory"]["regions"].append(dict(document["memory"]["regions"][0],
                                              id="second", address=BASE + 0x4000))
    with pytest.raises(profile_v2.ProfileV2Error, match="PROVIDER_SINGLE_REGION_ONLY"):
        profile_v2.apply_profile(base, snapshot(document))
    document["memory"]["regions"][1]["address"] = BASE + 0x2000
    with pytest.raises(profile_v2.ProfileV2Error, match="MEMORY_REGION_OVERLAP"):
        snapshot(document)
    document = edited(base)
    document["identity"]["manufacturer_icpn"] = "STM32F103CBT6"
    with pytest.raises(profile_v2.ProfileV2Error, match="ICPN_MISMATCH"):
        profile_v2.apply_profile(base, snapshot(document))


def test_xl_dual_bank_region_may_cross_the_bank_boundary():
    """Banks are not Regions: one legal window across both XL Banks stays one Region."""
    payload = json.loads((ROUTES / f"{PHYSICAL}.json").read_text())
    flash = payload["profile"]["flash_profile"]
    flash.update(icpn="STM32F103ZGT6", target_config="target/plasma_stm32f103xl.cfg", flash_size=1024 * 1024, erase_granularity=2048)
    payload["profile"]["capabilities"].update(target="STM32F103ZGT6", max_image_bytes=1024 * 1024)
    base = bundle_v3.parse_route(payload)
    region = (BASE + 0x7F000, 0x2000)        # 512 KiB Bank 1 / Bank 2 boundary inside
    effective = profile_v2.apply_profile(base, snapshot(edited(base, region=region)))
    resource = bundle_v3.resource_set_descriptor(effective)
    image = bytes(range(256)) * 24            # not a multiple of the 2 KiB page
    asset = bundle_v3.image_asset_descriptor(resource, image, load_address=region[0])
    binding = bundle_v3.job_image_binding(resource, asset, ppu_id="p", site_id=1,
                                          operation="programming",
                                          operations=["erase", "program", "verify"])
    assert binding["range"] == {"address": region[0], "length": len(image)}


def test_plan_carries_profile_settings_region_and_completion():
    base = route(completion={"permitted": ["NO_RESET", "RESET_HALT", "RESET_RUN"]})
    user = snapshot(edited(base, clock=2_000_000, region=(BASE, 0x4000),
                           permitted=["NO_RESET", "RESET_RUN"]))
    resource = bundle_v3.resource_set_descriptor(profile_v2.apply_profile(base, user))
    caps = profile_v2.installed_capabilities(base.provider_id, profile_v2.SINGLE_SESSION_PROCEDURES)
    asset = bundle_v3.image_asset_descriptor(resource, b"\x01" * 1024)

    def identity(operation="programming", finalization="RESET_RUN", **kw):
        binding = bundle_v3.job_image_binding(
            resource, None if operation == "read" else asset, ppu_id="p", site_id=1,
            operation=operation, **({"operations": ["erase", "program", "verify"]}
                                    if operation == "programming" else kw))
        return profile_v2.managed_execution_identity(
            resource, caps, job_id="job-1", job_binding=binding,
            asset_set_sha256="a" * 64, target_finalization=finalization)

    planned = identity()
    assert planned["profile_snapshot_sha256"] == user.sha256
    assert planned["provider_settings"] == {"swd_clock_hz": 2_000_000}
    assert planned["target_finalization"] == "RESET_RUN"
    with pytest.raises(profile_v2.ProfileV2Error, match="FINALIZATION_NOT_AUTHORIZED"):
        identity(finalization="RESET_HALT")
    with pytest.raises(profile_v2.ProfileV2Error, match="READ_FINALIZATION_DENIED"):
        identity("read", "RESET_RUN", address=BASE, length=1024)
    # A Job range outside the Profile Region is refused by the Binding itself.
    with pytest.raises(bundle_v3.BundleBuildError):
        bundle_v3.job_image_binding(resource, None, ppu_id="p", site_id=1, operation="read",
                                    address=BASE + 0x4000, length=1024)


# ------------------------------------------------------ SQLite Profile Store

@pytest.fixture(scope="module")
def catalog_template(tmp_path_factory):
    path = tmp_path_factory.mktemp("catalog") / "catalog.sqlite3"
    seed_product_catalog(path)
    return path


@pytest.fixture
def catalog_db(tmp_path, catalog_template):
    path = tmp_path / "catalog.sqlite3"
    shutil.copyfile(catalog_template, path)
    return path


def _save(repo, document, name="Fast SWD", route_id=PHYSICAL):
    snap = snapshot(document)
    return repo.create_programming_profile(
        exact_icpn=ICPN, display_name=name, base_route_id=route_id,
        snapshot_json=snap.canonical_json.decode(), snapshot_sha256=snap.sha256, actor="test")


def _catalog_rows(path: Path) -> dict:
    with sqlite3.connect(path) as conn:
        return {table: conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
                for table in ("catalog_revisions", "catalog_records", "active_catalog_revision",
                              "controller_overlays", "catalog_evidence")}


def test_profile_store_crud_revisions_restart_and_conflict(catalog_db):
    base = route()
    repo = CatalogSqliteShadowRepository(catalog_db)
    created = _save(repo, edited(base, clock=2_000_000))
    pid = created["profile_id"]
    assert created["revision"] == 1 and created["deleted_at"] is None
    # A Manager restart is a new repository instance over the same file.
    again = CatalogSqliteShadowRepository(catalog_db)
    assert again.programming_profile(pid)["snapshot_sha256"] == created["snapshot_sha256"]
    assert [p["profile_id"] for p in again.programming_profiles("stm32f103c8t6")] == [pid]
    assert again.programming_profiles("STM32F103CBT6") == []
    renamed = again.update_programming_profile(
        pid, expected_revision=1, display_name="Renamed", base_route_id=PHYSICAL,
        snapshot_json=created["snapshot_json"], snapshot_sha256=created["snapshot_sha256"],
        actor="test")
    # Display metadata never changes the execution digest.
    assert renamed["revision"] == 2 and renamed["snapshot_sha256"] == created["snapshot_sha256"]
    with pytest.raises(ProgrammingProfileConflict):
        repo.update_programming_profile(
            pid, expected_revision=1, display_name="Stale", base_route_id=PHYSICAL,
            snapshot_json=created["snapshot_json"], snapshot_sha256=created["snapshot_sha256"],
            actor="test")
    with pytest.raises(ProgrammingProfileConflict):
        repo.delete_programming_profile(pid, expected_revision=1, actor="test")
    repo.delete_programming_profile(pid, expected_revision=2, actor="test")
    assert repo.programming_profiles() == []
    with pytest.raises(ProgrammingProfileNotFound):
        repo.programming_profile(pid)
    # History stays readable for Receipts and Recovery.
    assert repo.programming_profile(pid, 1)["display_name"] == "Fast SWD"
    assert repo.programming_profile(pid, 2)["deleted_at"] is not None
    with pytest.raises(DeviceCatalogIntegrityErrorLike):
        repo.create_programming_profile(exact_icpn=ICPN, display_name="Bad", base_route_id=PHYSICAL,
                                        snapshot_json="{}", snapshot_sha256="0" * 64, actor="test")
    with sqlite3.connect(catalog_db) as conn:
        actions = [r[0] for r in conn.execute(
            "SELECT action FROM catalog_audit_events WHERE action LIKE 'PROFILE_%' ORDER BY event_id")]
        assert actions == ["PROFILE_CREATE", "PROFILE_UPDATE", "PROFILE_DELETE"]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


from plasma_web.device_catalog import DeviceCatalogIntegrityError as DeviceCatalogIntegrityErrorLike  # noqa: E402


def test_backup_and_restore_carry_every_profile_revision(catalog_db, tmp_path):
    repo = CatalogSqliteShadowRepository(catalog_db)
    created = _save(repo, edited(route(), clock=2_000_000))
    repo.update_programming_profile(
        created["profile_id"], expected_revision=1, display_name="v2", base_route_id=PHYSICAL,
        snapshot_json=created["snapshot_json"], snapshot_sha256=created["snapshot_sha256"],
        actor="test")
    backup = tmp_path / "backup.sqlite3"
    backup_sha256 = repo.backup_to(backup)
    with pytest.raises(DeviceCatalogIntegrityErrorLike):
        repo.backup_to(backup)                        # never overwrites
    repo.delete_programming_profile(created["profile_id"], expected_revision=2, actor="test")
    assert repo.programming_profiles() == []
    repo.restore_from(backup, actor="test", expected_backup_sha256=backup_sha256)
    restored = repo.programming_profile(created["profile_id"])
    assert restored["revision"] == 2 and restored["display_name"] == "v2"
    assert repo.programming_profile(created["profile_id"], 1)["display_name"] == "Fast SWD"
    assert repo.read_active().size > 0
    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"not a database" * 100)
    with pytest.raises(Exception):
        repo.restore_from(corrupt, actor="test", expected_backup_sha256=backup_sha256)
    assert repo.programming_profile(created["profile_id"])["revision"] == 2


# ----------------------------------------------------------- Manager service

def stand_in(*routes):
    """What the Profile service asks of the workflow, with the released Official Configs."""
    workflow = SimpleNamespace(routes=lambda: tuple(routes),
                               customer_routes=SimpleNamespace(valid=lambda: []),
                               _routes_dir=lambda: ROUTES)
    workflow.projects = ProjectService(workflow, None)
    return workflow


def service(catalog_db, routes=None, *, electrical=BASELINE):
    routes = routes or (route(),)
    workflow = stand_in(*routes)
    return ProgrammingProfileService(
        workflow, repository_path=lambda: catalog_db,
        electrical=lambda icpn: dict(electrical, operating_vdd_v={"min": 2.0, "max": 3.6})
        if electrical and icpn == electrical["icpn"] else None)


def test_manager_rest_profile_crud_validation_and_restart(manager, catalog_db):
    from plasma_manager.bootstrap_server import BootstrapPlasmaManagerHandler

    call, workflow, _poller, _batches = manager
    base = route()
    BootstrapPlasmaManagerHandler.programming_workflow.profiles = service(catalog_db)
    status, listed = call("GET", f"/api/programming/profiles?icpn={ICPN}")
    assert status == 200 and listed["profiles"] == []
    [builtin] = listed["builtin"]
    assert builtin["base_route_id"] == PHYSICAL and builtin["kind"] == "builtin"
    assert builtin["constraints"]["provider_settings"]["swd_clock_hz"]["manufacturer_limit"] is None
    assert builtin["constraints"]["completion"]["route_permitted"] == [
        "NO_RESET", "RESET_HALT", "RESET_RUN"]
    assert builtin["electrical"]["site_hardware"]["programmable_vdd"]["state"] == "UNSUPPORTED"
    document = edited(base, clock=2_000_000, electrical=True)
    status, created = call("POST", "/api/programming/profiles", {
        "display_name": "Fast SWD", "base_route_id": PHYSICAL, "profile": document})
    assert status == 201, created
    profile = created["profile"]
    assert profile["status"] == "VALID" and profile["catalog"] == "PRESENT"
    pid = profile["profile_id"]
    # Restart: a new Manager service over the same SQLite file.
    BootstrapPlasmaManagerHandler.programming_workflow.profiles = service(catalog_db)
    status, got = call("GET", f"/api/programming/profiles/{pid}")
    assert status == 200 and got["profile"]["snapshot_sha256"] == profile["snapshot_sha256"]
    assert got["profile"]["revisions"][0]["revision"] == 1
    status, updated = call("PUT", f"/api/programming/profiles/{pid}", {
        "revision": 1, "display_name": "Fast SWD", "base_route_id": PHYSICAL,
        "profile": edited(base, clock=4_000_000, electrical=True)})
    assert status == 200 and updated["profile"]["revision"] == 2
    status, stale = call("PUT", f"/api/programming/profiles/{pid}", {
        "revision": 1, "display_name": "Lost update", "base_route_id": PHYSICAL,
        "profile": document})
    assert status == 409 and stale["error"]["code"] == "profile_revision_conflict"
    status, old = call("GET", f"/api/programming/profiles/{pid}?revision=1")
    assert status == 200 and old["profile"]["profile"]["provider"]["settings"] == {
        "swd_clock_hz": 2_000_000}
    assert call("DELETE", f"/api/programming/profiles/{pid}?revision=1")[0] == 409
    assert call("DELETE", f"/api/programming/profiles/{pid}?revision=2")[0] == 200
    assert call("GET", f"/api/programming/profiles/{pid}")[0] == 404
    assert call("GET", f"/api/programming/profiles/{pid}?revision=2")[0] == 200
    assert call("PATCH", f"/api/programming/profiles/{pid}", {})[0] in (404, 405)


@pytest.mark.parametrize("change, code", [
    (lambda d: d["identity"].update(manufacturer_icpn="STM32F103CBT6", part_number="STM32F103CBT6"),
     "ICPN_MISMATCH"),
    (lambda d: d["memory"]["regions"].append(dict(d["memory"]["regions"][0], id="x")),
     "MEMORY_REGION_OVERLAP"),
    (lambda d: d["memory"]["regions"][0].update(address=BASE + 0x100), "MEMORY_REGION_GEOMETRY_INVALID"),
    (lambda d: d["provider"].update(settings={"adapter_speed": 1}), "PROVIDER_SETTING_UNSUPPORTED"),
    (lambda d: d.update(electrical_evidence={"manufacturer_baseline_id": "other-v1",
                                             "sha256": "a" * 64}), "ELECTRICAL_EVIDENCE_MISMATCH"),
    (lambda d: d.update(schema="plasma.programming-profile.v3"), "PROFILE_SCHEMA_UNSUPPORTED"),
])
def test_manager_refuses_an_invalid_profile(catalog_db, change, code):
    base = route()
    document = edited(base)
    change(document)
    with pytest.raises(ProgrammingError) as caught:
        service(catalog_db).create({"display_name": "x", "base_route_id": PHYSICAL,
                                    "profile": document})
    assert caught.value.status == 422 and caught.value.message == code
    assert CatalogSqliteShadowRepository(catalog_db).programming_profiles() == []


def test_electrical_reference_needs_a_resolvable_baseline(catalog_db):
    document = edited(route(), electrical=True)
    with pytest.raises(ProgrammingError, match="ELECTRICAL_EVIDENCE_UNRESOLVABLE"):
        service(catalog_db, electrical=None).create(
            {"display_name": "x", "base_route_id": PHYSICAL, "profile": document})


def test_inapplicable_profile_is_reported_never_rewritten(catalog_db):
    svc = service(catalog_db)
    created = svc.create({"display_name": "Narrow", "base_route_id": PHYSICAL,
                          "profile": edited(route(), region=(BASE, 0x4000))})["profile"]
    # The Route was withdrawn: the Profile stays stored and says why.
    gone = service(catalog_db, routes=(route("mock-site-simulated"),))
    view = gone.list(ICPN)["profiles"][0]
    assert view["status"] == "INVALID" and view["errors"] == ["BASE_ROUTE_UNAVAILABLE"]
    assert view["snapshot_sha256"] == created["snapshot_sha256"]
    with pytest.raises(ProgrammingError) as caught:
        gone.freeze({"profile_id": created["profile_id"], "revision": 1}, icpn=ICPN,
                    target_finalization="NO_RESET")
    assert caught.value.code == "profile_invalid"


def test_real_ic_support_baseline_matches_the_electrical_reference(catalog_db, monkeypatch):
    """The Manager resolves the electrical reference from the installed Product row."""
    from plasma_manager.programming_profiles import _default_electrical

    monkeypatch.setenv("PLASMA_CATALOG_SQLITE_DB", str(catalog_db))
    resolved = _default_electrical(ICPN)
    assert {k: resolved[k] for k in BASELINE} == BASELINE
    assert resolved["programming"]["vdd_programming_v"] == {
        "basis": resolved["programming"]["vdd_programming_v"]["basis"], "min": 2.0, "max": 3.6}


# ---------------------------- CDO-01: ordinary reads never load the Catalog

CUSTOMER = {"record": {"vendor": "STMicroelectronics", "identifier": ICPN},
            "revision": 1, "profile": {"profile_id": "customer-f1"}}


def _link(db, vendor, icpn):
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO controller_overlays VALUES ('official_profile_link',?,?,?)", (
            vendor.casefold(), icpn.casefold(),
            json.dumps({**CUSTOMER, "record": {"vendor": vendor, "identifier": icpn}})))


@pytest.fixture
def warm_catalog(catalog_db, monkeypatch):
    """A verified Catalog with one saved Profile and two customer links; the
    returned list grows by one for every whole-Catalog pass after warm-up,
    whether it keeps the rows or only verifies them."""
    from plasma_web import legacy_device_selector

    monkeypatch.setenv("PLASMA_CATALOG_SQLITE_DB", str(catalog_db))
    pid = _save(CatalogSqliteShadowRepository(catalog_db),
                edited(route(), electrical=True))["profile_id"]
    _link(catalog_db, "STMicroelectronics", ICPN)
    _link(catalog_db, "Nobody", "NOT-OFFICIAL-1")
    loads: list[str] = []
    original = CatalogSqliteShadowRepository._verify_rows.__func__

    def counted(cls, revision, *args):
        loads.append(revision)
        return original(cls, revision, *args)

    monkeypatch.setattr(CatalogSqliteShadowRepository, "_verify_rows", classmethod(counted))
    legacy_device_selector.warm()
    assert len(loads) == 1  # verification itself still runs, once
    loads.clear()
    return SimpleNamespace(db=catalog_db, pid=pid, loads=loads)


def _resolved(view):
    assert view["electrical"]["manufacturer"]["state"] == "RESOLVED"
    assert view["electrical"]["manufacturer"]["sha256"] == BASELINE["sha256"]


def _check_list(body):
    _resolved(body["builtin"][0])
    [saved] = body["profiles"]
    _resolved(saved)
    assert saved["status"] == "VALID" and saved["catalog"] == "PRESENT"


def _check_one(body):
    _resolved(body["profile"])
    assert body["profile"]["status"] == "VALID" and body["profile"]["catalog"] == "PRESENT"


def _check_links(body):
    assert [(e["record"]["identifier"], e["ic_origin"], e["link_status"])
            for e in body["linked_profiles"]] == [
        ("NOT-OFFICIAL-1", "CUSTOMER", "PENDING_OFFICIAL"), (ICPN, "OFFICIAL", "ACTIVE")]


@pytest.mark.parametrize("path,check", [
    ("/api/programming/profiles?icpn=" + ICPN, _check_list),
    ("/api/programming/profiles", _check_list),
    ("/api/programming/profiles/{pid}", _check_one),
    ("/api/catalog/management", _check_links),
    ("/api/catalog/management/search?q=" + ICPN, lambda b: b["official"][0]["identifier"] == ICPN),
    ("/api/catalog/management/official?vendor=STMicroelectronics&icpn=" + ICPN,
     lambda b: b["record"]["identifier"] == ICPN),
    ("/api/devices/search?q=" + ICPN, lambda b: b["results"][0]["icpn"] == ICPN),
], ids=["profiles-icpn", "profiles-all", "profile", "ic-management", "management-search",
        "management-official", "selector"])
def test_ordinary_reads_never_load_the_whole_catalog(manager, warm_catalog, path, check):
    from plasma_manager.bootstrap_server import BootstrapPlasmaManagerHandler

    call, _workflow, _poller, _batches = manager
    BootstrapPlasmaManagerHandler.programming_workflow.profiles = ProgrammingProfileService(
        stand_in(route()))
    for _ in range(2):
        try:
            status, body = call("GET", path.format(pid=warm_catalog.pid))
        finally:  # name the load even when it made the request time out
            assert warm_catalog.loads == []
        assert status == 200
        assert check(body) is not False


def test_electrical_lookup_reads_one_row(warm_catalog):
    from plasma_manager.programming_profiles import _default_electrical

    assert _default_electrical(ICPN)["sha256"] == BASELINE["sha256"]
    assert warm_catalog.loads == []


def test_official_icpn_check_keeps_no_catalog_names(warm_catalog):
    svc = service(warm_catalog.db)  # electrical injected: only the ICPN check reads
    assert svc.list(ICPN)["profiles"][0]["catalog"] == "PRESENT"
    assert warm_catalog.loads == []


def test_batch_freeze_does_not_load_the_catalog(warm_catalog):
    svc = ProgrammingProfileService(stand_in(route()))
    frozen = svc.freeze({"profile_id": warm_catalog.pid, "revision": 1}, icpn=ICPN,
                        target_finalization="NO_RESET")
    assert frozen["profile_id"] == warm_catalog.pid
    assert warm_catalog.loads == []


def test_one_listing_resolves_each_icpn_once(warm_catalog, monkeypatch):
    from plasma_manager import programming_profiles
    from plasma_web import catalog_sqlite_selector as selector

    repo = CatalogSqliteShadowRepository(warm_catalog.db)
    for index in range(8):
        _save(repo, edited(route(), electrical=True), name=f"p{index}")
    reads = []
    original = selector._reads.run
    monkeypatch.setattr(selector._reads, "run",
                        lambda path, read: reads.append(1) or original(path, read))
    svc = ProgrammingProfileService(stand_in(route()),
                                    electrical=programming_profiles._default_electrical)
    assert len(svc.list(ICPN)["profiles"]) == 9
    assert len(reads) == 2  # the ICPN check and one electrical row, not one per Profile


def test_electrical_lookup_needs_exactly_one_catalog_row(catalog_db, monkeypatch):
    from plasma_manager.programming_profiles import _default_electrical
    from plasma_web import catalog_sqlite_selector as selector

    monkeypatch.setenv("PLASMA_CATALOG_SQLITE_DB", str(catalog_db))
    assert _default_electrical("NO-SUCH-ICPN") is None
    assert _default_electrical(ICPN[:-1]) is None  # exact, never a prefix
    assert _default_electrical(ICPN.lower()) == _default_electrical(ICPN) is not None
    with sqlite3.connect(catalog_db) as conn:
        conn.execute("""INSERT INTO catalog_records
            SELECT revision_sha256, 1000000, 'another vendor', icpn_key, record_json, qualification_json
            FROM catalog_records WHERE icpn_key=?""", (ICPN.casefold(),))
        [revision] = conn.execute("SELECT revision_sha256 FROM active_catalog_revision").fetchone()
        # Only the row rule is under test: the validator refuses this edit first.
        with monkeypatch.context() as patch:
            patch.setattr(selector._reads, "run", lambda _path, read: read(conn, revision, {}))
            assert _default_electrical(ICPN) is None


def test_a_profile_write_never_hides_a_changed_catalog(manager, warm_catalog):
    """User data shares the database file: saving it must not launder an edit
    to an Official row, including a row no response shows."""
    from plasma_manager.bootstrap_server import BootstrapPlasmaManagerHandler

    call, _workflow, _poller, _batches = manager
    BootstrapPlasmaManagerHandler.programming_workflow.profiles = ProgrammingProfileService(
        stand_in(route()))
    repo = CatalogSqliteShadowRepository(warm_catalog.db)
    listing = "/api/programming/profiles?icpn=" + ICPN
    _save(repo, edited(route(), clock=2_000_000), name="untampered")
    assert len(call("GET", listing)[1]["profiles"]) == 2
    assert len(warm_catalog.loads) == 1  # the change was noticed and verified again

    with sqlite3.connect(warm_catalog.db) as conn:
        [(key, stored)] = conn.execute("SELECT icpn_key, record_json FROM catalog_records "
                                       "WHERE icpn_key<>? LIMIT 1", (ICPN.casefold(),)).fetchall()
        conn.execute("UPDATE catalog_records SET record_json=json_set(record_json,'$.family','X') "
                     "WHERE icpn_key=?", (key,))
    _save(repo, edited(route(), clock=1_000_000), name="after")
    body = call("GET", listing)[1]
    assert body["builtin"][0]["electrical"]["manufacturer"] == {"state": "UNAVAILABLE"}
    assert {p["catalog"] for p in body["profiles"]} == {"UNAVAILABLE"}
    assert "INVALID" in {p["status"] for p in body["profiles"]}  # evidence no longer resolvable
    assert call("GET", "/api/catalog/management")[0] == 400
    assert call("GET", "/api/devices/search?q=" + ICPN)[0] == 503

    with sqlite3.connect(warm_catalog.db) as conn:
        conn.execute("UPDATE catalog_records SET record_json=? WHERE icpn_key=?", (stored, key))
    _resolved(call("GET", listing)[1]["builtin"][0])


# ------------------------------------------------------- Batch (fake PPU)

def batch_rig(tmp_path, catalog_db, effective_sha, spawn_batch=None, *, aliases=("z2",),
              gateways=None, per_alias=None):
    """``gateways`` (dict) receives one fake PPU per alias when given."""
    from .test_bundle_programming_workflow import CLOCK, EXTRA_RESOURCES  # noqa: F401
    from .test_programming_batch_targets import (
        ACTIVE_SHA, Coordinators, FakeCoordinator, MultiplexGateway, Registry, image)

    coordinators, by_endpoint, endpoints = {}, {}, {}
    for index, alias in enumerate(aliases):
        coordinators[alias] = FakeCoordinator(active_sha=ACTIVE_SHA)
        endpoints[alias] = f"http://192.0.2.{10 + index}:18080"
        by_endpoint[endpoints[alias]] = MultiplexGateway(
            image=image(), coordinator=coordinators[alias],
            resource_for=lambda _a: effective_sha, **(per_alias or {}).get(alias, {}))
        if gateways is not None:
            gateways[alias] = by_endpoint[endpoints[alias]]
    gateway = by_endpoint[endpoints[aliases[0]]]
    root = tmp_path / "routes"
    root.mkdir()
    shutil.copy(ROUTES / f"{PHYSICAL}.json", root)
    workflow = BundleProgrammingWorkflow(
        coordinator=Coordinators(coordinators), registry=Registry(endpoints),
        gateway_client_factory=lambda endpoint, timeout: by_endpoint[endpoint],
        gate=PPUOperationGate(), request_timeout_s=5.0, routes_root=root,
        journal_path=tmp_path / "runs.json",
        sleep=lambda _s: None, spawn=lambda target: target(), poll_interval_s=0.0,
        monotonic=CLOCK)
    workflow.profiles = ProgrammingProfileService(
        workflow, repository_path=lambda: catalog_db, electrical=lambda _i: None)
    batches = ProgrammingBatchCoordinator(
        workflow, journal_path=tmp_path / "batches.json", sleep=lambda _s: None,
        spawn=spawn_batch or (lambda target: target()), poll_interval_s=0.0)
    return batches, workflow, gateway


def _batch_body(workflow, profile, *, targets=None, **extra):
    from .test_programming_batch_targets import image

    start = workflow.issue_batch_start({"kind": "batch"})["start"]["start_id"]
    return {"icpn": ICPN, "targets": targets or [{"ppu_alias": "z2", "site_ids": [2, 3]}],
            "operations": ["erase", "program", "verify"],
            "image_base64": base64.b64encode(image()).decode(), "image_filename": "app.bin",
            "start_id": start, "profile": profile, **extra}


def test_batch_freezes_one_profile_revision_for_every_site_and_cycle(tmp_path, catalog_db,
                                                                     monkeypatch):
    from .test_bundle_programming_workflow import FakeGateway, register_resource

    base = route()
    document = edited(base, clock=2_000_000, region=(BASE, 0x8000))
    effective = profile_v2.apply_profile(base, snapshot(document))
    effective_sha = register_resource(effective)
    deferred = []
    batches, workflow, gateway = batch_rig(tmp_path, catalog_db, effective_sha,
                                           spawn_batch=deferred.append)
    created = workflow.profiles.create({"display_name": "Fast", "base_route_id": PHYSICAL,
                                        "profile": document})["profile"]
    pid, frozen_sha = created["profile_id"], created["snapshot_sha256"]
    # What the native Programmer reports about its Flash writes (#2052).
    ran = {"pacing_us": 80, "busy_check": False, "wait_extra_transfers": 0}
    monkeypatch.setattr(FakeGateway, "evidence_extra", {"flash_write": ran})
    accepted = batches.start_batch(_batch_body(
        workflow, {"profile_id": pid, "revision": 1, "snapshot_sha256": frozen_sha},
        repeat=2, replace_ic_before_next_cycle=False))["batch"]
    assert accepted["profile"]["revision"] == 1
    assert accepted["profile"]["snapshot"] == snapshot(document).data
    # Edited while the Batch runs: the Batch keeps revision 1.
    workflow.profiles.update(pid, {"revision": 1, "display_name": "Faster",
                                   "base_route_id": PHYSICAL,
                                   "profile": edited(base, clock=4_000_000, region=(BASE, 0x8000))})
    deferred.pop()()
    batch = batches.status_batch(accepted["batch_id"])["batch"]
    assert batch["outcome"] == "PASS", json.dumps(batch)[:3000]
    jobs = [post for post in gateway.posts if "job_binding" in post]
    assert len(jobs) == 4                                   # 2 Sites x 2 Cycles
    assert {post["execution_intent"]["profile_snapshot_sha256"] for post in jobs} == {frozen_sha}
    assert {post["job_binding"]["resource_set_sha256"] for post in jobs} == {effective_sha}
    run = workflow.run_status("z2", batch["units"][0]["attempts"][-1]["run_id"])["run"]
    receipt = run["receipt"]
    assert receipt["programming_profile"] == {
        "profile_id": pid, "revision": 1, "display_name": "Fast",
        "base_route_id": PHYSICAL, "snapshot_sha256": frozen_sha}
    assert receipt["observed_profile_snapshot_sha256"] == frozen_sha
    assert receipt["observed_execution_plan_sha256"] == receipt["expected_execution_plan_sha256"]
    assert receipt["provider_settings"]["planned"] == {"swd_clock_hz": 2_000_000}
    assert receipt["provider_settings"]["effective"] == ran
    # Delete never breaks the Batch History: it holds its own frozen snapshot.
    workflow.profiles.delete(pid, 2)
    reloaded = ProgrammingBatchCoordinator(workflow, journal_path=tmp_path / "batches.json")
    kept = reloaded.status_batch(accepted["batch_id"])["batch"]
    assert kept["profile"]["snapshot_sha256"] == frozen_sha


def test_batch_refuses_a_stale_mismatched_or_unpermitted_profile(tmp_path, catalog_db):
    base = route()
    batches, workflow, gateway = batch_rig(tmp_path, catalog_db, "0" * 64)
    # The Route permits every finalization; this Profile narrows it to NO_RESET.
    created = workflow.profiles.create({"display_name": "P", "base_route_id": PHYSICAL,
                                        "profile": edited(base, permitted=["NO_RESET"])})["profile"]
    pid = created["profile_id"]
    cases = [
        ({"profile_id": pid, "revision": 2}, {}, 409, "profile_revision_conflict"),
        ({"profile_id": pid, "revision": 1, "snapshot_sha256": "f" * 64}, {}, 409,
         "profile_revision_conflict"),
        ({"profile_id": pid, "revision": 1}, {"icpn": "STM32F103CBT6"}, 422,
         "profile_icpn_mismatch"),
        ({"profile_id": pid, "revision": 1}, {"target_finalization": "RESET_RUN"}, 422,
         "finalization_not_permitted"),
        ({"profile_id": "a" * 32, "revision": 1}, {}, 404, "profile_not_found"),
        ({"profile_id": pid, "revision": 1, "snapshot": {}}, {}, 400, "invalid_request"),
    ]
    for reference, extra, status, code in cases:
        body = _batch_body(workflow, reference, **extra)
        with pytest.raises(ProgrammingError) as caught:
            batches.start_batch(body)
        assert (caught.value.status, caught.value.code) == (status, code), reference
        # Refused before the start is consumed: the operator may resend it.
        assert workflow._starts[body["start_id"]]["state"] == "ISSUED"
    assert not [post for post in gateway.posts if "job_binding" in post]


# ------------------- who may be programmed: the Route decides, not the Catalog
CUSTOMER_IC = "ACME-F103-64K"                       # in no Official Catalog, at no level


def customer_route() -> dict:
    data = json.loads((ROUTES / f"{PHYSICAL}.json").read_text())
    data["route_id"] = "acme-f103-64k"
    data["profile"]["id"] = "acme-f103-64k-profile"
    data["profile"]["capabilities"]["target"] = CUSTOMER_IC
    data["profile"]["flash_profile"]["icpn"] = CUSTOMER_IC
    return data


@pytest.mark.parametrize("content", ["image", "bundle"])
@pytest.mark.parametrize("own_profile", [False, True], ids=["route profile", "custom profile"])
@pytest.mark.parametrize("icpn", [ICPN, CUSTOMER_IC], ids=["official IC", "customer IC"])
def test_an_ic_with_a_route_is_programmed_whoever_owns_it(
        tmp_path, catalog_db, icpn, own_profile, content):
    from .test_bundle_programming_workflow import register_resource
    from .test_programming_batch_targets import image

    base = route() if icpn == ICPN else bundle_v3.parse_route(customer_route())
    document = edited(base, clock=2_000_000)
    used = profile_v2.apply_profile(base, snapshot(document)) if own_profile else base
    batches, workflow, gateway = batch_rig(tmp_path, catalog_db, register_resource(used))
    (workflow.routes_root / "acme.json").write_text(json.dumps(customer_route()))
    body = _batch_body(workflow, None, icpn=icpn)
    del body["profile"]
    if own_profile:
        created = workflow.profiles.create({"display_name": "Own", "profile": document,
                                            "base_route_id": base.route_id})["profile"]
        assert created["catalog"] == ("PRESENT" if icpn == ICPN else "ABSENT")
        body["profile"] = {"profile_id": created["profile_id"], "revision": 1}
    if content == "bundle":
        del body["image_base64"], body["image_filename"]
        body["bundle_base64"] = base64.b64encode(bundle_v3.build_image_bundle(
            used, image(), image_filename="app.bin", asset_package_id="acme-app",
            bundle_name="acme-app").archive).decode()
    batch = batches.start_batch(body)["batch"]
    assert batch["outcome"] == "PASS", json.dumps(batch)[:2000]
    assert {post["job_binding"]["icpn"] for post in gateway.posts} == {icpn}


def test_a_customer_ic_without_a_matching_route_bundle_or_profile_is_refused_alone(
        tmp_path, catalog_db):
    from .test_programming_batch_targets import image

    batches, workflow, gateway = batch_rig(
        tmp_path, catalog_db, bundle_v3.resource_set_sha256(bundle_v3.resource_set_descriptor(route())))

    def refused(**changes):
        body = {**_batch_body(workflow, None), "icpn": CUSTOMER_IC, **changes}
        body = {key: value for key, value in body.items() if value is not None}
        with pytest.raises(ProgrammingError) as caught:
            batches.start_batch(body)
        assert workflow._starts[body["start_id"]]["state"] == "ISSUED"
        return caught.value.status, caught.value.code

    assert refused() == (422, "programming_route_not_found")
    (workflow.routes_root / "acme.json").write_text(json.dumps(customer_route()))
    official = base64.b64encode(bundle_v3.build_image_bundle(
        route(), image(), image_filename="app.bin", asset_package_id="app",
        bundle_name="app").archive).decode()
    assert refused(bundle_base64=official, image_base64=None, image_filename=None) == (
        422, "bundle_incompatible")
    own = bundle_v3.parse_route(customer_route())
    profile = workflow.profiles.create({"display_name": "Own", "base_route_id": own.route_id,
                                        "profile": edited(own)})["profile"]
    assert refused(icpn=ICPN, profile={"profile_id": profile["profile_id"], "revision": 1}) == (
        422, "profile_icpn_mismatch")
    assert not batches._batches and not gateway.posts
    # The Manager still works.
    body = _batch_body(workflow, None)
    del body["profile"]
    assert batches.start_batch(body)["batch"]["outcome"] == "PASS"


# ------------------------- Phase 4: the frozen revision under every lifecycle path

TWO_PPUS = [{"ppu_alias": "z2", "site_ids": [2, 3]}, {"ppu_alias": "z2b", "site_ids": [2]}]


def profile_batch_rig(tmp_path, catalog_db, **rig):
    from .test_bundle_programming_workflow import register_resource

    base = route()
    document = edited(base, clock=2_000_000, region=(BASE, 0x8000))
    effective_sha = register_resource(profile_v2.apply_profile(base, snapshot(document)))
    gateways = {}
    batches, workflow, _gateway = batch_rig(tmp_path, catalog_db, effective_sha,
                                            aliases=("z2", "z2b"), gateways=gateways, **rig)
    created = workflow.profiles.create({"display_name": "Fast", "base_route_id": PHYSICAL,
                                        "profile": document})["profile"]
    reference = {"profile_id": created["profile_id"], "revision": 1,
                 "snapshot_sha256": created["snapshot_sha256"]}

    def edit_then_delete():
        workflow.profiles.update(created["profile_id"], {
            "revision": 1, "display_name": "Edited", "base_route_id": PHYSICAL,
            "profile": edited(base, clock=4_000_000, region=(BASE, 0x8000))})
        workflow.profiles.delete(created["profile_id"], 2)

    return batches, workflow, gateways, reference, effective_sha, edit_then_delete


def jobs_of(gateways):
    return [post for gateway in gateways.values() for post in gateway.posts
            if "job_binding" in post]


def assert_one_revision(posts, frozen_sha, effective_sha):
    assert posts
    assert {p["execution_intent"]["profile_snapshot_sha256"] for p in posts} == {frozen_sha}
    assert {p["job_binding"]["resource_set_sha256"] for p in posts} == {effective_sha}


def test_retry_resends_the_frozen_revision_after_the_profile_changed(tmp_path, catalog_db):
    deferred = []
    batches, workflow, gateways, reference, effective_sha, edit_then_delete = profile_batch_rig(
        tmp_path, catalog_db, spawn_batch=deferred.append,
        per_alias={"z2": {"job_final": ["failed", "success"]}})
    accepted = batches.start_batch(_batch_body(workflow, reference, targets=TWO_PPUS,
                                               retry_limit=1))["batch"]
    edit_then_delete()
    deferred.pop()()
    batch = batches.status_batch(accepted["batch_id"])["batch"]
    assert batch["outcome"] == "PASS", json.dumps(batch)[:3000]
    assert sorted(len(u["attempts"]) for u in batch["units"]) == [1, 1, 2]   # one Retry
    posts = jobs_of(gateways)
    assert len(posts) == 4
    assert_one_revision(posts, reference["snapshot_sha256"], effective_sha)
    assert batch["profile"]["revision"] == 1


def test_stop_queuing_keeps_the_frozen_revision_and_queues_nothing(tmp_path, catalog_db):
    import threading

    from .test_programming_batch_targets import defer_admission

    batches, workflow, gateways, reference, effective_sha, edit_then_delete = profile_batch_rig(
        tmp_path, catalog_db)
    stopped, seen = threading.Event(), {}
    defer_admission(batches, workflow, lambda alias, site: (alias, site) != ("z2", 2), stopped)
    original = gateways["z2"].relay

    def relay(method, path, **kw):
        if method == "GET" and path == "/api/status" and gateways["z2"].posts and not seen:
            edit_then_delete()
            seen["view"] = batches.request_stop_batch(next(iter(batches._batches)),
                                                      {"stop": "STOP_QUEUING"})
            stopped.set()
        return original(method, path, **kw)

    gateways["z2"].relay = relay
    accepted = batches.start_batch(_batch_body(workflow, reference, targets=TWO_PPUS))["batch"]
    batch = batches.status_batch(accepted["batch_id"])["batch"]
    assert [(u["ppu_alias"], u["site_id"], u["status"]) for u in batch["units"]] == [
        ("z2", 2, "FINISHED"), ("z2", 3, "SKIPPED"), ("z2b", 2, "SKIPPED")]
    assert batch["execution_status"] == "STOPPED" and batch["outcome"] == "PARTIAL"
    assert_one_revision(jobs_of(gateways), reference["snapshot_sha256"], effective_sha)
    assert len(jobs_of(gateways)) == 1
    assert batch["profile"]["snapshot_sha256"] == reference["snapshot_sha256"]


def test_outcome_unknown_and_manager_restart_keep_the_frozen_revision(tmp_path, catalog_db):
    held = []
    batches, workflow, gateways, reference, effective_sha, edit_then_delete = profile_batch_rig(
        tmp_path, catalog_db, spawn_batch=held.append, per_alias={"z2b": {"post_raises": True}})
    accepted = batches.start_batch(_batch_body(workflow, reference, targets=TWO_PPUS))["batch"]
    edit_then_delete()
    held.pop()()
    batch = batches.status_batch(accepted["batch_id"])["batch"]
    # A Job that may have reached the PPU is UNKNOWN, latched and never resent.
    assert [u["outcome"] for u in batch["units"]] == ["PASS", "PASS", "OUTCOME_UNKNOWN"]
    assert workflow._unknown_latched("z2b") is not None
    assert len(gateways["z2b"].posts) == 1
    assert_one_revision(jobs_of(gateways), reference["snapshot_sha256"], effective_sha)
    # Manager restart (new coordinator over the same journal), Profile deleted:
    # the Batch still names, and Recovery reads, its own frozen Snapshot.
    reloaded = ProgrammingBatchCoordinator(workflow, journal_path=tmp_path / "batches.json")
    kept = reloaded.status_batch(accepted["batch_id"])["batch"]
    assert kept["profile"] == batch["profile"]
    assert kept["profile"]["snapshot"] == snapshot(edited(
        route(), clock=2_000_000, region=(BASE, 0x8000))).data
    assert [u["outcome"] for u in kept["units"]] == ["PASS", "PASS", "OUTCOME_UNKNOWN"]
    assert len(jobs_of(gateways)) == 3


def test_a_restart_during_a_profile_attempt_is_unknown_and_resends_nothing(tmp_path, catalog_db):
    held = []
    batches, workflow, gateways, reference, _sha, edit_then_delete = profile_batch_rig(
        tmp_path, catalog_db, spawn_batch=held.append)
    workflow.spawn = held.append
    accepted = batches.start_batch(_batch_body(workflow, reference, targets=TWO_PPUS))["batch"]
    edit_then_delete()

    class Died(BaseException):
        pass

    batches.sleep = lambda _s: (_ for _ in ()).throw(Died())
    with pytest.raises(Died):
        held.pop()()
    sent = len(jobs_of(gateways))
    reloaded = ProgrammingBatchCoordinator(workflow, journal_path=tmp_path / "batches.json")
    batch = reloaded.status_batch(accepted["batch_id"])["batch"]
    assert {u["outcome"] for u in batch["units"]} <= {"OUTCOME_UNKNOWN", "BLOCKED"}
    assert "OUTCOME_UNKNOWN" in {u["outcome"] for u in batch["units"]}
    assert batch["profile"]["snapshot_sha256"] == reference["snapshot_sha256"]
    assert len(jobs_of(gateways)) == sent                    # nothing resent


# ---------------------------------- Provider receives the edited setting

def test_profile_swd_clock_reaches_the_openocd_adapter_argv():
    """Profile -> Bundle -> SiteManager admission -> C-3 Worker -> ABI-v5 argv."""
    from .test_c3_programming_operations import ops_route, run, short_tmp, submit, FW_A, PPU_ID
    from .test_c3_rest_flash_cycle import Stack

    base = ops_route()
    user = snapshot(edited(base, clock=2_000_000, region=(BASE, 0x4000), electrical=True))
    effective = profile_v2.apply_profile(base, user)
    resource = bundle_v3.resource_set_descriptor(effective)

    async def scenario():
        with short_tmp() as folder:
            built = bundle_v3.build_user_image_bundle(effective, FW_A)
            stack = Stack(Path(folder), bundle_options={"programming_bundle": built},
                          in_process=True)
            async with stack:
                from .test_c3_programming_operations import ops_body
                status, job = await submit(stack, ops_body(
                    resource, ["erase", "program", "verify"], FW_A))
                assert status == 202 and job["state"] == "success", json.dumps(job)
                argv = stack.sim.argvs[-1]
                assert "adapter speed 2000" in argv
                evidence = job["result"]["details"]["programming"]
                assert evidence["adapter_khz"] == 2000
                assert job["job_binding"]["profile_snapshot_sha256"] == user.sha256
                assert job["job_binding"]["provider_settings"] == {"swd_clock_hz": 2_000_000}
                # Outside the Profile Region: refused before any Site work.
                outside = bundle_v3.resource_set_descriptor(base)
                status, refused = await submit(stack, ops_body(
                    outside, ["erase"], None, address=BASE + 0x4000, length=1024))
                assert refused.get("state") != "success"
                assert len(stack.sim.argvs) == 1
    assert PPU_ID
    run(scenario())


# ------------------------------------------------- pacing and BSY check (#2052)

@pytest.mark.parametrize("pacing,check,risks", [
    (80, False, ["BUSY_CHECK_OFF"]), (0, False, []), (80, True, [])])
@pytest.mark.parametrize("verify", [True, False])
def test_the_user_decides_and_the_receipt_says_what_ran(
        tmp_path, catalog_db, monkeypatch, pacing, check, risks, verify):
    from .test_bundle_programming_workflow import FakeGateway, register_resource
    from .test_native_stm32f1_programmer import ROUTE

    base = bundle_v3.parse_route(json.loads(ROUTE.read_text()))
    document = json.loads(profile_v2.builtin_profile(base).canonical_json)
    document["provider"]["settings"].update(programming_pacing_us=pacing, busy_check_enable=check)
    effective_sha = register_resource(profile_v2.apply_profile(base, snapshot(document)))
    batches, workflow, _ = batch_rig(tmp_path, catalog_db, effective_sha)
    shutil.copy(ROUTE, tmp_path / "routes")
    view = workflow.profiles.create({"display_name": "Paced", "base_route_id": base.route_id,
                                     "profile": document})["profile"]
    wanted = {"pacing_us": pacing, "busy_check": check or pacing == 0}
    waits = {"program_unit_timeout_ms": 100, "erase_unit_timeout_ms": 200, "busy_poll_us": 0}
    assert view["effective_programming"] == {**wanted, **waits, "risks": risks}
    ran = {**wanted, "wait_extra_transfers": 0}
    monkeypatch.setattr(FakeGateway, "evidence_extra", {"flash_write": ran, "flash_waits": waits})
    accepted = batches.start_batch(_batch_body(
        workflow, {"profile_id": view["profile_id"], "revision": 1},
        operations=["erase", "program"] + ["verify"] * verify))["batch"]
    batch = batches.status_batch(accepted["batch_id"])["batch"]
    assert batch["outcome"] == "PASS", batch
    assert batch.get("result_note") == (None if verify else "VERIFY NOT_PERFORMED")
    receipt = workflow.run_status("z2", batch["units"][0]["attempts"][-1]["run_id"])["run"]["receipt"]
    assert receipt["provider_settings"]["effective"] == {**ran, **waits}
    assert receipt["verification"] == ("PERFORMED" if verify else "NOT_PERFORMED")


def paced_batch(tmp_path, catalog_db, pacing, image, *, operations=("erase", "program", "verify"),
                filename="fw.bin"):
    from .test_bundle_programming_workflow import register_resource
    from .test_native_stm32f1_programmer import ROUTE

    base = bundle_v3.parse_route(json.loads(ROUTE.read_text()))
    document = json.loads(profile_v2.builtin_profile(base).canonical_json)
    document["provider"]["settings"].update(programming_pacing_us=pacing)
    batches, workflow, gateway = batch_rig(tmp_path, catalog_db, register_resource(
        profile_v2.apply_profile(base, snapshot(document))))
    shutil.copy(ROUTE, tmp_path / "routes")
    view = workflow.profiles.create({"display_name": "Paced", "base_route_id": base.route_id,
                                     "profile": document})["profile"]
    body = _batch_body(workflow, {"profile_id": view["profile_id"], "revision": 1},
                       operations=list(operations))
    if image is not None:
        body.update(image_base64=base64.b64encode(image).decode(), image_filename=filename)
    return batches, gateway, body


# 65,536 bytes are 32,768 Flash writes: 5,493 us fit into 180 s, 5,494 us do not.
@pytest.mark.parametrize("pacing,size,refused", [
    (5_493, 65_536, False), (5_494, 65_536, True), (5_494, 65_534, True),
    (1_000_000, 360, False), (1_000_000, 361, True)])
def test_a_pacing_that_cannot_fit_into_the_job_is_refused_before_start(
        tmp_path, catalog_db, pacing, size, refused):
    batches, gateway, body = paced_batch(tmp_path, catalog_db, pacing, b"\x5a" * size)
    if not refused:
        batch = batches.status_batch(batches.start_batch(body)["batch"]["batch_id"])["batch"]
        assert batch["outcome"] == "PASS", batch
        # The time that was checked is the time the PPU gets.
        assert {post["timeout_s"] for job in gateway.jobs.values() for post in job.posts} == {profile_v2.JOB_TIMEOUT_S}
        return
    with pytest.raises(ProgrammingError) as denied:
        batches.start_batch(body)
    assert (denied.value.status, denied.value.code) == (422, "pacing_exceeds_job_time")
    assert not batches._batches and not gateway.jobs
    # The start_id was not used up: the same request with a smaller Image starts.
    body["image_base64"] = base64.b64encode(b"\x5a" * 128).decode()
    assert batches.start_batch(body)["batch"]["batch_id"]


@pytest.mark.parametrize("seconds,size,refused", [
    (None, 360, False), (None, 361, True), (300, 600, False), (300, 601, True), (10, 21, True)])
def test_the_pacing_is_judged_by_the_chosen_job_timeout(tmp_path, catalog_db, seconds, size,
                                                        refused):
    batches, gateway, body = paced_batch(tmp_path, catalog_db, 1_000_000, b"\x5a" * size)
    if seconds is not None:
        body["job_timeout_s"] = seconds
    if refused:
        with pytest.raises(ProgrammingError, match="nothing was started") as denied:
            batches.start_batch(body)
        assert denied.value.code == "pacing_exceeds_job_time" and not gateway.jobs
        return
    batch = batches.status_batch(batches.start_batch(body)["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "PASS", batch
    assert {post["timeout_s"] for job in gateway.jobs.values() for post in job.posts} == {
        float(seconds or 180)}


@pytest.mark.parametrize("seconds", [10, 180, 300])
def test_the_manager_waits_longer_than_the_job_may_take(tmp_path, catalog_db, seconds):
    """It says UNKNOWN only 120 s after the Job Timeout, never while the Job may run."""
    from plasma_manager import programming
    batches, gateway, body = paced_batch(tmp_path, catalog_db, 0, b"\x5a" * 64)
    workflow = batches.workflow
    now = [1000.0]
    workflow.monotonic, workflow.sleep = lambda: now[0], lambda s: now.__setitem__(0, now[0] + 1)
    workflow.status_observer = None
    client = type("Client", (), {"endpoint": None})()
    reads = []

    def running(_client, path):
        reads.append(now[0])
        return {"node_role": "ppu", "terminal_evidence": [], "sites": [
            {"site_id": 2, "latest_job": {"job_id": "j", "state": "running"}}]}
    workflow._gateway_get = running
    record = programming._Run("r", "z2", 2, {"job_timeout_s": seconds})
    with pytest.raises(programming._OutcomeUnknown, match="JOB_RESULT_UNKNOWN_DO_NOT_RESUBMIT"):
        workflow._poll_job(record, client, "j")
    assert reads[-1] - 1000.0 == seconds + programming.JOB_RESULT_MARGIN_S == seconds + 120


@pytest.mark.parametrize("operations,image,filename", [
    (("verify",), b"\x5a" * 1024, "fw.bin"),
    (("erase", "program", "verify"), b":020000040800F2\n" + b":0100000001FE\n"
     + b":00000001FF\n" * 1 + b"\n" * 1024, "fw.hex")])
def test_the_ppu_alone_judges_a_job_without_program_and_an_intel_hex_file(
        tmp_path, catalog_db, operations, image, filename):
    batches, _, body = paced_batch(tmp_path, catalog_db, 1_000_000, image,
                                   operations=operations, filename=filename)
    assert batches.start_batch(body)["batch"]["batch_id"]
