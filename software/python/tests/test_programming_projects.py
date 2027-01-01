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
    """What the user's page gets: the view of the Project and the file itself."""
    answer = bench.projects.save({"icpn": ICPN, "image_base64": B64, "image_filename": "app.bin",
                                  "config": {"official": "physical"} if config is None else config,
                                  **extra})
    return {**answer["project"], "file": answer["project_base64"]}


def view(project):
    return {key: value for key, value in project.items() if key != "file"}


def opened(bench, file):
    return bench.projects.open({"project_base64": file})["project"]


def forge(file, change=None, *, archive=None, raw=None):
    """A Project file made by somebody else, complete and consistent in itself."""
    document, bundle = programming_projects.read_project(base64.b64decode(file))
    if archive is not None:
        bundle = archive(bundle)
        document["bundle_sha256"] = bundle_v3.sha256_hex(bundle)
    if change is not None:
        change(document)
    data = programming_projects.write_project(document, bundle)
    return base64.b64encode(raw(data) if raw else data).decode()


def native_route(bench, **change):
    source = bench.tmp / "native.json"
    document = json.loads(json.dumps(NATIVE_ROUTE)) if isinstance(NATIVE_ROUTE, dict) \
        else json.loads(Path(NATIVE_ROUTE).read_text())
    source.write_text(json.dumps({**document, "route_id": "customer.native", **change}))
    bench.workflow.customer_routes.add(source)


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
                               "target_finalization": "NO_RESET", "retry_limit": 0,
                               "job_timeout_s": 180}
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

def test_a_project_file_needs_nothing_that_the_controller_kept(bench, monkeypatch):
    config = customer_config(bench, settings={"swd_clock_hz": 2_000_000})
    before = {path for path in bench.tmp.rglob("*")}
    project = save(bench, named(config))
    assert {path for path in bench.tmp.rglob("*")} == before  # nothing is kept here
    assert project["qualification"] == "CUSTOMER / NOT QUALIFIED"
    assert project["job"] == config["job"] and project["config"]["revision"] == 1
    assert project["fpga_image"]["fpga_package_sha256"] == OFFICIAL_SHA
    assert project["programmer"] == {"component": "openocd-engine",
                                     **programmer_identity.TRUSTED["openocd-engine"][0]}
    assert len(base64.b64decode(project["file"])) < 300_000
    # The Config changes and goes; the Project does not.
    bench.workflow.profiles.update(config["profile_id"], {
        "display_name": "Other", "base_route_id": config["base_route_id"],
        "profile": config["profile"], "revision": 1})
    bench.workflow.profiles.delete(config["profile_id"], 2)
    assert opened(bench, project["file"]) == view(project)
    batch = start(bench, monkeypatch, project_base64=project["file"],
                  project_filename="Line 1.plasma")
    assert batch["outcome"] == "PASS", batch
    assert batch["project"]["project_id"] == project["project_id"]
    assert batch["project"]["filename"] == "Line 1.plasma"
    assert batch["policy"]["retry_limit"] == 2
    assert batch["profile"]["snapshot"]["provider"]["settings"]["swd_clock_hz"] == 2_000_000
    [record] = [r for r in bench.batches._read_history(lambda r, _at: True) if r.get("project")]
    assert record["project"] == {"project_id": project["project_id"], "filename": "Line 1.plasma",
                                 "qualification": "CUSTOMER / NOT QUALIFIED"}


def test_the_same_config_and_firmware_are_the_same_file(bench):
    assert save(bench) == save(bench)


def test_the_file_is_the_bundle_and_one_document(bench):
    """No second wrapper: a ZIP with the members of the Bundle v3 and project.json."""
    project = save(bench)
    _document, archive = programming_projects.read_project(base64.b64decode(project["file"]))
    with (zipfile.ZipFile(io.BytesIO(base64.b64decode(project["file"]))) as file,
          zipfile.ZipFile(io.BytesIO(archive)) as bundle):
        assert set(file.namelist()) == {"project.json", *bundle.namelist()}
        assert all(file.read(name) == bundle.read(name) for name in bundle.namelist())


def test_another_controller_without_the_config_and_the_image_opens_it(bench, monkeypatch):
    """The file holds both; the official Image of this release is not asked for."""
    project = save(bench, named(customer_config(bench)))
    monkeypatch.setattr(bench.projects.images, "get", lambda _sha: pytest.fail("asked"))
    monkeypatch.setattr(bench.workflow.profiles, "_repo", lambda: pytest.fail("asked"))
    assert opened(bench, project["file"]) == view(project)


def test_a_new_firmware_keeps_the_frozen_config(bench):
    config = customer_config(bench, settings={"swd_clock_hz": 2_000_000})
    first = save(bench, named(config))
    bench.workflow.profiles.delete(config["profile_id"], 1)
    new = base64.b64encode(image()[:-4] + b"abcd").decode()
    second = save(bench, {"project_base64": first["file"]}, image_base64=new)
    assert second["programming_image"]["sha256"] != first["programming_image"]["sha256"]
    for key in ("config", "job", "route", "profile", "fpga_image", "programmer"):
        assert second[key] == first[key], key
    refused(lambda: save(bench, {"project_base64": first["file"]}, icpn="STM32F103CBT6"),
            "project_ic_mismatch", 422)


def test_the_bundle_of_a_project_holds_exactly_its_config(bench):
    project = save(bench, named(customer_config(bench, settings={"swd_clock_hz": 2_000_000})))
    resource, asset = bundle_v3.identity_from_archive(
        programming_projects.read_project(base64.b64decode(project["file"]))[1])
    assert resource["constraints"]["transport_clock_hz"] == 2_000_000
    assert asset["sha256"] == project["programming_image"]["sha256"] == bundle_v3.sha256_hex(image())
    assert resource["fpga_package"] == project["fpga_image"]["package_id"]
    assert bundle_v3.resource_set_sha256(resource) == project["bundle"]["resource_set_sha256"]


def test_two_firmware_files_of_one_config_share_all_resources(bench):
    first = save(bench)
    other = save(bench, image_base64=base64.b64encode(image()[:-4] + b"abcd").decode())
    assert first["bundle"]["resource_set_sha256"] == other["bundle"]["resource_set_sha256"]
    assert first["project_id"] != other["project_id"]


def other_image(_archive=None):
    """A Bundle of the same Route with another FPGA Image that is valid in itself."""
    route = bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json")
    return custom_fpga_bundle(route, image())[0].archive


@pytest.mark.parametrize("change, code", [
    ("cut", "project_file_invalid"), ("byte", "project_file_invalid"),
    ("no_zip", "project_file_invalid"), ("bundle_only", "project_file_invalid"),
    ("extra_member", "project_changed"), ("extra_key", "project_file_invalid"),
    ("schema", "project_schema_unsupported"), ("bundle", "project_changed"),
    ("too_large", "project_too_large"), ("expands", "project_file_invalid"),
    ("retry", "config_job_invalid"), ("operation", "config_job_invalid"),
    ("job", "project_changed"), ("completion", "config_job_invalid"),
    ("icpn", "project_ic_mismatch"), ("no_route", "project_file_invalid"),
    ("fpga_named", "project_changed"), ("fpga_none", "project_changed"),
    ("fpga_other", "project_changed"), ("programmer_none", "project_programmer_not_released"),
    ("programmer_other", "project_programmer_not_released"),
    ("profile_name", "project_file_invalid"), ("profile_changed", "profile_invalid"),
    ("profile_other", "bundle_resource_not_qualified"),
    ("route", "project_route_changed"), ("route_gone", "project_route_unavailable"),
    ("released", "project_programmer_not_released")])
def test_a_file_that_is_changed_or_does_not_fit_here_starts_nothing(
        bench, monkeypatch, change, code):
    project = save(bench, named(customer_config(bench)))
    file, route = project["file"], next(
        p for p in bench.workflow.routes_root.glob("*.json")
        if json.loads(p.read_text())["route_id"].startswith("z2-site2"))

    def members(raw, **add):
        with zipfile.ZipFile(io.BytesIO(raw)) as source:
            return bundle_v3.canonical_zip({**{n: source.read(n) for n in source.namelist()}, **add})

    def profile_other(document):
        other = json.loads(json.dumps(document["profile"]["snapshot"]))
        other["provider"]["settings"]["swd_clock_hz"] = 1_000_000
        document["profile"].update(snapshot=other,
                                   snapshot_sha256=profile_v2.parse_profile_v2(other).sha256)
    edit = {
        "extra_key": lambda d: d.update(qualification="OFFICIAL"),
        "schema": lambda d: d.update(schema="plasma.opf.project.v2"),
        "bundle": lambda d: d.update(bundle_sha256="0" * 64),
        "retry": lambda d: d["job"].update(retry_limit=6),
        "operation": lambda d: d["job"].update(operations=["read"]),
        "job": lambda d: d.update(job=None),
        "completion": lambda d: d["job"].update(target_finalization="FAST"),
        "icpn": lambda d: d.update(icpn="STM32F103CBT6"),
        "no_route": lambda d: d.update(route=[]),
        "fpga_named": lambda d: d["job"].update(fpga_package_sha256="0" * 64),
        "fpga_none": lambda d: d["job"].update(fpga_package_sha256=None),
        "programmer_none": lambda d: d.update(programmer=None),
        "programmer_other": lambda d: d["programmer"].update(executable_sha256="0" * 64),
        "profile_name": lambda d: d["profile"].update(display_name="a\nb"),
        "profile_changed": lambda d: d["profile"]["snapshot"]["provider"]["settings"].update(
            swd_clock_hz=1_000_000),
        "profile_other": profile_other}
    if change in edit:
        file = forge(file, edit[change])
    elif change == "fpga_other":
        file = forge(file, archive=other_image)
    elif change in ("route", "route_gone"):
        document = json.loads(route.read_text())
        route.unlink()
        if change == "route":
            route.write_text(json.dumps({**document, "description": "changed"}))
    elif change == "released":
        monkeypatch.setitem(programmer_identity.TRUSTED, "openocd-engine", ({"version": "new"},))
    elif change == "too_large":
        monkeypatch.setattr(programming_projects, "MAX_PROJECT_BYTES", 1000)
    else:
        file = forge(file, raw={
            "cut": lambda raw: raw[:-50], "no_zip": lambda raw: b"project",
            "byte": lambda raw: raw[:5000] + bytes([raw[5000] ^ 1]) + raw[5001:],
            "bundle_only": lambda _raw: programming_projects.read_project(
                base64.b64decode(project["file"]))[1],
            "extra_member": lambda raw: members(raw, **{"extra.bin": b"x"}),
            "expands": lambda raw: zipped(raw, "zeros.bin", bytes(25 * 1024 * 1024))}[change])
    refused(lambda: opened(bench, file), code)
    refused(lambda: start(bench, project_base64=file), code)
    assert bench.gateway.posts == [] and bench.batches._batches == {}


def zipped(raw, name, data):
    buffer = io.BytesIO(raw)
    with zipfile.ZipFile(buffer, "a", zipfile.ZIP_DEFLATED) as target:
        target.writestr(name, data)
    assert len(buffer.getvalue()) < 1024 * 1024
    return buffer.getvalue()


def test_a_file_never_decides_that_it_is_official(bench):
    official = save(bench)
    assert official["qualification"] == "OFFICIAL" and official["config"]["evidence"]
    changed = opened(bench, forge(official["file"], lambda d: d["job"].update(retry_limit=1)))
    assert changed["qualification"] == "CUSTOMER / NOT QUALIFIED"
    assert changed["config"]["evidence"] is None
    # A later release with another Official Config: the old Project is not official there.
    path = next((bench.workflow.routes_root / "official").glob("z2-*.json"))
    document = json.loads(path.read_text())
    document["job"]["retry_limit"] = 3
    path.write_text(json.dumps(document))
    assert opened(bench, official["file"])["qualification"] == "CUSTOMER / NOT QUALIFIED"


def test_a_project_with_another_image_is_shown_as_what_it_is(bench):
    """Valid, but unknown to this Controller: never official. The PPU admits it or not."""
    sha = fpga_images.read(other_image(), "x").sha256
    file = forge(save(bench)["file"], lambda d: d["job"].update(fpga_package_sha256=sha),
                 archive=other_image)
    project = opened(bench, file)
    assert project["fpga_image"]["origin"] == "project"
    assert project["fpga_image"]["fpga_package_sha256"] == sha != OFFICIAL_SHA
    assert project["qualification"] == "CUSTOMER / NOT QUALIFIED"


def test_a_running_batch_needs_neither_the_file_nor_the_page(bench, monkeypatch):
    """The Batch holds what it read at its start; the same file cannot change it."""
    project = save(bench)
    seen = []
    real = programming_projects.read_project
    monkeypatch.setattr(programming_projects, "read_project", lambda raw: (seen.append(1), real(raw))[1])
    batch = start(bench, monkeypatch, project_base64=project["file"], repeat=3,
                  replace_ic_before_next_cycle=False)
    assert batch["outcome"] == "PASS" and len(bench.gateway.posts) == 3
    assert seen == [1]


@pytest.mark.parametrize("extra", [
    {"icpn": ICPN}, {"operations": ["erase"]}, {"retry_limit": 1}, {"image_base64": B64},
    {"route_id": "x"}, {"profile": {}}, {"target_finalization": "RESET_RUN"},
    {"bundle_base64": B64}, {"quick": True}, {"programmer": {}}])
def test_a_start_cannot_change_what_the_project_decides(bench, extra):
    project = save(bench)
    message = refused(lambda: start(bench, project_base64=project["file"], **extra),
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
    batch = start(bench, monkeypatch, project_base64=project["file"])
    # The fake PPU reports the first released one, which is now the new one.
    assert batch["outcome"] == "BLOCKED" and "programmer_version_mismatch" in batch["units"][0]["reason"]
    assert bench.gateway.posts == []


def test_a_project_with_a_customer_route_names_its_exact_content(bench, monkeypatch):
    native_route(bench)
    config = customer_config(bench, route_id="customer.native", settings={
        "programming_pacing_us": 80, "busy_check_enable": False})
    project = save(bench, named(config))
    assert project["programmer"]["component"] == "native-programmer"
    # What a page shows is what runs, taken from the frozen Profile.
    shown = project["effective_programming"]
    assert shown["pacing_us"] == 80 and shown["busy_check"] is False
    batch = start(bench, monkeypatch, project_base64=project["file"])
    assert batch["outcome"] == "PASS", batch
    assert batch["customer_route"]["route_sha256"] == project["route"]["route_sha256"]
    # Taken away and added again with another content: not the same Route.
    bench.workflow.customer_routes.remove("customer.native")
    refused(lambda: opened(bench, project["file"]), "project_route_unavailable")
    native_route(bench, description="another")
    refused(lambda: opened(bench, project["file"]), "project_route_changed")


def test_a_pacing_that_cannot_end_in_time_makes_no_project(bench):
    native_route(bench)
    config = customer_config(bench, route_id="customer.native",
                             settings={"programming_pacing_us": 1_000_000})
    refused(lambda: save(bench, named(config)), "pacing_exceeds_job_time", 422)


# ------------------------------------------------------- Job Timeout (#2052, V1.9 13)

def sent_timeouts(bench):
    return {post["timeout_s"] for job in bench.gateway.jobs.values() for post in job.posts}


@pytest.mark.parametrize("seconds", [None, 10, 300])
def test_the_job_timeout_goes_from_the_config_to_every_job(bench, monkeypatch, seconds):
    config = customer_config(bench, **({} if seconds is None else {"job_timeout_s": seconds}))
    assert config["job"]["job_timeout_s"] == (seconds or 180)
    project = save(bench, named(config))
    assert project["job"]["job_timeout_s"] == (seconds or 180)
    batch = start(bench, monkeypatch, project_base64=project["file"])
    assert batch["outcome"] == "PASS" and batch["job_timeout_s"] == (seconds or 180), batch
    assert sent_timeouts(bench) == {float(seconds or 180)}


def test_an_older_project_has_the_default_time_and_keeps_its_identity(bench, monkeypatch):
    project = save(bench)
    old = forge(project["file"], lambda document: document["job"].pop("job_timeout_s"))
    seen = opened(bench, old)
    assert seen["job"] == project["job"] and seen["job"]["job_timeout_s"] == 180
    assert seen["bundle"] == project["bundle"] and seen["qualification"] == "OFFICIAL"
    assert start(bench, monkeypatch, project_base64=old)["outcome"] == "PASS"
    assert sent_timeouts(bench) == {180.0}


@pytest.mark.parametrize("seconds", [9, 301, 180.0, "180", True, None])
def test_a_wrong_job_timeout_is_refused_everywhere(bench, seconds):
    refused(lambda: customer_config(bench, job_timeout_s=seconds), "job_timeout_invalid", 422)
    forged = forge(save(bench)["file"], lambda document: document["job"].update(
        job_timeout_s=seconds))
    refused(lambda: opened(bench, forged), "job_timeout_invalid", 422)
    with pytest.raises(ProgrammingError) as caught:
        bench.batches.start_batch({
            "icpn": ICPN, "operations": FULL, "image_base64": B64, "image_filename": "app.bin",
            "targets": [one("z2", 2)], "job_timeout_s": seconds,
            "start_id": bench.workflow.issue_batch_start({"kind": "batch"})["start"]["start_id"]})
    assert caught.value.code == "job_timeout_invalid" and not bench.gateway.jobs


def test_a_project_start_cannot_change_the_job_timeout(bench):
    refused(lambda: start(bench, project_base64=save(bench)["file"], job_timeout_s=300),
            "invalid_request", 400)


def test_a_project_of_another_programmer_is_never_changed_silently(bench):
    """It stays as it is, and the answer says what the user has to do."""
    native_route(bench)
    config = customer_config(bench, route_id="customer.native")
    old = forge(save(bench, named(config))["file"], lambda document: document["programmer"].update(
        executable_sha256="d08358f05b40146f599a7ca1a73afce248330945336db8e876260d5141b61a81"))
    for call in (lambda: opened(bench, old), lambda: start(bench, project_base64=old),
                 lambda: save(bench, {"project_base64": old})):
        message = refused(call, "project_programmer_not_released", 409)
        assert "save a new Project" in message and "it was not changed" in message


def test_a_physical_config_without_an_image_saves_no_project(bench):
    config = customer_config(bench, fpga_package_sha256=None)
    refused(lambda: save(bench, named(config)), "fpga_image_required", 422)


@pytest.mark.parametrize("body", [
    {"name": "x"}, {"config": {}}, {"config": {"project_base64": "?"}}, {"config": {"official": "z2"}},
    {"image_base64": "?"}, {"image_filename": None}, {"extra": 1}])
def test_a_wrong_save_request_is_refused(bench, body):
    with pytest.raises(ProgrammingError) as caught:
        save(bench, **body)
    assert caught.value.status == 400


@pytest.mark.parametrize("name", ["", "a\nb", 1, "x" * 129])
def test_a_wrong_file_name_is_refused(bench, name):
    refused(lambda: start(bench, project_base64=save(bench)["file"], project_filename=name),
            "invalid_request", 400)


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
    [entry] = [r for r in bench.batches._read_history(lambda r, _at: True)
               if r.get("quick_programming")]
    assert entry["quick_programming"] == {"qualification": "OFFICIAL"}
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
    body = {"project_base64": project["file"], "targets": [one("z2", 2)], "start_id": "0" * 32}
    refused(lambda: bench.batches.start_batch(body, caller), "machine_scope_denied", 403)
    assert asked == [FULL]


# ---------------------------------------------------------------------------- REST

def test_the_api_makes_and_opens_a_file_and_keeps_none(manager, bench):  # noqa: F811
    from plasma_manager.bootstrap_server import BootstrapPlasmaManagerHandler
    call, path = manager[0], "/api/programming/projects"
    BootstrapPlasmaManagerHandler.programming_workflow = bench.workflow
    status, answer = call("GET", "/api/programming/fpga-images")
    assert status == 200 and answer["fpga_images"][0]["fpga_package_sha256"] == OFFICIAL_SHA
    status, answer = call("POST", path, {
        "icpn": ICPN, "config": {"official": "physical"},
        "image_base64": B64, "image_filename": "app.bin"})
    assert status == 200, answer
    status, again = call("POST", path + "/open", {"project_base64": answer["project_base64"]})
    assert status == 200 and again["project"] == answer["project"]
    assert call("GET", path)[0] == call("DELETE", path, None)[0] == call("GET", path + "/open")[0] == 405
    assert call("GET", f"{path}/{answer['project']['project_id']}")[0] == 404
    assert call("POST", path, {})[0] == call("POST", path + "/open", {})[0] == 400


def test_the_preparation_of_a_project_is_the_one_every_batch_uses(bench):
    """No second path: the request of a Project prepares like any Bundle Batch."""
    project = save(bench)
    request, _view = bench.projects._prove(
        *programming_projects.read_project(base64.b64decode(project["file"])))
    request.pop("retry_limit")
    prepared = bench.workflow._prepared_for(BatchPreparation(), {**request, "site_id": 1})
    assert prepared.resources[1] == project["bundle"]["resource_set_sha256"]


def test_the_real_ppu_code_admits_the_bundle_and_loads_exactly_its_image(bench, tmp_path):
    """Real B1/B3 and FPGA decision of the PPU; only the programming engine is faked."""
    from contextlib import nullcontext

    from .test_ppu_b3_z2_install_gate1 import b3_request, make_coordinator

    project = save(bench)
    _document, archive = programming_projects.read_project(base64.b64decode(project["file"]))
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
