"""Host-only: Programmer Packages, Export and Import of a Project (#2052, P5).

The Packages here are small stand-ins with their own pins; the released files are
proven where they are built (scripts/programmer-package.py --check-pin).
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import subprocess
import sys
import zipfile

import pytest
import yaml

from plasma_manager import programmer_identity, programmer_packages, programming_projects
from plasma_manager.programmer_packages import ProgrammerPackageError, ProgrammerPackages

from .test_programming_profile_editor import (  # noqa: F401 - fixtures
    catalog_db, catalog_template, manager)
from .test_programming_projects import (  # noqa: F401 - fixtures
    ICPN, ROOT, bench, customer_config, named, native_route, opened, plasmactl, refused, save, start,
    view)

FILES = {"openocd-engine": b"openocd package " * 40, "native-programmer": b"native package " * 30}


@pytest.fixture(autouse=True)
def pins(monkeypatch):
    for component, raw in FILES.items():
        monkeypatch.setitem(programmer_identity.PACKAGES, component, {
            "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)})


def b64(raw):
    return base64.b64encode(raw).decode()


def exported(bench, project):  # noqa: F811
    return base64.b64decode(bench.projects.export({"project_base64": project["file"]})["export_base64"])


def imported(bench, raw):  # noqa: F811
    return bench.projects.import_({"export_base64": b64(raw)})


def repack(raw, compression=zipfile.ZIP_STORED, **change):
    """An export made by somebody else. None: without this member."""
    with zipfile.ZipFile(io.BytesIO(raw)) as source:
        members = {name: source.read(name) for name in source.namelist()}
    members |= {{"project": "project.plasma", "package": "programmer-package.zip",
                 "route": "route.json", "extra": "extra.txt"}[key]: value for key, value in change.items()}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as target:
        for name, data in members.items():
            if data is not None:
                target.writestr(name, data)
    return buffer.getvalue()


def native_project(bench):  # noqa: F811
    native_route(bench)
    return save(bench, named(customer_config(bench, route_id="customer.native", settings={
        "programming_pacing_us": 80, "busy_check_enable": False})))


# ------------------------------------------------------------------------- the store

def test_only_the_exact_released_file_is_kept(tmp_path):
    packages = ProgrammerPackages(tmp_path / "ppus.json")
    assert {row["status"] for row in packages.list()} == {"INVALID"}
    source = tmp_path / "some.zip"
    for wrong in (b"", FILES["native-programmer"] + b"x", FILES["native-programmer"][:-1] + b"?"):
        source.write_bytes(wrong)
        with pytest.raises(ProgrammerPackageError, match="NOT_RELEASED"):
            packages.add(source)
    assert not packages.root.exists()
    source.write_bytes(FILES["native-programmer"])
    assert packages.add(source) == packages.add(source) == "native-programmer"
    [kept] = packages.root.iterdir()
    assert kept.stat().st_mode & 0o777 == 0o600
    assert [row["component"] for row in packages.list() if row["status"] == "VALID"] == ["native-programmer"]


def test_a_damaged_copy_is_never_used_and_is_repaired_by_a_new_one(tmp_path):
    packages = ProgrammerPackages(tmp_path / "ppus.json")
    packages.keep(FILES["openocd-engine"])
    [kept] = packages.root.iterdir()
    kept.write_bytes(b"x" * len(FILES["openocd-engine"]))
    with pytest.raises(ProgrammerPackageError, match="CHANGED"):
        packages.get(programmer_identity.PACKAGES["openocd-engine"])
    packages.keep(FILES["openocd-engine"])
    assert packages.get(programmer_identity.PACKAGES["openocd-engine"]) == FILES["openocd-engine"]


def test_the_host_command_manages_packages(tmp_path, capsys):
    config, source = tmp_path / "manager.yaml", tmp_path / "native.zip"
    config.write_text(yaml.safe_dump({"manager": {
        "registry_state_path": str(tmp_path / "state" / "ppus.json")}, "ppus": []}))
    source.write_bytes(FILES["native-programmer"])

    def run(action, *extra):
        code = plasmactl(["programmer-package", action, "--manager-config", str(config), *extra])
        out = capsys.readouterr()
        return code, json.loads(out.out or out.err)
    assert run("add", "--file", str(source)) == (
        0, {"ok": True, "component": "native-programmer", "action": "add"})
    assert run("list")[1]["programmer_packages"][0]["component"] == "native-programmer"
    assert run("remove", "--component", "native-programmer")[0] == 0
    code, answer = run("remove", "--component", "native-programmer")
    assert code != 0 and "PROGRAMMER_PACKAGE_NOT_FOUND" in answer["error"]


# ----------------------------------------------------------------- Export and Import

def test_an_export_brings_the_project_and_its_programmer_to_another_controller(bench):  # noqa: F811
    project = save(bench)
    refused(lambda: exported(bench, project), "programmer_package_unavailable", 409)
    bench.projects.packages.keep(FILES["openocd-engine"])
    raw = exported(bench, project)
    assert raw == exported(bench, project)
    bench.projects.packages.remove("openocd-engine")
    answer = imported(bench, raw)
    # The very same Project file, and the Package is here now.
    assert answer["project_base64"] == project["file"] and answer["project"] == view(project)
    assert bench.projects.packages.get(
        programmer_identity.PACKAGES["openocd-engine"]) == FILES["openocd-engine"]
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        assert archive.namelist() == ["project.plasma", "programmer-package.zip"]


def test_an_imported_project_runs_like_any_other(bench, monkeypatch):  # noqa: F811
    bench.projects.packages.keep(FILES["openocd-engine"])
    file = imported(bench, exported(bench, save(bench)))["project_base64"]
    assert start(bench, monkeypatch, project_base64=file)["outcome"] == "PASS"


def test_an_export_itself_is_neither_opened_nor_started(bench):  # noqa: F811
    bench.projects.packages.keep(FILES["openocd-engine"])
    project = save(bench)
    raw = b64(exported(bench, project))
    refused(lambda: opened(bench, raw), "project_is_an_export", 409)
    refused(lambda: start(bench, project_base64=raw), "project_is_an_export", 409)
    refused(lambda: bench.projects.import_({"export_base64": project["file"]}), "project_export_invalid")
    assert bench.gateway.posts == []


def test_a_customer_route_travels_but_is_never_installed(bench):  # noqa: F811
    project = native_project(bench)
    bench.projects.packages.keep(FILES["native-programmer"])
    raw = exported(bench, project)
    assert imported(bench, raw)["project"]["qualification"] == "CUSTOMER / NOT QUALIFIED"
    bench.projects.packages.remove("native-programmer")
    bench.workflow.customer_routes.remove("customer.native")
    message = refused(lambda: imported(bench, raw), "project_route_unavailable", 409)
    assert "plasmactl route add" in message
    # Refused: nothing was kept and no Route was added.
    assert not list(bench.projects.packages.root.iterdir())
    assert bench.workflow.customer_routes.list() == []
    # The administrator adds the Route of the file; the same export is good now.
    route = bench.tmp / "from-export.json"
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        route.write_bytes(archive.read("route.json"))
    bench.workflow.customer_routes.add(route)
    assert imported(bench, raw)["project"] == view(project)
    bench.workflow.customer_routes.remove("customer.native")
    native_route(bench, description="another")
    refused(lambda: imported(bench, raw), "project_route_changed", 409)


@pytest.mark.parametrize("change,code", [
    ({"package": None}, "project_export_invalid"),
    ({"project": None}, "project_export_invalid"),
    ({"extra": b"x"}, "project_export_invalid"),
    ({"package": b"unknown"}, "project_export_invalid"),
    ({"package": FILES["openocd-engine"]}, "project_export_invalid"),  # released, but another one
    ({"package": b"0" * 4096}, "project_export_invalid"),
    ({"project": b"no project"}, "project_file_invalid"),
    ({"route": None}, "project_export_invalid"),
    ({"route": b"[]"}, "project_export_invalid"),
    ({"route": b'{"route_id": "customer.native"}'}, "project_export_invalid"),
    ({"compression": zipfile.ZIP_DEFLATED}, "project_export_invalid"),
])
def test_a_changed_export_keeps_nothing(bench, change, code):  # noqa: F811
    project = native_project(bench)
    bench.projects.packages.keep(FILES["native-programmer"])
    raw = exported(bench, project)
    bench.projects.packages.remove("native-programmer")
    refused(lambda: imported(bench, repack(raw, **change)), code)
    assert not list(bench.projects.packages.root.iterdir())


def test_an_official_project_takes_no_route_file(bench):  # noqa: F811
    bench.projects.packages.keep(FILES["openocd-engine"])
    raw = repack(exported(bench, save(bench)), route=b"{}")
    refused(lambda: imported(bench, raw), "project_export_invalid", 422)


def test_a_package_belongs_to_exactly_the_programmer_of_the_project(bench, monkeypatch):  # noqa: F811
    """A Programmer that is still trusted but is no longer the first has no Package."""
    bench.projects.packages.keep(FILES["openocd-engine"])
    project = save(bench)
    raw = exported(bench, project)
    [old] = programmer_identity.TRUSTED["openocd-engine"]
    monkeypatch.setitem(programmer_identity.TRUSTED, "openocd-engine", (
        {**old, "version": "next", "executable_sha256": "b" * 64}, old))
    refused(lambda: exported(bench, project), "programmer_package_unavailable", 409)
    refused(lambda: imported(bench, raw), "programmer_package_unavailable")


def test_a_mock_project_needs_no_export(bench, monkeypatch):  # noqa: F811
    project = save(bench)
    proven = bench.projects._prove
    monkeypatch.setattr(bench.projects, "_prove", lambda *args: (
        proven(*args)[0], {**proven(*args)[1], "programmer": None}))
    refused(lambda: exported(bench, project), "project_export_not_needed")


def test_an_export_that_cannot_be_imported_is_not_made(bench, monkeypatch):  # noqa: F811
    bench.projects.packages.keep(FILES["openocd-engine"])
    monkeypatch.setattr(programmer_packages, "MAX_EXPORT_BYTES", 1000)
    refused(lambda: exported(bench, save(bench)), "project_export_too_large", 413)


def test_the_largest_export_fits_one_request():
    from plasma_manager.server import MAX_MANAGER_REQUEST_BYTES
    limit = programmer_packages.MAX_EXPORT_BYTES
    assert limit % 3 == 0 and limit // 3 * 4 + len('{"export_base64":""}') < MAX_MANAGER_REQUEST_BYTES
    assert limit > 21 * 1024 * 1024


@pytest.mark.parametrize("body", [{}, {"project_base64": "!"}, {"export_base64": "!"}, [], None])
def test_a_wrong_request_is_refused(bench, body):  # noqa: F811
    for call in (bench.projects.export, bench.projects.import_):
        with pytest.raises(programming_projects.ProgrammingError) as caught:
            call(body)
        assert caught.value.status == 400


def test_the_api_exports_and_imports(manager, bench):  # noqa: F811
    from plasma_manager.bootstrap_server import BootstrapPlasmaManagerHandler
    call, path = manager[0], "/api/programming/projects"
    BootstrapPlasmaManagerHandler.programming_workflow = bench.workflow
    bench.projects.packages.keep(FILES["openocd-engine"])
    status, answer = call("POST", path + "/export", {"project_base64": save(bench)["file"]})
    assert status == 200, answer
    status, back = call("POST", path + "/import", {"export_base64": answer["export_base64"]})
    assert status == 200 and back["project"] == answer["project"]
    assert call("GET", path + "/export")[0] == call("GET", path + "/import")[0] == 405


# --------------------------------------------------------------- the build of a Package

def test_the_builder_takes_only_the_released_program(tmp_path):
    other = tmp_path / "plasma-stm32f1"
    other.write_bytes(b"\x7fELF another")
    done = subprocess.run([sys.executable, str(ROOT / "scripts/programmer-package.py"),
                           "native-programmer", "--payload", str(other),
                           "--output", str(tmp_path / "out.zip")], capture_output=True, text=True)
    assert done.returncode != 0 and "is not the released native-programmer" in done.stderr
    assert not (tmp_path / "out.zip").exists()
