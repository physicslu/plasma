"""The Programmer of a PPU is proven before a Batch changes or starts anything (#2052).

Host only: the real report of the PPU software over files of a temporary folder,
and the real Batch coordinator against a fake PPU.
"""
from __future__ import annotations

import copy
import hashlib
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "ps/runtime")]
import ppu_site_engine as site_engine  # noqa: E402
from plasma_manager import programmer_identity  # noqa: E402
from plasma_opf import bundle_v3  # noqa: E402

from .test_bundle_programming_workflow import FakeCoordinator, released_inventory  # noqa: E402
from .test_native_stm32f1_programmer import ROUTE  # noqa: E402
from .test_programming_profile_editor import (  # noqa: E402,F401
    PHYSICAL, _batch_body, batch_rig, catalog_db, catalog_template, route)

OPENOCD, NATIVE = "openocd-engine", "native-programmer"


def native_route():
    return bundle_v3.parse_route(json.loads(ROUTE.read_text()))


def changed(name, **fields):
    """The answer of a PPU whose Programmer ``name`` differs in ``fields``."""
    inventory = released_inventory()
    next(c for c in inventory["components"] if c["id"] == name)["programmer"].update(fields)
    return inventory


def edited(name, edit):
    inventory = released_inventory()
    edit(inventory["components"], next(c for c in inventory["components"] if c["id"] == name))
    return inventory


def refusals(name):
    return [
        (changed(name, executable_sha256="0" * 64), "programmer_identity_mismatch"),
        (changed(name, driver_abi="plasma_swd:4"), "programmer_identity_mismatch"),
        # An older PPU: no such component, or the component without this report.
        (edited(name, lambda all_, one: all_.remove(one)), "programmer_identity_not_reported"),
        (edited(name, lambda _all, one: one.pop("programmer")), "programmer_identity_not_reported"),
        (edited(name, lambda all_, one: all_.append(copy.deepcopy(one))),
         "programmer_identity_not_reported"),
        (edited(name, lambda _all, one: one.update(
            programmer=None, installed=False, detail="MISSING:x")), "programmer_not_installed"),
        (None, "programmer_identity_unavailable"),
        ({"schema": "plasma.ppu.platform-inventory.v1", "state": "UNAVAILABLE",
          "detail": "DEFERRED_PLATFORM_TRANSACTION_IN_FLIGHT"}, "programmer_identity_unavailable"),
    ]


CASES = [(name, *case) for name in (OPENOCD, NATIVE) for case in refusals(name)] + [
    (OPENOCD, changed(OPENOCD, version="0.12.0+dev-other"), "programmer_version_mismatch"),
    (OPENOCD, changed(OPENOCD, admission_sha256="0" * 64), "programmer_identity_mismatch"),
    (OPENOCD, changed(OPENOCD, package_sha256="0" * 64), "programmer_identity_mismatch")]


def rig(tmp_path, catalog_db, monkeypatch, name, inventory, **options):
    from .test_bundle_programming_workflow import register_resource
    chosen = native_route() if name == NATIVE else route()
    monkeypatch.setattr(FakeCoordinator, "inventory", inventory)
    batches, workflow, gateway = batch_rig(
        tmp_path, catalog_db, register_resource(chosen), **options)
    profile = {"profile_id": f"builtin:{PHYSICAL}"}
    if name == NATIVE:
        shutil.copy(ROUTE, tmp_path / "routes")
        from plasma_opf import profile_v2
        view = workflow.profiles.create({
            "display_name": "Native", "base_route_id": chosen.route_id,
            "profile": json.loads(profile_v2.builtin_profile(chosen).canonical_json)})["profile"]
        profile = {"profile_id": view["profile_id"], "revision": 1}
    body = _batch_body(workflow, profile)
    if name == OPENOCD:
        del body["profile"]
    batch = batches.start_batch(body)["batch"]
    return batches.status_batch(batch["batch_id"])["batch"], workflow, gateway


@pytest.mark.parametrize("name,inventory,code", CASES)
def test_a_batch_never_starts_on_a_programmer_that_is_not_the_released_one(
        tmp_path, catalog_db, monkeypatch, name, inventory, code):
    batch, _, gateway = rig(tmp_path, catalog_db, monkeypatch, name, inventory)
    assert batch["outcome"] != "PASS"
    assert {(u["status"], u["reason"].lower()) for u in batch["units"]} == {("BLOCKED", code)}
    assert not gateway.jobs  # no Job reached the PPU


@pytest.mark.parametrize("name", [OPENOCD, NATIVE])
def test_the_run_keeps_which_programmer_was_accepted_and_what_was_not_proved(
        tmp_path, catalog_db, monkeypatch, name):
    batch, workflow, _ = rig(tmp_path, catalog_db, monkeypatch, name, released_inventory())
    assert batch["outcome"] == "PASS", batch
    run = workflow.run_status("z2", batch["units"][0]["attempts"][-1]["run_id"])["run"]
    kept, pin = run["plan"]["programmer"], programmer_identity.TRUSTED[name][0]
    assert kept["component"] == name and pin.items() <= kept.items()
    assert "package_sha256" in kept["not_proved"]


def test_nothing_is_activated_on_a_ppu_that_could_not_run_the_job(
        tmp_path, catalog_db, monkeypatch):
    """The PPU holds other Resources, so this Batch would first replace them."""
    from .test_bundle_programming_workflow import register_resource
    from . import test_programming_profile_editor as editor
    monkeypatch.setattr(FakeCoordinator, "inventory", changed(OPENOCD, executable_sha256="0" * 64))
    register_resource(route())
    batches, workflow, gateway = editor.batch_rig(tmp_path, catalog_db, "f" * 64)
    body = _batch_body(workflow, None)
    del body["profile"]
    batch = batches.status_batch(batches.start_batch(body)["batch"]["batch_id"])["batch"]
    assert {u["reason"] for u in batch["units"]} == {
        "ADMISSION_PROGRAMMER_IDENTITY_MISMATCH"}, batch["units"]
    # B1 (upload) to B3 (activation) never began.
    assert not [call for call in gateway.coordinator.calls if call.startswith("B")]
    assert not gateway.jobs


def test_the_status_that_the_platform_gate_read_is_not_read_again(
        tmp_path, catalog_db, monkeypatch):
    batches, workflow, gateway = batch_rig(tmp_path, catalog_db, "f" * 64)
    platform = gateway.coordinator.status("z2")
    gateway.coordinator.calls.clear()
    assert workflow.programmer_block("z2", route(), platform) is None
    assert gateway.coordinator.calls == []
    assert workflow.programmer_block("z2", route(), None) is None
    assert gateway.coordinator.calls == ["status"]
    # Batch: exactly what its gate read is what is judged.
    judged = []
    batches.platform_gate = lambda _alias: None
    batches.platform_gate_evidence = lambda _alias, evidence, platform: evidence.update(
        platform={"read": "by the gate"})
    monkeypatch.setattr(workflow, "programmer_block", lambda _alias, _route, seen, _expected: (
        judged.append(seen), ("TARGET_NOT_READY", "STOP_HERE"))[1])
    body = _batch_body(workflow, None)
    del body["profile"]
    batches.start_batch(body)
    assert judged == [{"read": "by the gate"}]


def test_a_route_without_such_a_programmer_is_not_asked():
    mock = bundle_v3.parse_route(json.loads(
        (ROOT / "data/opf/programming-routes/mock-site-simulated.json").read_text()))
    memory = SimpleNamespace(flash_profile=None)
    for chosen in (mock, memory):
        assert programmer_identity.check(chosen, {}) is None


def test_the_trusted_openocd_is_the_released_pin():
    pins = json.loads((ROOT / "release/plasma-openocd-engine-artifacts.json").read_text())
    pin, (trusted,) = pins["artifacts"]["armv7l"], programmer_identity.TRUSTED[OPENOCD]
    assert trusted == {
        "version": pin["engine_id"], "executable_sha256": pin["binary_sha256"],
        "admission_sha256": pin["admission_sha256"], "package_sha256": pin["payload_sha256"],
        "driver_abi": "plasma_swd:5"}


def test_the_ppu_reports_the_digests_of_the_files_it_has_now(tmp_path):
    runtime = tmp_path / "releases/release-one/runtime"
    program = runtime / "ppu/native" / site_engine.NATIVE_PROGRAM
    admission = runtime / "control-plane/z2" / site_engine.ADMISSION_NAME
    for path in (program, admission):
        path.parent.mkdir(parents=True)
        path.write_text(path.name)
        path.chmod(0o755)
    (tmp_path / "current").symlink_to("releases/release-one")
    engine = {"selection": "READY", "engine_id": "e", "binary_sha256": "1", "payload_sha256": "2",
              "admission_sha256": "3", "adapter_driver": "plasma_swd", "driver_abi": 5}

    def report(selected=engine):
        return site_engine.programmer_reports(selected, tmp_path, require_root=False)
    assert report()[OPENOCD]["programmer"] == {
        "version": "e", "executable_sha256": "1", "admission_sha256": "3", "package_sha256": "2",
        "driver_abi": "plasma_swd:5",
        "not_proved": ["package_sha256", "scripts", "shared_libraries"]}
    native = report()[NATIVE]["programmer"]
    assert native["version"] == "release-one" and native["package_sha256"] is None
    program.write_text("another program")
    program.chmod(0o755)
    assert report()[NATIVE]["programmer"]["executable_sha256"] == hashlib.sha256(
        b"another program").hexdigest() != native["executable_sha256"]
    program.unlink()
    assert report({"selection": "NOT_READY", "code": "MISSING:engine.json"}) == {
        OPENOCD: {"code": "MISSING:engine.json"},
        NATIVE: {"code": f"MISSING:{site_engine.NATIVE_PROGRAM}"}}
