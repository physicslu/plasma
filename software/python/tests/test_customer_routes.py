"""Host-only: customer Programming Routes (#2012, phase A).

Real ``BundleProgrammingWorkflow`` + ``ProgrammingBatchCoordinator``; only the
PPUs are fakes. Nothing here is a device result.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest
import yaml

from plasma_manager import production_log
from plasma_manager.bootstrap import PPU_CLASS_MOCK, PPU_CLASS_PHYSICAL, PPU_CLASS_UNKNOWN
from plasma_manager.customer_routes import CustomerRouteError, CustomerRoutes
from plasma_manager.programming import BatchPreparation, ProgrammingError
from plasma_manager.programming_profiles import ProgrammingProfileService
from plasma_opf import bundle_v3, profile_v2

from .event_log_fixture import lines
from .test_bundle_programming_workflow import (
    ICPN, ROUTES, custom_fpga_bundle, image, register_resource)
from .test_programming_batch_targets import one, rig, with_start
from .test_programming_profile_editor import catalog_db, catalog_template  # noqa: F401 - fixtures

# The CLI is not a package of the Controller test environment.
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "utilities/plasmactl/src"))
from plasma_cli.main import main as plasmactl  # noqa: E402

CUSTOMER_IC, OWN = "ACME-F103-64K", "customer.acme-f103"
MOCK_TARGET = {"platform": "mock", "board": "mock-site", "fpga_part": "none"}
REAL_TARGET = json.loads(
    (ROUTES / "z2-site2-stm32f103c8t6-operations.json").read_text())["target"]


def document(route_id=OWN, icpn=CUSTOMER_IC, target=MOCK_TARGET):
    data = json.loads((ROUTES / "z2-site2-stm32f103c8t6-operations.json").read_text())
    data.update(route_id=route_id, target=target)
    data["profile"]["id"] = "acme-profile"
    data["profile"]["capabilities"]["target"] = icpn
    data["profile"]["flash_profile"]["icpn"] = icpn
    return data


def add(workflow, tmp_path, **kw):
    source = tmp_path / "source.json"
    source.write_text(json.dumps(document(**kw)))
    return workflow.customer_routes.add(source)


def bench(tmp_path, classes=PPU_CLASS_MOCK, aliases=("z2",), **kw):
    """Fake PPUs of this class, and an official Mock Route for ``ICPN``."""
    batches, workflow, gateways, coordinators = rig(tmp_path, aliases=aliases, **kw)
    proofs = classes if isinstance(classes, dict) else dict.fromkeys(aliases, classes)
    workflow.coordinator.credentials = SimpleNamespace(
        ppu_class=lambda alias: proofs.get(alias, PPU_CLASS_UNKNOWN))
    official = document("mock-official", ICPN)
    official["profile"]["id"] = "official-profile"
    (workflow.routes_root / "mock-official.json").write_text(json.dumps(official))
    return batches, workflow, gateways, coordinators, proofs


def test_the_real_launcher_manages_routes_without_the_opf_library_on_the_path(tmp_path):
    """#2029: a Controller host gives the launcher a plain python3."""
    root = Path(__file__).resolve().parents[3]
    tools = tmp_path / "bin"
    tools.mkdir()
    python = tools / "python3"
    # -S: no installed package, as CI installs plasma_opf itself; only YAML stays.
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" -S "$@"\n')
    python.chmod(0o755)
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "yaml").symlink_to(Path(yaml.__file__).parent)
    env = {"PATH": f"{tools}:/usr/bin:/bin", "HOME": str(tmp_path),
           "PYTHONPATH": str(tmp_path / "lib")}

    def run(*command):
        return subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True,
                              timeout=60, check=False)
    probe = run(str(python), "-c", "import plasma_opf")
    assert "No module named 'plasma_opf'" in probe.stderr, "this environment proves nothing"
    config = tmp_path / "manager.yaml"
    config.write_text(yaml.safe_dump({"manager": {
        "registry_state_path": str(tmp_path / "state" / "ppus.json")}, "ppus": []}))
    source = tmp_path / "route.json"
    source.write_text(json.dumps(document()))

    def route(launcher, action, *extra):
        done = run(str(launcher), "route", action, "--manager-config", str(config), *extra)
        return done.returncode, json.loads(done.stdout or done.stderr)
    launcher = root / "scripts" / "plasmactl"
    assert route(launcher, "add", "--file", str(source))[0] == 0
    code, listed = route(launcher, "list")
    assert code == 0 and OWN in json.dumps(listed["routes"])
    assert route(launcher, "remove", "--route-id", OWN)[0] == 0
    code, listed = route(launcher, "list")
    assert code == 0 and OWN not in json.dumps(listed["routes"])

    # A checkout without the library: the error names it, not plasma_manager.
    broken = tmp_path / "checkout"
    (broken / "scripts").mkdir(parents=True)
    shutil.copy(launcher, broken / "scripts")
    for part in ("utilities/plasmactl", "controller/manager/src"):
        (broken / part).parent.mkdir(parents=True, exist_ok=True)
        (broken / part).symlink_to(root / part)
    code, refused = route(broken / "scripts" / "plasmactl", "list")
    assert code != 0 and "plasma_opf" in refused["error"], refused


def reports(gateways, workflow, route_id=None, icpn=CUSTOMER_IC, target=MOCK_TARGET):
    """The fake PPUs hold the Resources of this Route."""
    route = (bundle_v3.parse_route(document(route_id, icpn, target)) if route_id else
             bundle_v3.load_route(workflow.routes_root / "mock-official.json"))
    sha = register_resource(route)
    for gateway in gateways.values():
        gateway.resource_for = lambda _active: sha
    return sha


def run(batches, workflow, targets=None, **extra):
    accepted = batches.start_batch(with_start(workflow, targets or [one("z2", 2)], **extra))["batch"]
    return batches.status_batch(accepted["batch_id"])["batch"]


def refused(batches, workflow, gateways, targets=None, **extra):
    """Refused before any PPU, and the start stays usable."""
    request = with_start(workflow, targets or [one("z2", 2)], **extra)
    with pytest.raises(ProgrammingError) as caught:
        batches.start_batch(request)
    assert batches._batches == {}
    assert all(not g.posts and not g.reservation_calls for g in gateways.values())
    workflow.require_batch_start(request["start_id"], None)
    return caught.value.status, caught.value.code, caught.value.message


# ------------------------------------------------------------------- it works

@pytest.mark.parametrize("content", ["image", "bundle"])
def test_a_customer_ic_is_programmed_and_its_provenance_is_kept(tmp_path, content):
    batches, workflow, gateways, *_ = bench(tmp_path)
    add(workflow, tmp_path)
    sha = reports(gateways, workflow, OWN)
    extra = {"icpn": CUSTOMER_IC, "route_id": OWN}
    request = with_start(workflow, [one("z2", 2, 3)], **extra)
    if content == "bundle":
        del request["image_base64"], request["image_filename"]
        built = bundle_v3.build_image_bundle(
            bundle_v3.parse_route(document()), image(), image_filename="app.bin",
            asset_package_id="acme-app", bundle_name="acme-app")
        request["bundle_base64"] = base64.b64encode(built.archive).decode()
    batch = batches.status_batch(batches.start_batch(request)["batch"]["batch_id"])["batch"]
    assert batch["outcome"] == "PASS", json.dumps(batch)[:2000]
    assert {post["job_binding"]["icpn"] for post in gateways["z2"].posts} == {CUSTOMER_IC}
    kept = batch["customer_route"]
    assert (kept["route_id"], kept["qualification"], kept["document"], kept["resource_set_sha256"],
            kept["fpga_package"]) == (OWN, "CUSTOMER / NOT QUALIFIED", document(), sha, None)
    assert len(kept["bundle_sha256"]) == len(kept["route_sha256"]) == 64
    if content == "bundle":
        assert kept["bundle_sha256"] == built.archive_sha256
    # Removing the Route changes no record; the permanent record names it.
    workflow.customer_routes.remove(OWN)
    workflow.flush_log()
    logged = [production_log.kept_data(line["event"], line["data"]) for line in lines(tmp_path)]
    assert [k["batch"]["customer_route"] for k in logged if "batch" in k] == [kept]
    cycles = [k["record"]["customer_route"] for k in logged if (k.get("record") or {}).get("type") == "cycle"]
    assert cycles == [{key: kept[key] for key in ("route_id", "route_sha256", "qualification")}] * 2


def test_the_record_names_the_fpga_image_of_the_bundle(tmp_path):
    batches, workflow, _g, *_ = bench(tmp_path, spawn_batch=lambda _target: None)
    add(workflow, tmp_path)
    built, members, _ = custom_fpga_bundle(bundle_v3.parse_route(document()), image())
    request = with_start(workflow, [one("z2", 2)], icpn=CUSTOMER_IC, route_id=OWN,
                         bundle_base64=base64.b64encode(built.archive).decode())
    del request["image_base64"], request["image_filename"]
    kept = batches.start_batch(request)["batch"]["customer_route"]
    assert kept["bundle_sha256"] == built.archive_sha256
    assert {file["path"]: file["sha256"] for file in kept["fpga_package"]["files"]} == {
        path: bundle_v3.sha256_hex(raw) for path, raw in members.items()}


def test_an_official_ic_keeps_its_official_route_unless_another_is_named(tmp_path):
    batches, workflow, gateways, *_ = bench(tmp_path)
    official = reports(gateways, workflow)
    before = run(batches, workflow)
    add(workflow, tmp_path, icpn=ICPN)
    after = run(batches, workflow)
    named = run(batches, workflow, route_id="mock-official")
    for batch in (before, after, named):
        assert batch["outcome"] == "PASS" and "customer_route" not in batch
    assert {post["job_binding"]["resource_set_sha256"] for post in gateways["z2"].posts} == {official}
    own = reports(gateways, workflow, OWN, ICPN)
    batch = run(batches, workflow, route_id=OWN)
    assert batch["outcome"] == "PASS" and batch["icpn"] == ICPN
    assert batch["customer_route"]["route_id"] == OWN
    assert gateways["z2"].posts[-1]["job_binding"]["resource_set_sha256"] == own != official


@pytest.mark.parametrize("ppu_class,target", [(PPU_CLASS_MOCK, MOCK_TARGET), (PPU_CLASS_PHYSICAL, REAL_TARGET)])
def test_a_batch_runs_only_the_route_content_that_was_confirmed(tmp_path, ppu_class, target):
    batches, workflow, gateways, *_ = bench(tmp_path, ppu_class)
    add(workflow, tmp_path, target=target)
    reports(gateways, workflow, OWN, target=target)
    shown = {entry["route_id"]: entry for entry in workflow.list_routes("z2")["customer_routes"]}
    confirmed = {"icpn": CUSTOMER_IC, "route_id": OWN, "route_sha256": shown[OWN]["route_sha256"]}
    batch = run(batches, workflow, **confirmed)
    assert batch["outcome"] == "PASS"
    assert batch["customer_route"]["route_sha256"] == confirmed["route_sha256"]
    # The file is replaced between the confirmation and the start.
    workflow.customer_routes.remove(OWN)
    source = tmp_path / "source.json"
    source.write_text(json.dumps({**document(target=target), "description": "changed"}))
    workflow.customer_routes.add(source)
    activated = []
    workflow._activate_bundle = lambda *a, **k: activated.append(a)
    _fresh((batches, workflow, gateways))
    for stated in (confirmed["route_sha256"], "", None, 5, confirmed["route_sha256"].upper()):
        assert refused(batches, workflow, gateways, **{**confirmed, "route_sha256": stated})[:2] == (
            409, "customer_route_changed")
    assert activated == []


@pytest.mark.parametrize("extra", [{}, {"route_id": "mock-official"}])
def test_a_route_hash_without_a_customer_route_is_refused(tmp_path, extra):
    batches, workflow, gateways, *_ = bench(tmp_path)
    assert refused(batches, workflow, gateways, route_sha256="a" * 64, **extra)[:2] == (
        400, "invalid_request")


def test_a_running_batch_keeps_the_route_it_started_with(tmp_path):
    deferred = []
    batches, workflow, gateways, *_ = bench(tmp_path, spawn_batch=deferred.append)
    add(workflow, tmp_path)
    reports(gateways, workflow, OWN)
    accepted = batches.start_batch(with_start(
        workflow, [one("z2", 2)], icpn=CUSTOMER_IC, route_id=OWN, repeat=2,
        replace_ic_before_next_cycle=False))["batch"]
    workflow.customer_routes.remove(OWN)
    # An official Route file changes too, so the Batch prepares again.
    path = workflow.routes_root / "mock-official.json"
    path.write_text(path.read_text() + "\n")
    deferred.pop()()
    batch = batches.status_batch(accepted["batch_id"])["batch"]
    assert batch["outcome"] == "PASS" and len(gateways["z2"].posts) == 2


# ------------------------------------------- only on a PPU proven to be of its class

SERVED = {(PPU_CLASS_MOCK, "mock"), (PPU_CLASS_PHYSICAL, "real")}
CLASSES = [PPU_CLASS_MOCK, PPU_CLASS_PHYSICAL, PPU_CLASS_UNKNOWN]


@pytest.mark.parametrize("ppu_class", CLASSES)
@pytest.mark.parametrize("kind", ["mock", "real"])
@pytest.mark.parametrize("operation", ["program", "erase", "read"])
def test_a_customer_route_runs_only_on_a_ppu_proven_to_be_of_its_class(
        tmp_path, ppu_class, kind, operation):
    batches, workflow, gateways, *_ = bench(tmp_path, ppu_class)
    target = {"mock": MOCK_TARGET, "real": REAL_TARGET}[kind]
    add(workflow, tmp_path, target=target)
    reports(gateways, workflow, OWN, target=target)
    request = with_start(workflow, [one("z2", 2)], icpn=CUSTOMER_IC, route_id=OWN)
    if operation != "program":
        for key in ("image_base64", "image_filename", "operations"):
            del request[key]
        request.update(address=0x08000000, length=1024,
                       **({"operation": "read"} if operation == "read" else {"operations": ["erase"]}))
    if (ppu_class, kind) in SERVED:
        batch = batches.status_batch(batches.start_batch(request)["batch"]["batch_id"])["batch"]
        assert batch["customer_route"]["qualification"] == "CUSTOMER / NOT QUALIFIED"
        assert {post["job_binding"]["icpn"] for post in gateways["z2"].posts} == {CUSTOMER_IC}
        if operation == "program":
            assert batch["outcome"] == "PASS", json.dumps(batch)[:2000]
        return
    with pytest.raises(ProgrammingError) as caught:
        batches.start_batch(request)
    assert (caught.value.status, caught.value.code) == (403, "customer_route_ppu_class")
    assert batches._batches == {} and gateways["z2"].posts == []
    assert gateways["z2"].reservation_calls == []


@pytest.mark.parametrize("ppu_class", CLASSES)
def test_a_console_is_offered_the_customer_routes_of_the_class_of_its_ppu(tmp_path, ppu_class):
    _b, workflow, *_ = bench(tmp_path, ppu_class)
    before = workflow.list_routes("z2")
    add(workflow, tmp_path)
    add(workflow, tmp_path, route_id="customer.real", target=REAL_TARGET)
    (workflow.customer_routes.root / "customer.bad.json").write_text("{")
    answer = workflow.list_routes("z2")
    offered = answer.pop("customer_routes", None)
    assert answer["routes"] == before["routes"]                # the official ones never change
    if ppu_class == PPU_CLASS_UNKNOWN:
        assert offered is None
        return
    route_id, target = ((OWN, MOCK_TARGET) if ppu_class == PPU_CLASS_MOCK
                        else ("customer.real", REAL_TARGET))
    assert {entry["route_id"]: entry for entry in offered} == {
        route_id: {**bundle_v3.parse_route(document(route_id, target=target)).summary(),
                   "status": "VALID", "qualification": "CUSTOMER / NOT QUALIFIED",
                   "route_sha256": workflow.customer_routes.freeze(route_id)["route_sha256"]},
        "customer.bad": {"route_id": "customer.bad", "qualification": "CUSTOMER / NOT QUALIFIED",
                         "status": "INVALID", "reason": "ROUTE_JSON_INVALID"}}


def test_one_ppu_of_unknown_class_refuses_the_whole_batch(tmp_path):
    batches, workflow, gateways, *_ = bench(
        tmp_path, {"a": PPU_CLASS_PHYSICAL, "b": PPU_CLASS_UNKNOWN}, aliases=("a", "b"))
    add(workflow, tmp_path, target=REAL_TARGET)
    assert refused(batches, workflow, gateways, [one("a", 2), one("b", 2)],
                   icpn=CUSTOMER_IC, route_id=OWN)[0] in (403, 409, 422)


def test_an_official_job_reads_no_ppu_class_for_this_rule(tmp_path):
    _b, workflow, *_ = bench(tmp_path)
    workflow.ppu_class = lambda _alias: pytest.fail("an official Route reads no class here")
    workflow.refuse_customer_route(None, "z2")


def test_a_mixed_batch_stays_refused(tmp_path):
    batches, workflow, gateways, *_ = bench(
        tmp_path, {"m": PPU_CLASS_MOCK, "z2": PPU_CLASS_PHYSICAL}, aliases=("m", "z2"))
    add(workflow, tmp_path)
    assert refused(batches, workflow, gateways, [one("m", 2), one("z2", 2)],
                   icpn=CUSTOMER_IC, route_id=OWN)[1] == "mixed_mock_physical_batch"


@pytest.mark.parametrize("active", [True, False], ids=["resources active", "activation needed"])
@pytest.mark.parametrize("was,now", [(was, now) for was in CLASSES[:2] for now in CLASSES if now != was])
def test_a_ppu_that_changes_class_after_the_start_gets_nothing(tmp_path, was, now, active):
    """The alias is enrolled again while the Batch waits: the class is read
    again before the first write (activation) and before every Job."""
    deferred = []
    batches, workflow, gateways, coordinators, proofs = bench(
        tmp_path, was, spawn_batch=deferred.append)
    target = MOCK_TARGET if was == PPU_CLASS_MOCK else REAL_TARGET
    add(workflow, tmp_path, target=target)
    reports(gateways, workflow, *([OWN] if active else []), target=target)
    accepted = batches.start_batch(with_start(
        workflow, [one("z2", 2)], icpn=CUSTOMER_IC, route_id=OWN))["batch"]
    proofs["z2"] = now
    activated = []
    workflow._activate_bundle = lambda *a, **k: activated.append(a)
    deferred.pop()()
    batch = batches.status_batch(accepted["batch_id"])["batch"]
    assert batch["outcome"] == "BLOCKED"
    assert "customer_route_ppu_class" in batch["units"][0]["reason"].lower()
    assert gateways["z2"].posts == [] and activated == []
    assert gateways["z2"].reservation_calls == []
    # The Job plan refuses on its own as well.
    plan_body = {**with_start(workflow, []), "icpn": CUSTOMER_IC, "site_id": 2,
                 "customer_route": {key: accepted["customer_route"][key]
                                    for key in ("route_id", "route_sha256", "document")}}
    for key in ("targets", "start_id"):
        del plan_body[key]
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan("z2", plan_body, preparation=BatchPreparation(mock=was == PPU_CLASS_MOCK))
    assert caught.value.code == "customer_route_ppu_class"


# ------------------------------------------------- never by itself, never mixed up

@pytest.mark.parametrize("extra,expected", [
    ({"icpn": CUSTOMER_IC}, "programming_route_not_found"),            # not named: not used
    ({"icpn": ICPN, "route_id": OWN}, "programming_route_not_found"),  # another IC's Route
    ({"icpn": CUSTOMER_IC, "route_id": "customer.nobody"}, "customer_route_unavailable"),
    ({"icpn": ICPN, "route_id": "nobody"}, "programming_route_not_found"),
    ({"icpn": CUSTOMER_IC, "route_id": "customer.../../x"}, "customer_route_unavailable"),
    ({"icpn": CUSTOMER_IC, "route_id": "Customer.X"}, "invalid_request"),
    ({"icpn": CUSTOMER_IC, "route_id": ["customer.x"]}, "invalid_request"),
    ({"icpn": CUSTOMER_IC, "route_id": None}, "invalid_request"),
    ({"icpn": CUSTOMER_IC, "customer_route": {}}, "invalid_request"),  # only the Manager freezes
], ids=lambda value: value if isinstance(value, str) else None)
def test_a_wrong_choice_is_refused_and_never_replaced_by_a_guess(tmp_path, extra, expected):
    batches, workflow, gateways, *_ = bench(tmp_path)
    add(workflow, tmp_path)
    assert refused(batches, workflow, gateways, **extra)[1] == expected


@pytest.mark.parametrize("change", [
    lambda d: d.update(target={**MOCK_TARGET, "board": "other-board"}),
    lambda d: d.update(target={**MOCK_TARGET, "fpga_part": "xc7z010"}),
    lambda d: d["profile"].update(version="9.9.9"),
    lambda d: (d["profile"]["capabilities"].update(target=ICPN),
               d["profile"]["flash_profile"].update(icpn=ICPN)),
], ids=["board", "fpga part", "profile", "another ic"])
def test_a_bundle_of_other_resources_is_refused(tmp_path, change, request):
    batches, workflow, gateways, *_ = bench(tmp_path)
    add(workflow, tmp_path)
    other = document()
    change(other)
    archive = bundle_v3.build_image_bundle(
        bundle_v3.parse_route(other), image(), image_filename="app.bin",
        asset_package_id="acme-app", bundle_name="acme-app").archive
    body = with_start(workflow, [one("z2", 2)], icpn=CUSTOMER_IC, route_id=OWN,
                         bundle_base64=base64.b64encode(archive).decode())
    del body["image_base64"], body["image_filename"]
    with pytest.raises(ProgrammingError) as caught:
        batches.start_batch(body)
    assert caught.value.code in ("bundle_incompatible", "bundle_resource_not_qualified")
    if request.node.callspec.id == "another ic":
        assert caught.value.message == "BUNDLE_IC_MISMATCH"
    assert batches._batches == {} and gateways["z2"].posts == []


def test_a_frozen_route_that_was_changed_is_refused(tmp_path):
    _b, workflow, *_ = bench(tmp_path)
    add(workflow, tmp_path)
    frozen = workflow.customer_routes.freeze(OWN)
    frozen["document"]["profile"]["flash_profile"]["flash_size"] = 131072
    spec = with_start(workflow, [], icpn=CUSTOMER_IC, customer_route=frozen)
    del spec["targets"], spec["start_id"]
    with pytest.raises(ProgrammingError) as caught:
        workflow.validate_specification(spec)
    assert caught.value.code == "customer_route_invalid"


# -------------------------------------------------------------- damage and storage

@pytest.mark.parametrize("damage,reason", [
    (b"", "ROUTE_FILE_UNTRUSTED"), (b"{", "ROUTE_JSON_INVALID"), (b"\xff\xfe", "ROUTE_JSON_INVALID"),
    (b"[" * 9000, "ROUTE_JSON_INVALID"), (b"[]", "ROUTE_FIELDS_INVALID"),
    (b" " * 17000, "ROUTE_FILE_UNTRUSTED"),
    (json.dumps(document("customer.other")).encode(), "CUSTOMER_ROUTE_FILE_NAME_MISMATCH"),
    (json.dumps(document("official-looking")).encode(), "CUSTOMER_ROUTE_PREFIX_REQUIRED")])
def test_a_damaged_file_disables_itself_only(tmp_path, damage, reason):
    batches, workflow, gateways, *_ = bench(tmp_path)
    add(workflow, tmp_path)
    add(workflow, tmp_path, route_id="customer.good")
    (workflow.customer_routes.root / f"{OWN}.json").write_bytes(damage)
    status, code, message = refused(batches, workflow, gateways, icpn=CUSTOMER_IC, route_id=OWN)
    assert (status, code, message) == (422, "customer_route_unavailable", reason)
    listed = {entry["route_id"]: entry for entry in workflow.customer_routes.list()}
    assert (listed[OWN]["status"], listed[OWN]["reason"]) == ("INVALID", reason)
    assert listed["customer.good"]["status"] == "VALID"
    reports(gateways, workflow)
    assert run(batches, workflow)["outcome"] == "PASS"                       # official
    reports(gateways, workflow, "customer.good")
    assert run(batches, workflow, icpn=CUSTOMER_IC, route_id="customer.good")["outcome"] == "PASS"
    workflow.customer_routes.remove(OWN)                                     # and it can go
    assert [entry["route_id"] for entry in workflow.customer_routes.list()] == ["customer.good"]


def test_a_damaged_official_file_and_the_reserved_prefix_still_fail_closed(tmp_path):
    batches, workflow, gateways, *_ = bench(tmp_path)
    bad = workflow.routes_root / "x.json"
    bad.write_text("{")
    assert refused(batches, workflow, gateways)[:2] == (503, "programming_routes_unavailable")
    bad.write_text(json.dumps(document()))
    status, code, message = refused(batches, workflow, gateways)
    assert (status, code) == (503, "programming_routes_unavailable") and "ROUTE_ID_RESERVED" in message


def test_the_files_are_private_survive_a_new_release_and_are_never_replaced(tmp_path):
    _b, workflow, *_ = bench(tmp_path)
    assert add(workflow, tmp_path) == OWN
    path = workflow.customer_routes.root / f"{OWN}.json"
    assert path.stat().st_mode & 0o777 == 0o600 and path.parent.stat().st_mode & 0o777 == 0o700
    with pytest.raises(CustomerRouteError, match="CUSTOMER_ROUTE_EXISTS"):
        add(workflow, tmp_path, icpn="OTHER")
    shutil.rmtree(workflow.routes_root)                      # the release folder is replaced
    again = CustomerRoutes(tmp_path / "registry.json")       # a new Manager process
    assert again.freeze(OWN)["document"] == document()
    path.unlink()
    path.symlink_to(tmp_path / "source.json")
    assert again.list()[0]["reason"] == "ROUTE_FILE_UNTRUSTED"


def test_of_two_simultaneous_adds_only_one_gets_the_name(tmp_path):
    for number in range(50):
        root, sources = tmp_path / str(number), []
        root.mkdir()
        for name in "ab":
            sources.append(root / f"{name}.txt")
            sources[-1].write_text(json.dumps({**document(), "description": name}))
        together = Barrier(2)

        def one_add(source):
            store = CustomerRoutes(root / "registry.json")          # each in its own process
            together.wait()
            try:
                return store.add(source) and source.stem
            except CustomerRouteError as exc:
                return str(exc)

        with ThreadPoolExecutor(2) as pool:
            answers = list(pool.map(one_add, sources))
        winner, = set(answers) - {"CUSTOMER_ROUTE_EXISTS"}
        assert len(set(answers)) == 2
        assert CustomerRoutes(root / "registry.json").freeze(OWN)["document"]["description"] == winner


def test_an_add_that_cannot_be_kept_leaves_the_name_free(tmp_path, monkeypatch):
    _b, workflow, *_ = bench(tmp_path)

    def full(_fd):
        raise OSError("no space")

    with monkeypatch.context() as patch:
        patch.setattr("plasma_manager.registry.os.fsync", full)
        with pytest.raises(OSError):
            add(workflow, tmp_path)
    assert list(workflow.customer_routes.root.iterdir()) == []
    assert add(workflow, tmp_path) == OWN


KILLED_ADD = """
import os, signal, sys
from pathlib import Path
from plasma_manager import registry
from plasma_manager.customer_routes import CustomerRoutes
real = getattr(os, sys.argv[3])
def killed(*args, **kw):
    if sys.argv[4] == "after":
        real(*args, **kw)
    os.kill(os.getpid(), signal.SIGKILL)
setattr(registry.os, sys.argv[3], killed)
CustomerRoutes(Path(sys.argv[1])).add(Path(sys.argv[2]))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal")
@pytest.mark.parametrize("call,moment,published", [
    ("fsync", "before", False), ("link", "before", False), ("link", "after", True)])
def test_an_add_that_is_killed_leaves_a_complete_route_or_none(tmp_path, call, moment, published):
    source, state = tmp_path / "source.json", tmp_path / "registry.json"
    source.write_text(json.dumps(document()))
    done = subprocess.run([sys.executable, "-c", KILLED_ADD, state, source, call, moment],
                          env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}, timeout=60)
    assert done.returncode == -signal.SIGKILL
    store = CustomerRoutes(state)
    if published:
        assert store.freeze(OWN)["document"] == document()
        with pytest.raises(CustomerRouteError, match="CUSTOMER_ROUTE_EXISTS"):
            store.add(source)
    else:
        assert store.list() == [] and store.add(source) == OWN
    assert [entry["status"] for entry in store.list()] == ["VALID"]


def test_an_add_never_replaces_a_route_published_while_it_was_writing(tmp_path, monkeypatch):
    first, second = tmp_path / "a.txt", tmp_path / "b.txt"
    first.write_text(json.dumps({**document(), "description": "first"}))
    second.write_text(json.dumps({**document(), "description": "second"}))
    store, real, once = CustomerRoutes(tmp_path / "registry.json"), os.link, []

    def overtaken(source, path):
        if not once:
            once.append(1)
            store.add(second)
        real(source, path)

    monkeypatch.setattr("plasma_manager.registry.os.link", overtaken)
    with pytest.raises(CustomerRouteError, match="CUSTOMER_ROUTE_EXISTS"):
        store.add(first)
    assert store.freeze(OWN)["document"]["description"] == "second"
    assert [path.name for path in store.root.iterdir()] == [f"{OWN}.json"]


# ------------------------------------------------ the same Profiles and Work Orders

@pytest.fixture
def own_profile(tmp_path, catalog_db):
    """A saved Profile whose base is the customer Route, and a bench for it."""
    rigged = bench(tmp_path)
    workflow = rigged[1]
    workflow.profiles = ProgrammingProfileService(
        workflow, repository_path=lambda: catalog_db, electrical=lambda _icpn: None)
    add(workflow, tmp_path)
    base = bundle_v3.parse_route(document())
    wanted = profile_v2.builtin_profile(base).data
    wanted["provider"]["settings"] = {"swd_clock_hz": 2_000_000}
    view = workflow.profiles.create(
        {"display_name": "own", "base_route_id": OWN, "profile": wanted})["profile"]
    sha = register_resource(profile_v2.apply_profile(base, profile_v2.parse_profile_v2(wanted)))
    for gateway in rigged[2].values():
        gateway.resource_for = lambda _active: sha
    return *rigged, view, {"profile_id": view["profile_id"], "revision": 1}


def test_a_saved_profile_works_on_a_customer_route(tmp_path, own_profile):
    batches, workflow, gateways, _c, proofs, view, reference = own_profile
    assert (view["status"], view["errors"]) == ("VALID", [])
    batch = run(batches, workflow, icpn=CUSTOMER_IC, route_id=OWN, profile=reference)
    assert batch["outcome"] == "PASS", json.dumps(batch)[:2000]
    assert (batch["profile"]["base_route_id"], batch["customer_route"]["route_id"]) == (OWN, OWN)
    listed = workflow.profiles.list(CUSTOMER_IC, "z2")
    assert [entry["base_route_id"] for entry in listed["builtin"] + listed["profiles"]] == [OWN, OWN]
    # A damaged neighbour takes nothing away; no other class of PPU is offered it.
    (workflow.customer_routes.root / "customer.bad.json").write_text("{")
    assert workflow.profiles.list(CUSTOMER_IC, "z2") == listed
    for other in (PPU_CLASS_PHYSICAL, PPU_CLASS_UNKNOWN):
        proofs["z2"] = other
        listed = workflow.profiles.list(CUSTOMER_IC, "z2")
        assert listed["builtin"] == []
        assert listed["profiles"][0]["errors"] == ["BASE_ROUTE_UNAVAILABLE"]
        assert refused(*_fresh(own_profile), icpn=CUSTOMER_IC, route_id=OWN, profile=reference)[1] \
            == "customer_route_ppu_class"


def _fresh(rigged):
    """The bench with the finished Batch and its Jobs forgotten."""
    batches, workflow, gateways, *_ = rigged
    batches._batches.clear()
    for gateway in gateways.values():
        gateway.posts.clear()
        gateway.reservation_calls.clear()
    return batches, workflow, gateways


def test_a_profile_alone_never_chooses_its_customer_route(own_profile):
    batches, workflow, gateways, *_, reference = own_profile
    assert refused(batches, workflow, gateways, icpn=CUSTOMER_IC, profile=reference)[1] \
        == "profile_route_unavailable"


def order(**changes):
    return {"work_order_id": "WO-1", "revision": 1, "lot": "L", "icpn": CUSTOMER_IC,
            "operations": ["erase", "program", "verify"], "route_id": OWN,
            "source_sha256": bundle_v3.sha256_hex(image()), "targets": [one("z2", 2)],
            "target_quantity": 3, **changes}


def load(workflow, number, **changes):
    return with_start(workflow, [one("z2", 2)], **{
        "icpn": CUSTOMER_IC, "operations": ["erase", "program", "verify"], "route_id": OWN,
        "work_order": {"work_order_id": "WO-1", "revision": 1, "load_seq": number}, **changes})


def test_a_work_order_keeps_the_customer_route_it_was_made_for(tmp_path):
    batches, workflow, gateways, *_ = bench(tmp_path)
    add(workflow, tmp_path)
    reports(gateways, workflow, OWN)
    kept = batches.submit_work_order(order())["work_order"]
    route_sha = workflow.customer_routes.freeze(OWN)["route_sha256"]
    assert (kept["route_id"], kept["route_sha256"]) == (OWN, route_sha)
    assert batches.submit_work_order(order())["duplicate"] is True
    first = batches.start_batch(load(workflow, 1))["batch"]["batch_id"]
    assert batches.status_batch(first)["batch"]["outcome"] == "PASS"

    jobs = len(gateways["z2"].posts)
    unnamed = load(workflow, 2)
    del unnamed["route_id"]
    with pytest.raises(ProgrammingError) as caught:
        batches.start_batch(unnamed)
    assert caught.value.code == "programming_route_not_found"
    # The same name with another content is not the Route of this order.
    workflow.customer_routes.remove(OWN)
    source = tmp_path / "source.json"
    source.write_text(json.dumps({**document(), "description": "changed"}))
    workflow.customer_routes.add(source)
    with pytest.raises(ProgrammingError) as caught:
        batches.start_batch(load(workflow, 2))
    assert caught.value.code == "work_order_binding_mismatch"
    with pytest.raises(ProgrammingError) as caught:
        batches.submit_work_order(order(route_id=None))
    assert caught.value.code == "work_order_conflict"
    assert len(gateways["z2"].posts) == jobs


def test_an_official_and_a_customer_route_of_one_ic_never_stand_in_for_each_other(tmp_path):
    batches, workflow, gateways, *_ = bench(tmp_path)
    add(workflow, tmp_path, icpn=ICPN)
    reports(gateways, workflow)
    batches.submit_work_order(order(icpn=ICPN, route_id=None))
    with pytest.raises(ProgrammingError) as caught:
        batches.start_batch(load(workflow, 1, icpn=ICPN))
    assert caught.value.code == "work_order_binding_mismatch" and gateways["z2"].posts == []
    # An order written before Work Orders had a Route.
    for name in ("route_id", "route_sha256"):
        del batches._orders["WO-1"][name]
    assert batches.submit_work_order(order(icpn=ICPN, route_id=None))["duplicate"] is True
    official = load(workflow, 1, icpn=ICPN)
    del official["route_id"]
    batch = batches.start_batch(official)["batch"]["batch_id"]
    assert batches.status_batch(batch)["batch"]["outcome"] == "PASS"


@pytest.mark.parametrize("classes,changes,expected", [
    (PPU_CLASS_PHYSICAL, {}, "customer_route_ppu_class"),
    (PPU_CLASS_UNKNOWN, {}, "customer_route_ppu_class"),
    (PPU_CLASS_MOCK, {"route_id": "customer.nobody"}, "customer_route_unavailable"),
    (PPU_CLASS_MOCK, {"route_id": "nobody"}, "programming_route_not_found"),
    (PPU_CLASS_MOCK, {"icpn": ICPN}, "programming_route_not_found"),
    (PPU_CLASS_MOCK, {"route_id": 5}, "invalid_request"),
    (PPU_CLASS_MOCK, {"route_id": ""}, "invalid_request"),
], ids=lambda value: value if isinstance(value, str) else None)
def test_a_work_order_with_an_unusable_route_does_not_exist(tmp_path, classes, changes, expected):
    batches, workflow, *_ = bench(tmp_path, classes=classes)
    add(workflow, tmp_path)
    with pytest.raises(ProgrammingError) as caught:
        batches.submit_work_order(order(**changes))
    assert caught.value.code == expected and batches._orders == {}


def test_a_work_order_for_physical_ppus_takes_a_physical_customer_route(tmp_path):
    batches, workflow, gateways, *_ = bench(tmp_path, PPU_CLASS_PHYSICAL)
    add(workflow, tmp_path, target=REAL_TARGET)
    reports(gateways, workflow, OWN, target=REAL_TARGET)
    assert batches.submit_work_order(order())["work_order"]["route_id"] == OWN
    batch = batches.start_batch(load(workflow, 1))["batch"]["batch_id"]
    assert batches.status_batch(batch)["batch"]["outcome"] == "PASS"


def test_an_f1_larger_than_one_bank_must_name_the_config_that_reads_the_real_size():
    large = document()
    large["profile"]["flash_profile"].update(flash_size=512 * 1024, erase_granularity=2048)
    bundle_v3.admit_route(large)
    large["profile"]["flash_profile"]["flash_size"] = 1024 * 1024
    with pytest.raises(bundle_v3.BundleBuildError, match="ROUTE_FLASH_PROFILE_INVALID"):
        bundle_v3.admit_route(large)
    large["profile"]["flash_profile"]["target_config"] = "target/plasma_stm32f103xl.cfg"
    bundle_v3.admit_route(large)


@pytest.mark.parametrize("base,size,legal", [
    (0x08000000, 0x80000, True), (0x08000000, 0x10000, True),
    (0x08010000, 0x70000, True), (0x0807F800, 0x800, True),          # moved, still inside
    (0x08010000, 0x80000, False), (0x0807F800, 0x1000, False),       # past the end
    (0x08080000, 0x800, False), (0x07FFF800, 0x1000, False),         # behind, before
    (0x07FFF800, 0x800, False), (0, 0x10000, False), (0x20000000, 0x800, False)])
@pytest.mark.parametrize("route_id", ["official-f1", OWN])
def test_a_route_of_the_one_bank_f1_config_lies_inside_that_bank(route_id, base, size, legal):
    route = document(route_id)
    route["profile"]["flash_profile"].update(flash_base=base, flash_size=size, erase_granularity=0x800)
    route["profile"]["capabilities"]["max_image_bytes"] = size
    assert route["profile"]["flash_profile"]["target_config"] == "target/stm32f1x.cfg"
    if legal:
        assert bundle_v3.admit_route(route).route_id == route_id
    else:
        with pytest.raises(bundle_v3.BundleBuildError, match="ROUTE_FLASH_PROFILE_INVALID"):
            bundle_v3.admit_route(route)
    # Only this config is meant: another one keeps its own rules.
    route["profile"]["flash_profile"]["target_config"] = "target/other.cfg"
    assert bundle_v3.admit_route(route).route_id == route_id


def test_the_f1_bank_rule_changes_no_identity_the_ppu_derives():
    """The PPU reads an installed Bundle with ``parse_route`` (``ppu_asset_set``)."""
    route = document()
    route["profile"]["flash_profile"].update(flash_size=1024 * 1024)
    built = bundle_v3.build_user_image_bundle(bundle_v3.parse_route(route), image())
    resource, _image = bundle_v3.identity_from_archive(built.archive)
    assert bundle_v3.resource_set_sha256(resource) == built.resource_set_sha256
    with pytest.raises(bundle_v3.BundleBuildError, match="ROUTE_FLASH_PROFILE_INVALID"):
        bundle_v3.admit_route(route)


def test_a_manager_without_a_state_directory_has_no_customer_routes(tmp_path):
    store = CustomerRoutes(None)
    assert store.list() == []
    with pytest.raises(CustomerRouteError, match="CUSTOMER_ROUTES_NOT_PERSISTENT"):
        store.freeze(OWN)


def test_the_owner_manages_the_routes_on_this_host(tmp_path, capsys):
    config, source = tmp_path / "manager.yaml", tmp_path / "source.json"
    config.write_text(yaml.safe_dump({"manager": {"registry_state_path": str(tmp_path / "registry.json")}}))
    source.write_text(json.dumps(document()))

    def cli(*argv):
        status = plasmactl(["route", *argv, "--manager-config", str(config)])
        out = capsys.readouterr()
        return status, json.loads(out.out or out.err)

    assert cli("list") == (0, {"ok": True, "routes": []})
    assert cli("add", "--file", str(source)) == (0, {"ok": True, "action": "add", "route_id": OWN})
    entry, = cli("list")[1]["routes"]
    assert (entry["status"], entry["icpn"], entry["qualification"]) == (
        "VALID", CUSTOMER_IC, "CUSTOMER / NOT QUALIFIED")
    assert cli("add", "--file", str(source)) == (
        2, {"ok": False, "error": "refused: CUSTOMER_ROUTE_EXISTS"})
    source.write_text(json.dumps(document("mock-official")))
    assert "CUSTOMER_ROUTE_PREFIX_REQUIRED" in cli("add", "--file", str(source))[1]["error"]
    assert "ROUTE_ID_INVALID" in cli("remove", "--route-id", "../registry")[1]["error"]
    assert cli("remove", "--route-id", OWN)[0] == 0
    assert "CUSTOMER_ROUTE_NOT_FOUND" in cli("remove", "--route-id", OWN)[1]["error"]
