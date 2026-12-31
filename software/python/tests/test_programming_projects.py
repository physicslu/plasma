"""Host-only: Official Configs, Projects and Quick Programming (#2052, P3).

Real workflow, Batch coordinator, Profile store and files; only the PPUs are
fakes. Nothing here is a device result.
"""
from __future__ import annotations

import base64
import io
import json
import shutil
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from plasma_manager import fpga_images, programmer_identity, programming_projects
from plasma_manager.bootstrap import PPU_CLASS_MOCK, PPU_CLASS_PHYSICAL, PPU_CLASS_UNKNOWN
from plasma_manager.programming import BatchPreparation, ProgrammingError
from plasma_manager.programming_profiles import ProgrammingProfileService
from plasma_opf import bundle_v3, profile_v2

from .test_bundle_programming_workflow import (
    EXTRA_RESOURCES, ICPN, ROUTES, custom_fpga_bundle, image)
from .test_native_stm32f1_programmer import ROUTE as NATIVE_ROUTE
from .test_programming_batch_targets import one, rig
from .test_programming_profile_editor import (  # noqa: F401 - fixtures
    catalog_db, catalog_template, manager)

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "utilities/plasmactl/src"), str(ROOT / "scripts")]
import ppu_asset_set  # noqa: E402
from plasma_cli.main import main as plasmactl  # noqa: E402

FULL = ["erase", "program", "verify"]
OFFICIAL_IMAGE = ROUTES / "official/z2-swd-opp-v1-cd216fca3509.zip"
OFFICIAL_SHA = fpga_images.read(OFFICIAL_IMAGE.read_bytes(), "official").sha256
B64 = base64.b64encode(image()).decode()


@pytest.fixture
def bench(tmp_path, catalog_db):  # noqa: F811
    batches, workflow, gateways, coordinators = rig(tmp_path)
    shutil.rmtree(workflow.routes_root)
    shutil.copytree(ROUTES, workflow.routes_root)
    proofs = {"z2": PPU_CLASS_PHYSICAL}
    workflow.coordinator.credentials = SimpleNamespace(
        ppu_class=lambda alias: proofs.get(alias, PPU_CLASS_UNKNOWN))
    workflow.profiles = ProgrammingProfileService(
        workflow, repository_path=lambda: catalog_db, electrical=lambda _icpn: None)
    return SimpleNamespace(batches=batches, workflow=workflow, projects=workflow.projects,
                           gateway=gateways["z2"], proofs=proofs, tmp=tmp_path,
                           coordinator=coordinators["z2"])


def save(bench, config=None, **extra):
    return bench.projects.save({"name": "Line 1", "icpn": ICPN, "image_base64": B64,
                                "image_filename": "app.bin",
                                "config": {"official": "physical"} if config is None else config, **extra})["project"]


def start(bench, monkeypatch=None, **body):
    """Run it on a PPU that already holds exactly the Resources asked for."""
    body = {"targets": [one("z2", 2)], "start_id": bench.workflow.issue_batch_start(
        {"kind": "batch"})["start"]["start_id"], **body}
    if monkeypatch is not None:
        prepare = bench.workflow._prepared_for

        def prepared_for(*args, **kw):
            prepared = prepare(*args, **kw)
            resource, sha = prepared.resources[:2]
            monkeypatch.setitem(EXTRA_RESOURCES, sha, resource)
            bench.gateway.resource_for = lambda _active: sha
            # The PPU holds this very Set and has loaded its FPGA Image.
            active = bench.coordinator.active_sha = prepared.resources[2].archive_sha256
            bench.coordinator.fpga_plan = {
                "decision": "reuse", "code": "FPGA_ACTIVE_IMAGE_COMPATIBLE",
                "asset_set_sha256": active, "image_id": "loaded"}
            return prepared
        monkeypatch.setattr(bench.workflow, "_prepared_for", prepared_for)
    accepted = bench.batches.start_batch(body)["batch"]
    return bench.batches.status_batch(accepted["batch_id"])["batch"]


def refused(call, code, status=None):
    with pytest.raises(ProgrammingError) as caught:
        call()
    assert caught.value.code == code, (caught.value.code, caught.value.message)
    assert status in (None, caught.value.status)
    return caught.value.message


def customer_config(bench, *, route_id="z2-site2-stm32f103c8t6-operations", settings=None, **job):
    """A Customer Config: the built-in Profile with these settings, and its Job."""
    [route] = [r for r in bench.workflow.profiles._routes().values() if r.route_id == route_id]
    document = json.loads(profile_v2.builtin_profile(route).canonical_json)
    document["provider"]["settings"].update(settings or {})
    return bench.workflow.profiles.create({
        "display_name": "Mine", "base_route_id": route_id, "profile": document,
        "job": {"fpga_package_sha256": OFFICIAL_SHA, "operations": FULL,
                "target_finalization": "NO_RESET", "retry_limit": 2, **job}})["profile"]


def named(profile):
    return {"profile_id": profile["profile_id"], "revision": profile["revision"]}


# ----------------------------------------------------------------- official Config

def test_the_official_config_names_the_approved_image_and_the_tested_configuration():
    config = json.loads((ROUTES / "official/z2-stm32f103c8t6.json").read_text())
    [approved] = [entry for entry in ppu_asset_set.FPGA_LIBRARY if entry["programming"]]
    raw = OFFICIAL_IMAGE.read_bytes()
    assert bundle_v3.sha256_hex(raw) == approved["asset_set_sha256"]
    shipped = fpga_images.read(raw, "official")
    digests = {item["sha256"] for item in shipped.package["files"]}
    assert {approved["bin_sha256"], approved["manifest_sha256"]} <= digests
    assert shipped.image_id == approved["image_id"]
    assert config["fpga_image"]["fpga_package_sha256"] == shipped.sha256
    # Exact ICPN, Provider target, ABI and Image of the one direct hardware result.
    tested = {item["configuration_id"]: item for item in json.loads(
        (ROOT / "release/physical-compatibility/l3-configurations-v2.json").read_text()
        )["configurations"]}[config["evidence"]["configuration_id"]]
    route = bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json")
    assert tested["result"] == "PASSED" and tested["identity"]["icpn"] == config["icpn"] == route.icpn
    assert tested["engine"]["fpga_image_id"] == shipped.image_id
    assert tested["engine"]["abi"] == route.capabilities["driver_abi"]
    assert tested["engine"]["target_config"] == route.flash_profile["target_config"]
    assert set(config["job"]["operations"]) <= set(tested["physical_scope"])


def test_an_ic_of_the_same_family_has_no_official_config(bench):
    for icpn in ("STM32F103CBT6", "STM32F103C8T7", "stm32f103c8t6"):
        refused(lambda: bench.projects.official(icpn, mock=False), "official_config_not_found", 422)


def test_the_official_config_is_shown_read_only_beside_its_profile(bench):
    shown = {entry["base_route_id"]: entry for entry in bench.workflow.profiles.list(ICPN)["builtin"]}
    physical = shown["z2-site2-stm32f103c8t6-operations"]
    assert physical["official"]["evidence"]["basis"] == "DIRECT_HIL"
    assert physical["job"] == {"fpga_package_sha256": OFFICIAL_SHA, "operations": FULL,
                               "target_finalization": "NO_RESET", "retry_limit": 0}
    assert shown["mock-site-simulated"]["official"]["evidence"]["basis"] == "SIMULATED"


@pytest.mark.parametrize("change, code", [
    ("route", "official_config_changed"), ("image", "fpga_image_unavailable"),
    ("config", "official_config_damaged"), ("twice", "official_config_ambiguous")])
def test_a_changed_release_file_refuses_quick_programming(bench, change, code):
    official = bench.workflow.routes_root / "official"
    if change == "route":
        path = next(p for p in bench.workflow.routes_root.glob("*.json")
                    if json.loads(p.read_text())["route_id"].startswith("z2-site2"))
        data = json.loads(path.read_text())
        data["description"] = "changed"
        path.write_text(json.dumps(data))
    elif change == "image":
        path = official / OFFICIAL_IMAGE.name
        path.write_bytes(path.read_bytes()[:-200])
    elif change == "config":
        (official / "z2-stm32f103c8t6.json").write_text("{}")
    else:
        shutil.copy(official / "z2-stm32f103c8t6.json", official / "again.json")
    refused(lambda: start(bench, quick=True, icpn=ICPN, image_base64=B64,
                          image_filename="app.bin"), code)
    assert bench.gateway.posts == [] and bench.batches._batches == {}


# --------------------------------------------------------------------- the FPGA Images

def _rezip(raw, change):
    with zipfile.ZipFile(io.BytesIO(raw)) as source:
        members = {name: source.read(name) for name in source.namelist()}
    change(members)
    return bundle_v3.canonical_zip(members)


def test_an_added_image_is_the_same_image_from_any_bundle(tmp_path):
    images = fpga_images.FpgaImages(tmp_path / "state.json")
    source = tmp_path / "a.zip"
    source.write_bytes(OFFICIAL_IMAGE.read_bytes())
    assert images.add(source) == images.add(source) == OFFICIAL_SHA
    [entry] = images.list()
    assert (entry["status"], entry["origin"]) == ("VALID", "customer")
    # A programming Bundle that carries an Image serves as a source as well.
    route = bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json")
    built, members, _metadata = custom_fpga_bundle(route, image())
    source.write_bytes(built.archive)
    assert images.get(images.add(source)).members == members
    path = tmp_path / "fpga-images" / f"{OFFICIAL_SHA}.zip"
    path.write_bytes(built.archive)
    with pytest.raises(fpga_images.FpgaImageError, match="FPGA_IMAGE_CHANGED"):
        images.get(OFFICIAL_SHA)
    with pytest.raises(fpga_images.FpgaImageError, match="FPGA_IMAGE_CHANGED"):
        images.add(OFFICIAL_IMAGE)  # never hidden by adding it again
    assert {e["status"] for e in images.list()} == {"VALID", "INVALID"}
    images.remove(OFFICIAL_SHA)
    with pytest.raises(fpga_images.FpgaImageError, match="FPGA_IMAGE_NOT_FOUND"):
        images.get(OFFICIAL_SHA)


def _bin(members):
    return next(name for name in members if name.endswith(".bin"))


def _entry(**values):
    def change(members):
        manifest = json.loads(members["manifest.json"])
        manifest["packages"][0]["files"][0].update(values)
        members["manifest.json"] = json.dumps(manifest).encode()
    return change


@pytest.mark.parametrize("change, code", [
    (lambda m: m.update({_bin(m): b"x" * len(m[_bin(m)])}), "FPGA_IMAGE_FILE_MISMATCH"),
    (lambda m: m.pop(_bin(m)), "FPGA_IMAGE_FILE_INVALID"),
    (lambda m: m.pop("manifest.json"), "FPGA_IMAGE_FILE_INVALID"),
    (_entry(path="payload/packages/opp-common-swd5-cd216fca3509/fpga/../../x.bin"),
     "FPGA_IMAGE_PACKAGE_INVALID"),
    (_entry(path="/etc/x.bin"), "FPGA_IMAGE_PACKAGE_INVALID"),
    (_entry(size=17_000_000), "FPGA_IMAGE_PACKAGE_INVALID"),
    (_entry(executable=True), "FPGA_IMAGE_PACKAGE_INVALID")])
def test_a_damaged_image_file_is_refused(change, code):
    with pytest.raises(fpga_images.FpgaImageError, match=code):
        fpga_images.read(_rezip(OFFICIAL_IMAGE.read_bytes(), change), "customer")


def test_a_file_that_is_no_image_is_refused(tmp_path):
    for raw in (b"", b"not a zip", bundle_v3.canonical_zip({"manifest.json": b"[]"})):
        with pytest.raises(fpga_images.FpgaImageError):
            fpga_images.read(raw, "customer")


def test_the_host_command_manages_images(tmp_path, capsys):
    config = tmp_path / "manager.yaml"
    config.write_text(yaml.safe_dump({"manager": {
        "registry_state_path": str(tmp_path / "state" / "ppus.json")}, "ppus": []}))

    def run(action, *extra):
        code = plasmactl(["fpga-image", action, "--manager-config", str(config), *extra])
        out = capsys.readouterr()
        return code, json.loads(out.out or out.err)
    assert run("add", "--file", str(OFFICIAL_IMAGE)) == (
        0, {"ok": True, "fpga_package_sha256": OFFICIAL_SHA, "action": "add"})
    assert run("list")[1]["fpga_images"][0]["fpga_package_sha256"] == OFFICIAL_SHA
    assert run("remove", "--sha256", OFFICIAL_SHA)[0] == 0
    code, answer = run("remove", "--sha256", OFFICIAL_SHA)
    assert code != 0 and "FPGA_IMAGE_NOT_FOUND" in answer["error"]


# ---------------------------------------------------------------- the Customer Config

def test_the_job_settings_belong_to_one_revision(bench):
    first = customer_config(bench)
    assert first["job"]["retry_limit"] == 2
    second = bench.workflow.profiles.update(first["profile_id"], {
        "display_name": "Mine", "base_route_id": first["base_route_id"],
        "profile": first["profile"], "revision": 1})["profile"]
    # Saved without them: never filled in from the revision before.
    assert second["revision"] == 2 and second["job"] is None
    assert bench.workflow.profiles.get(first["profile_id"], 1)["profile"]["job"] == first["job"]
    refused(lambda: save(bench, named(second)), "config_incomplete", 422)
    refused(lambda: save(bench, named(first)), "profile_revision_conflict", 409)


@pytest.mark.parametrize("job", [
    {"operations": ["program", "erase"]}, {"operations": ["erase"]}, {"operations": []},
    {"retry_limit": 6}, {"retry_limit": -1}, {"retry_limit": True},
    {"target_finalization": "RESET"}, {"extra": 1}])
def test_wrong_job_settings_save_no_config(bench, job):
    refused(lambda: customer_config(bench, **job), "config_job_invalid", 422)
    assert bench.workflow.profiles.list(ICPN)["profiles"] == []


def test_a_config_takes_only_an_image_that_exists_and_fits(bench, monkeypatch):
    refused(lambda: customer_config(bench, fpga_package_sha256="0" * 64),
            "fpga_image_unavailable", 422)
    monkeypatch.setattr(fpga_images.FpgaImage, "abi", 6, raising=False)
    monkeypatch.setattr(fpga_images.FpgaImage, "fits", lambda self, route: False)
    refused(lambda: customer_config(bench), "fpga_image_incompatible", 422)


def test_an_image_of_another_abi_or_board_does_not_fit():
    route = bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json")
    from dataclasses import replace
    shipped = fpga_images.read(OFFICIAL_IMAGE.read_bytes(), "official")
    assert shipped.fits(route)
    assert not replace(shipped, abi=6).fits(route)
    assert not replace(shipped, target={**shipped.target, "board": "other"}).fits(route)


def test_a_failed_write_of_the_job_settings_is_reported(bench, monkeypatch):
    def broken(*_a, **_k):
        raise OSError("disk")
    monkeypatch.setattr(programming_projects, "write_state", broken)
    refused(lambda: customer_config(bench), "config_job_not_saved", 500)
    [kept] = bench.workflow.profiles.list(ICPN)["profiles"]
    assert kept["job"] is None


# -------------------------------------------------------------------------- Projects

def test_a_project_freezes_everything_and_survives_a_restart(bench, monkeypatch):
    config = customer_config(bench, settings={"swd_clock_hz": 2_000_000})
    project = save(bench, named(config))
    assert project["qualification"] == "CUSTOMER / NOT QUALIFIED"
    assert project["job"] == config["job"] and project["config"]["revision"] == 1
    assert project["fpga_image"]["fpga_package_sha256"] == OFFICIAL_SHA
    assert project["programmer"] == {"component": "openocd-engine",
                                     **programmer_identity.TRUSTED["openocd-engine"][0]}
    root = bench.tmp / "programming-projects"
    raw = (root / f"{project['project_id']}.json").read_bytes()
    assert bundle_v3.sha256_hex(raw) == project["project_id"]
    assert (root / f"{project['project_id']}.bundle").stat().st_size < 200_000
    # The Config changes and goes; the Project does not.
    bench.workflow.profiles.update(config["profile_id"], {
        "display_name": "Other", "base_route_id": config["base_route_id"],
        "profile": config["profile"], "revision": 1})
    bench.workflow.profiles.delete(config["profile_id"], 2)
    again = programming_projects.ProjectService(bench.workflow, bench.tmp / "runs.json")
    assert again.get(project["project_id"])["project"] == project
    batch = start(bench, monkeypatch, project_id=project["project_id"])
    assert batch["outcome"] == "PASS", batch
    assert batch["project"]["project_id"] == project["project_id"]
    assert batch["policy"]["retry_limit"] == 2
    assert batch["profile"]["snapshot"]["provider"]["settings"]["swd_clock_hz"] == 2_000_000
    assert (root / f"{project['project_id']}.json").read_bytes() == raw
    [record] = [r for r in bench.batches._read_history(lambda r, _at: True) if r.get("project")]
    assert record["project"]["project_id"] == project["project_id"]


def test_the_bundle_of_a_project_holds_exactly_its_config(bench):
    project = save(bench, named(customer_config(bench, settings={"swd_clock_hz": 2_000_000})))
    document = bench.projects._load(project["project_id"])
    resource, asset = bundle_v3.identity_from_archive(
        bench.projects._archive(project["project_id"], document))
    assert resource["constraints"]["transport_clock_hz"] == 2_000_000
    assert asset["sha256"] == project["firmware"]["sha256"] == bundle_v3.sha256_hex(image())
    assert resource["fpga_package"] == project["fpga_image"]["package_id"]
    assert bundle_v3.resource_set_sha256(resource) == project["bundle"]["resource_set_sha256"]


def test_two_firmware_files_of_one_config_share_all_resources(bench):
    first = save(bench)
    other = save(bench, image_base64=base64.b64encode(image()[:-4] + b"abcd").decode())
    assert first["bundle"]["resource_set_sha256"] == other["bundle"]["resource_set_sha256"]
    assert first["project_id"] != other["project_id"]


@pytest.mark.parametrize("change, code", [
    ("document", "project_changed"), ("bundle", "project_changed"),
    ("bundle_short", "project_changed"), ("bundle_gone", "project_bundle_unreadable"),
    ("route", "project_route_changed"), ("route_gone", "project_route_unavailable"),
    ("programmer", "project_programmer_not_released"), ("deleted", "project_not_found")])
def test_a_project_whose_parts_changed_starts_nothing(bench, monkeypatch, change, code):
    project = save(bench)
    path = bench.tmp / "programming-projects" / f"{project['project_id']}.json"
    bundle = path.with_suffix(".bundle")
    route = next(p for p in bench.workflow.routes_root.glob("*.json")
                 if json.loads(p.read_text())["route_id"].startswith("z2-site2"))
    if change == "document":
        path.write_bytes(path.read_bytes().replace(b'"retry_limit":0', b'"retry_limit":5'))
    elif change == "bundle":
        shutil.copy(bench.tmp / "programming-projects" /
                    f"{save(bench, image_base64='YWJjZA==')['project_id']}.bundle", bundle)
    elif change == "bundle_short":
        bundle.write_bytes(bundle.read_bytes()[:-50])
    elif change == "bundle_gone":
        bundle.unlink()
    elif change == "route":
        data = json.loads(route.read_text())
        data["description"] = "changed"
        route.write_text(json.dumps(data))
    elif change == "route_gone":
        route.unlink()
    elif change == "programmer":
        monkeypatch.setitem(programmer_identity.TRUSTED, "openocd-engine", ({"version": "new"},))
    else:
        bench.projects.delete(project["project_id"])
        assert list(path.parent.iterdir()) == []
    refused(lambda: start(bench, project_id=project["project_id"]), code)
    assert bench.gateway.posts == [] and bench.batches._batches == {}
    listed = {p["project_id"]: p["status"] for p in bench.projects.list()["projects"]}
    assert listed.get(project["project_id"]) == {
        "document": "INVALID", "deleted": None}.get(change, "SAVED")


@pytest.mark.parametrize("extra", [
    {"icpn": ICPN}, {"operations": ["erase"]}, {"retry_limit": 1}, {"image_base64": B64},
    {"route_id": "x"}, {"profile": {}}, {"target_finalization": "RESET_RUN"},
    {"bundle_base64": B64}, {"quick": True}, {"programmer": {}}])
def test_a_start_cannot_change_what_the_project_decides(bench, extra):
    project = save(bench)
    message = refused(lambda: start(bench, project_id=project["project_id"], **extra),
                      "invalid_request", 400)
    assert next(iter(extra)) in message


def test_no_request_can_name_a_programmer(bench):
    refused(lambda: start(bench, icpn=ICPN, operations=FULL, image_base64=B64,
                          image_filename="a.bin", programmer={}), "invalid_request", 400)


def test_a_released_programmer_that_is_not_the_one_of_the_project_is_refused(bench, monkeypatch):
    project = save(bench)
    [old] = programmer_identity.TRUSTED["openocd-engine"]
    new = {**old, "version": "next", "executable_sha256": "b" * 64}
    monkeypatch.setitem(programmer_identity.TRUSTED, "openocd-engine", (new, old))
    batch = start(bench, monkeypatch, project_id=project["project_id"])
    # The fake PPU reports the first released one, which is now the new one.
    assert batch["outcome"] == "BLOCKED" and "programmer_version_mismatch" in batch["units"][0]["reason"]
    assert bench.gateway.posts == []


def test_a_project_with_a_customer_route_names_its_exact_content(bench, monkeypatch):
    source = bench.tmp / "native.json"
    document = json.loads(json.dumps(NATIVE_ROUTE)) if isinstance(NATIVE_ROUTE, dict) \
        else json.loads(Path(NATIVE_ROUTE).read_text())
    document["route_id"] = "customer.native"
    source.write_text(json.dumps(document))
    bench.workflow.customer_routes.add(source)
    config = customer_config(bench, route_id="customer.native", settings={
        "programming_pacing_us": 80, "busy_check_enable": False})
    project = save(bench, named(config))
    assert project["programmer"]["component"] == "native-programmer"
    batch = start(bench, monkeypatch, project_id=project["project_id"])
    assert batch["outcome"] == "PASS", batch
    assert batch["customer_route"]["route_sha256"] == project["route"]["route_sha256"]
    # Taken away and added again with another content: not the same Route.
    bench.workflow.customer_routes.remove("customer.native")
    refused(lambda: start(bench, project_id=project["project_id"]), "project_route_unavailable")
    document["description"] = "another"
    source.write_text(json.dumps(document))
    bench.workflow.customer_routes.add(source)
    refused(lambda: start(bench, project_id=project["project_id"]), "project_route_changed")


def test_a_pacing_that_cannot_end_in_time_saves_no_project(bench):
    source = bench.tmp / "native.json"
    document = json.loads(json.dumps(NATIVE_ROUTE)) if isinstance(NATIVE_ROUTE, dict) \
        else json.loads(Path(NATIVE_ROUTE).read_text())
    document["route_id"] = "customer.native"
    source.write_text(json.dumps(document))
    bench.workflow.customer_routes.add(source)
    config = customer_config(bench, route_id="customer.native",
                             settings={"programming_pacing_us": 1_000_000})
    refused(lambda: save(bench, named(config)), "pacing_exceeds_job_time", 422)
    assert bench.projects.list()["projects"] == []


def test_a_physical_config_without_an_image_saves_no_project(bench):
    config = customer_config(bench, fpga_package_sha256=None)
    refused(lambda: save(bench, named(config)), "fpga_image_required", 422)


@pytest.mark.parametrize("body", [
    {"name": ""}, {"name": "a\nb"}, {"config": {}}, {"config": {"official": "z2"}},
    {"image_base64": "?"}, {"image_filename": None}, {"extra": 1}])
def test_a_wrong_save_request_is_refused(bench, body):
    with pytest.raises(ProgrammingError) as caught:
        save(bench, **body)
    assert caught.value.status == 400
    assert not (bench.tmp / "programming-projects").exists()


def test_a_write_cut_off_leaves_no_project(bench, monkeypatch):
    real, written = programming_projects.write_state, []

    def cut(path, *args, **kw):
        if path.suffix == ".json":
            raise OSError("power")
        written.append(path)
        return real(path, *args, **kw)
    monkeypatch.setattr(programming_projects, "write_state", cut)
    refused(lambda: save(bench), "project_not_saved", 500)
    assert written[0].exists() and bench.projects.list()["projects"] == []
    monkeypatch.setattr(programming_projects, "write_state", real)
    project = save(bench)
    assert not written[0].exists() or written[0].stem == project["project_id"]


def test_the_number_of_projects_is_limited(bench, monkeypatch):
    monkeypatch.setattr(programming_projects, "MAX_PROJECTS", 1)
    first = save(bench)
    refused(lambda: save(bench, name="Line 2"), "project_limit", 409)
    bench.projects.delete(first["project_id"])
    save(bench, name="Line 2")


# --------------------------------------------------------------- Quick Programming

def test_quick_programming_uses_the_official_config_and_saves_no_project(bench, monkeypatch):
    batch = start(bench, monkeypatch, quick=True, icpn=ICPN, image_base64=B64,
                  image_filename="app.bin", repeat=1)
    assert batch["outcome"] == "PASS", batch
    record = batch["quick_programming"]
    assert record["fpga_image"]["fpga_package_sha256"] == OFFICIAL_SHA
    assert record["qualification"] == "OFFICIAL" and batch["operations"] == FULL
    assert record["config"]["evidence"]["configuration_id"].startswith("st-stm32f103c8t6")
    assert batch["policy"]["retry_limit"] == 0 and "project" not in batch
    assert bench.projects.list()["projects"] == []
    assert not (bench.tmp / "programming-projects").exists()
    [submitted] = bench.gateway.posts
    assert submitted is not None


def test_quick_programming_on_a_mock_ppu_uses_the_mock_config(bench, monkeypatch):
    bench.proofs["z2"] = PPU_CLASS_MOCK
    batch = start(bench, monkeypatch, quick=True, icpn=ICPN, image_base64=B64,
                  image_filename="app.bin")
    assert batch["quick_programming"]["route"]["route_id"] == "mock-site-simulated"
    assert batch["quick_programming"]["fpga_image"] is None
    assert batch["ppu_class"] == PPU_CLASS_MOCK


@pytest.mark.parametrize("extra, code", [
    ({"icpn": "STM32F407VGT6"}, "official_config_not_found"), ({"retry_limit": 1}, "invalid_request"),
    ({"operations": FULL}, "invalid_request"), ({"quick": "yes"}, "invalid_request"),
    ({"image_base64": ""}, "image_invalid")])
def test_quick_programming_refuses_anything_else(bench, extra, code):
    refused(lambda: start(bench, **{"quick": True, "icpn": ICPN, "image_base64": B64,
                                    "image_filename": "app.bin", **extra}), code)
    assert bench.gateway.posts == []


def test_a_machine_needs_the_scope_for_what_a_project_does(bench):
    project, asked = save(bench), []
    caller = SimpleNamespace(actor="machine", may_program=lambda targets, operations: (
        asked.append(list(operations)), False)[1])
    body = {"project_id": project["project_id"], "targets": [one("z2", 2)], "start_id": "0" * 32}
    refused(lambda: bench.batches.start_batch(body, caller), "machine_scope_denied", 403)
    assert asked == [FULL]


# ---------------------------------------------------------------------------- REST

def test_the_api_saves_lists_reads_and_deletes(manager, bench):  # noqa: F811
    from plasma_manager.bootstrap_server import BootstrapPlasmaManagerHandler
    call = manager[0]
    BootstrapPlasmaManagerHandler.programming_workflow = bench.workflow
    status, answer = call("GET", "/api/programming/fpga-images")
    assert status == 200 and answer["fpga_images"][0]["fpga_package_sha256"] == OFFICIAL_SHA
    status, answer = call("POST", "/api/programming/projects", {
        "name": "Line 1", "icpn": ICPN, "config": {"official": "physical"},
        "image_base64": B64, "image_filename": "app.bin"})
    assert status == 201, answer
    path = f"/api/programming/projects/{answer['project']['project_id']}"
    assert call("GET", path) == (200, answer)
    assert call("GET", "/api/programming/projects")[1]["projects"] == [answer["project"]]
    assert call("PUT", path, {})[0] == 405  # a saved Project never changes
    assert call("DELETE", path)[0] == 200 and call("GET", path)[0] == 404
    assert call("POST", "/api/programming/projects", {})[0] == 400


def test_the_preparation_of_a_project_is_the_one_every_batch_uses(bench):
    """No second path: the request of a Project prepares like any Bundle Batch."""
    project = save(bench)
    document = bench.projects._load(project["project_id"])
    request, _record = bench.projects._request(
        document, bench.projects._archive(project["project_id"], document))
    request.pop("retry_limit")
    prepared = bench.workflow._prepared_for(BatchPreparation(), {**request, "site_id": 1})
    assert prepared.resources[1] == project["bundle"]["resource_set_sha256"]


def test_the_real_ppu_code_admits_the_bundle_and_loads_exactly_its_image(bench, tmp_path):
    """Real B1/B3 and FPGA decision of the PPU; only the programming engine is faked."""
    from contextlib import nullcontext

    from .test_ppu_b3_z2_install_gate1 import b3_request, make_coordinator

    project = save(bench)
    archive = bench.projects._archive(project["project_id"],
                                      bench.projects._load(project["project_id"]))
    path = tmp_path / "project.zip"
    path.write_bytes(archive)
    ppu = make_coordinator(tmp_path / "ppu")
    ppu.execute_bundle_v3_install(b3_request(path, project["bundle"]["sha256"]))
    ppu.activate_staged_asset_set(project["bundle"]["sha256"], quiescence_lease=nullcontext)
    identity = ppu._asset_helper().read_active_resource_identity(ppu.paths.product_root)
    assert identity["resource_set_sha256"] == project["bundle"]["resource_set_sha256"]
    ppu._site_engine = lambda: SimpleNamespace(selected_identity=lambda **_: {
        "selection": "READY", "driver_abi": 5, "adapter_driver": "plasma_swd"})
    target = bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json").target

    def decide(*sites, operations=FULL):
        return ppu.plan_job_fpga({"site_ids": list(sites), "operations": operations},
                                 target=target, root_state=tmp_path / "fpga-state.json")
    chosen = decide(1, 2)
    assert (chosen["decision"], chosen["image_id"], chosen["asset_set_sha256"]) == (
        "switch", "z2-swd-opp-v1-cd216fca3509", project["bundle"]["sha256"])
    # The approved scope of this Image stays the PPU's: two Sites, no read.
    assert decide(3)["decision"] == "refuse"
    assert decide(1, operations=["read"])["code"] == "FPGA_IMAGE_NOT_QUALIFIED"
