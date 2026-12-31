"""Host-only FPGA Handoff from an installed B3 Set: unique Image, no hardware."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from .test_ppu_bundle_v3_packages_contract import ROOT, engine, load
from .test_ppu_b3_z2_install_gate1 import (
    b3_request, build_generic_assets, make_coordinator,
)

assets = load("ppu_fpga_handoff_single_active_gate1", "ppu_asset_set.py")
IMAGE_ID = "z2-custom-swd-v2"
PROFILE_ID = "stm32-profile"
FPGA_PACKAGE_ID = "custom-swd"
TARGET_BIN = "swd.bin"


def fixture(tmp_path: Path):
    data = json.loads(
        (ROOT / "pl/projects/z2-bluepill-rbb/image-manifest.json").read_text()
    )
    # Zynq FPGA Manager form: 32-bit word byte-swapped, sync 66 55 99 AA.
    bitstream = bytes.fromhex("ffffffff665599aa") + b"synthetic-no-hardware-fpga-bin-v2"
    data["image_id"] = IMAGE_ID
    data["firmware_name"] = TARGET_BIN
    data["firmware_sha256"] = hashlib.sha256(bitstream).hexdigest()
    image_manifest = json.dumps(data, sort_keys=True).encode()
    archive, digest = build_generic_assets(
        tmp_path / "bundle", bitstream=bitstream,
        fpga_manifest=image_manifest,
    )
    co = make_coordinator(tmp_path)
    receipt = co.execute_bundle_v3_install(b3_request(archive, digest))
    assert receipt["result"] == "PASS"
    co.activate_staged_asset_set(digest, quiescence_lease=nullcontext)
    root = Path(receipt["install_path"])
    bundle = json.loads((root / "manifest.json").read_text())
    profile = next(p for p in bundle["packages"] if p["id"] == PROFILE_ID)
    desc = {
        "id": profile["id"], "kind": profile["kind"],
        "version": profile["version"], "requires": profile["requires"],
        "files": sorted(profile["files"], key=lambda i: i["path"]),
    }
    profile_sha = hashlib.sha256(
        json.dumps(desc, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return co, digest, data["firmware_sha256"], profile_sha, root


def resolve(co, digest, image_sha=None, profile_sha=None):
    """The Bundle selects its own unique FPGA Image; the Set need not be Active."""
    return assets.resolve_staged_fpga_handoff(co.paths.product_root, digest)


def test_p2_exact_fpga_handoff_returns_inert_plan_not_loaded(tmp_path: Path):
    co, sha, bin_sha, profile_sha, path = fixture(tmp_path)
    result = resolve(co, sha)
    assert result["status"] == "VERIFIED_NOT_LOADED"
    assert result["asset_set_sha256"] == sha
    assert result["fpga_image"]["package_id"] == FPGA_PACKAGE_ID
    assert result["fpga_image"]["image_id"] == IMAGE_ID
    assert result["fpga_image"]["bin_sha256"] == bin_sha
    assert result["fpga_image"]["bin_relative_path"] == "payload/packages/custom-swd/fpga/swd.bin"
    assert result["fpga_image"]["hwh_relative_path"] == "payload/packages/custom-swd/fpga/swd.hwh"
    assert result["fpga_image"]["manifest_relative_path"] == "payload/packages/custom-swd/fpga/image.json"
    assert result["fpga_install"] == "NOT_RUN"
    assert result["fpga_load"] == "NOT_RUN"
    assert result["root_hardware_validation"] == "NOT_RUN"
    assert result["ready"] is False
    assert not (co.paths.product_root / "current").exists()
    assert not co.paths.systemd_root.exists()
    assert assets.read_active(co.paths.product_root)["asset_set_sha256"] == sha


def test_p2_handoff_resolves_installed_set_before_activation(tmp_path: Path):
    # B3 fpga_load resolves the just-installed Set; active.json is published
    # only after Root Identity PASS.
    co, sha, bin_sha, _profile_sha, _ = fixture(tmp_path)
    (co.paths.product_root / "assets" / "active.json").unlink()
    result = resolve(co, sha)
    assert result["fpga_image"]["bin_sha256"] == bin_sha
    assert assets.read_active(co.paths.product_root)["state"] == "EMPTY"


def test_p2_handoff_rejects_unknown_or_unstaged_set(tmp_path: Path):
    co, _sha, _bin_sha, _profile_sha, _ = fixture(tmp_path)
    with pytest.raises(assets.AssetSetError, match="ASSET_SET_NOT_STAGED"):
        resolve(co, "a" * 64)


def test_p2_tampered_bin_prevents_handoff_even_if_active_pointer_matches(tmp_path: Path):
    co, sha, bin_sha, profile_sha, path = fixture(tmp_path)
    image = path / "payload/packages/custom-swd/fpga/swd.bin"
    image.chmod(0o600)
    image.write_bytes(b"altered-content")
    with pytest.raises(assets.AssetSetError, match="ASSET_SET_FILE_MISMATCH"):
        resolve(co, sha, bin_sha, profile_sha)


def test_p2_tampered_fpga_manifest_prevents_handoff(tmp_path: Path):
    co, sha, bin_sha, profile_sha, path = fixture(tmp_path)
    metadata = path / "payload/packages/custom-swd/fpga/image.json"
    metadata.chmod(0o600)
    data = json.loads(metadata.read_text())
    data["firmware_sha256"] = "f" * 64
    metadata.write_text(json.dumps(data))
    with pytest.raises(assets.AssetSetError, match="ASSET_SET_FILE_MISMATCH"):
        resolve(co, sha, bin_sha, profile_sha)


# --- DEP-B B04-01 / B04-03: Default FPGA Image Library, Job-driven resolution --
from types import SimpleNamespace

ARCHIVE = Path("/storage/projects/plasma/deploy/releases")
APPROVED = {entry["image_id"]: entry for entry in assets.FPGA_LIBRARY}
SWD_OPP = "z2-swd-opp-v1-cd216fca3509"
UNIVERSAL = "plasma-multi-v3-pynq-z2-4s-m15-b7b35543600d"
PYNQ = {"board": "pynq-z2", "fpga_part": "xc7z020clg400-1"}
EPV = ["erase", "program", "verify"]


def _entry(image_id, *, resources, qualified=None, abi=327681, target=PYNQ, sha=None):
    catalog = None if qualified is False else {
        "programming": qualified if qualified is not None else None}
    return {"asset_set_sha256": sha or hashlib.sha256(image_id.encode()).hexdigest(),
            "image_id": image_id, "bin_sha256": hashlib.sha256(b"bin" + image_id.encode()).hexdigest(),
            "manifest_sha256": "0" * 64, "board_id": target["board"], "fpga_part": target["fpga_part"],
            "abi_version": abi, "mmio_resources": resources, "site_bitmap": (1 << len(resources)) - 1,
            "catalog": catalog}


SWD2 = _entry("swd2", resources=["swd-v5-site1", "swd-v5-site2"],
              qualified={"protocol": "swd", "sites": [1, 2], "operations": EPV})
UNI4 = _entry("uni4", resources=[f"swd-v5-site{n}" for n in range(1, 5)])  # cataloged, not qualified


def _loaded(entry, boot="boot-1"):
    return {"status": "IMAGE", "image_id": entry["image_id"],
            "firmware_sha256": entry["bin_sha256"], "manifest_sha256": entry["manifest_sha256"],
            "boot_id": boot}


def _resolve(library, loaded, sites=(1,), operations=EPV, *, abi=5, active=None, boot="boot-1"):
    return assets.resolve_job_fpga(
        library=library, loaded=loaded, boot_id=boot,
        requirement={"site_ids": list(sites), "operations": list(operations)},
        target=PYNQ, engine_abi=abi, adapter_driver="plasma_swd", active_image=active)


@pytest.mark.parametrize(("library", "loaded", "kwargs", "decision", "code"), [
    # Compatible, qualified active Image is reused: no reload.
    ([SWD2, UNI4], _loaded(SWD2), {}, "reuse", "FPGA_ACTIVE_IMAGE_COMPATIBLE"),
    # Loaded Image provides the resources but is not qualified: switch to the qualified one.
    ([SWD2, UNI4], _loaded(UNI4), {"sites": (2,)}, "switch", "FPGA_SWITCH_REQUIRED"),
    # Owner approval to install is not programming qualification.
    ([UNI4], _loaded(UNI4), {}, "refuse", "FPGA_IMAGE_NOT_QUALIFIED"),
    ([SWD2, UNI4], _loaded(SWD2), {"sites": (3,)}, "refuse", "FPGA_IMAGE_NOT_QUALIFIED"),
    ([SWD2], _loaded(SWD2), {"operations": ["read"]}, "refuse", "FPGA_IMAGE_NOT_QUALIFIED"),
    # Incompatible ABI / resources / target.
    ([SWD2], _loaded(UNI4), {"abi": 4}, "refuse", "FPGA_IMAGE_INCOMPATIBLE"),
    ([SWD2], _loaded(UNI4), {"sites": (5,)}, "refuse", "FPGA_IMAGE_INCOMPATIBLE"),
    ([_entry("other-board", resources=["swd-v5-site1"], target={"board": "z7-lite", "fpga_part": "x"},
             qualified={"protocol": "swd", "sites": [1], "operations": EPV})],
     _loaded(UNI4), {}, "refuse", "FPGA_IMAGE_INCOMPATIBLE"),
    # Only Root's guarded load may proceed without current-boot identity.
    ([SWD2], None, {}, "switch", "FPGA_SWITCH_REQUIRED"),
    ([SWD2], _loaded(SWD2, boot="old-boot"), {}, "switch", "FPGA_SWITCH_REQUIRED"),
    ([SWD2], {**_loaded(SWD2), "status": "RECOVERY"}, {}, "switch", "FPGA_SWITCH_REQUIRED"),
    ([SWD2], {**_loaded(SWD2), "manifest_sha256": "a" * 64}, {}, "switch", "FPGA_SWITCH_REQUIRED"),
    ([SWD2], {**_loaded(SWD2), "status": "UNKNOWN"}, {}, "refuse", "FPGA_STATE_UNKNOWN"),
    # A load cut by a power loss: Root still proves Golden of this boot first.
    ([SWD2], {**_loaded(SWD2, "old-boot"), "status": "DOWNLOAD_IN_FLIGHT"},
     {}, "switch", "FPGA_SWITCH_REQUIRED"),
    ([SWD2], {**_loaded(SWD2), "status": "DOWNLOAD_IN_FLIGHT"}, {}, "refuse", "FPGA_STATE_UNKNOWN"),
    ([SWD2], {**_loaded(SWD2, None), "status": "DOWNLOAD_IN_FLIGHT"},
     {}, "refuse", "FPGA_STATE_UNKNOWN"),
    ([SWD2], {**_loaded(SWD2, "old-boot"), "status": "DOWNLOAD_IN_FLIGHT"},
     {"boot": None}, "refuse", "FPGA_STATE_UNKNOWN"),
    ([SWD2], _loaded(SWD2), {"abi": None}, "refuse", "FPGA_PLATFORM_UNKNOWN"),
    ([], _loaded(SWD2), {}, "refuse", "FPGA_IMAGE_NOT_IN_LIBRARY"),
    # Two different qualified Images for one requirement: no silent choice.
    ([SWD2, _entry("swd2-b", resources=["swd-v5-site1"],
                   qualified={"protocol": "swd", "sites": [1], "operations": EPV})],
     _loaded(UNI4), {}, "refuse", "FPGA_RESOLUTION_AMBIGUOUS"),
    ([SWD2], _loaded(SWD2), {"operations": ["flash"]}, "refuse", "FPGA_REQUIREMENT_INVALID"),
])
def test_job_fpga_resolution_reuses_switches_or_refuses(library, loaded, kwargs, decision, code):
    result = _resolve(library, loaded, **kwargs)
    assert (result["decision"], result["code"]) == (decision, code)
    if decision == "switch":
        assert (result["image_id"], result["asset_set_sha256"]) == ("swd2", SWD2["asset_set_sha256"])


def test_active_set_bound_image_is_never_substituted():
    other = _entry("swd2-copy", resources=SWD2["mmio_resources"], qualified=SWD2["catalog"]["programming"])
    bound = {**SWD2, "catalog": None, "provider_abi": "plasma_swd:5", "operations": EPV}
    for available in ([SWD2, other], [other], []):
        result = _resolve(available, _loaded(other), active=bound)
        assert (result["decision"], result["asset_set_sha256"]) == (
            "switch", SWD2["asset_set_sha256"])
    assert _resolve([other], _loaded(SWD2), active=bound)["decision"] == "reuse"
    assert _resolve([other], _loaded(other), active={**bound, "provider_abi": "unsupported:1"})[
        "decision"] == "refuse"


@pytest.mark.skipif(not ARCHIVE.is_dir(), reason="SWPC Release Archive is not on this host")
def test_default_library_installs_both_approved_images_from_the_release_archive(tmp_path: Path):
    """Real archived bytes -> existing B3 installer -> Library -> resolution (no load)."""
    co = make_coordinator(tmp_path)
    for image_id, entry in APPROVED.items():
        release = "1.0.0-" + entry["source_commit"][:12]
        archived = next((ARCHIVE / release / "pynq-z2/fpga" / entry["asset_set_sha256"]).glob("*.zip"))
        assert hashlib.sha256(archived.read_bytes()).hexdigest() == entry["asset_set_sha256"]
        receipt = co.execute_bundle_v3_install(b3_request(archived, entry["asset_set_sha256"]))
        assert receipt["stage"] == "bundle_staged_only" and receipt["fpga"] == "NOT_RUN"
    library = {e["image_id"]: e for e in assets.fpga_library(co.paths.product_root)}
    assert set(library) == {SWD_OPP, UNIVERSAL}
    assert all(library[i]["catalog"] is APPROVED[i] for i in library)
    assert library[UNIVERSAL]["catalog"]["programming"] is None
    assert library[SWD_OPP]["catalog"]["programming"]["sites"] == [1, 2]
    assert assets.read_active(co.paths.product_root)["state"] == "EMPTY"  # installed, not active
    lib = list(library.values())
    assert _resolve(lib, _loaded(library[UNIVERSAL]), sites=(1, 2))["image_id"] == SWD_OPP
    assert _resolve(lib, _loaded(library[SWD_OPP]))["decision"] == "reuse"
    assert _resolve(lib, _loaded(library[UNIVERSAL]), sites=(3,))["code"] == "FPGA_IMAGE_NOT_QUALIFIED"


def _switch_fixture(tmp_path: Path, monkeypatch, *, loaded_image="other-image"):
    co, digest, bin_sha, _profile, _root = fixture(tmp_path)
    (co.paths.product_root / "assets/active.json").unlink()
    # The synthetic Set is the implicitly selected default for Sites 1-2.
    handoff = assets.resolve_staged_fpga_handoff(co.paths.product_root, digest)["fpga_image"]
    paired = co.paths.product_root / "assets/staged" / digest / handoff["manifest_relative_path"]
    monkeypatch.setattr(assets, "FPGA_LIBRARY", ({
        "image_id": IMAGE_ID, "asset_set_sha256": digest, "bin_sha256": bin_sha,
        "manifest_sha256": handoff["manifest_sha256"],
        "programming": {"protocol": "swd", "sites": [1, 2], "operations": EPV}},))
    monkeypatch.setattr(assets, "fpga_library", lambda product, **_k: [{
        **_entry(IMAGE_ID, resources=["swd-v5-site1", "swd-v5-site2"], abi=327681, sha=digest),
        "bin_sha256": bin_sha, "manifest_sha256": handoff["manifest_sha256"],
        "catalog": assets.FPGA_LIBRARY[0]}])
    assert paired.is_file()
    co._asset_helper = lambda: assets
    co._site_engine = lambda: SimpleNamespace(
        selected_identity=lambda **_k: {"selection": "READY", "driver_abi": 5, "adapter_driver": "plasma_swd"})
    state, boot = tmp_path / "fpga-state.json", tmp_path / "boot_id"
    boot.write_text("boot-1\n")
    image = IMAGE_ID if loaded_image == "same" else loaded_image
    state.write_text(json.dumps({"status": "IMAGE", "image_id": image, "boot_id": "boot-1",
                                 "firmware_sha256": bin_sha if loaded_image == "same" else "1" * 64,
                                 "manifest_sha256": handoff["manifest_sha256"]}))
    loads = []

    def loader(sha):
        loads.append(sha)
        state.write_text(json.dumps({
            "status": "IMAGE", "image_id": IMAGE_ID, "boot_id": "boot-1",
            "firmware_sha256": bin_sha, "manifest_sha256": handoff["manifest_sha256"],
        }))
        return {"result": "fpga_loaded", "asset_set_sha256": sha, "fpga_image_id": IMAGE_ID,
                "fpga_bin_sha256": bin_sha, "fpga_manifest_sha256": handoff["manifest_sha256"],
                "identity": "IDENTITY_PASS", "boot_id": "boot-1"}
    co.root_bundle_loader = loader
    co.quiescence_lease = nullcontext
    kwargs = {"target": PYNQ, "root_state": state, "boot_id_path": boot}
    return co, digest, loads, kwargs


REQ = {"site_ids": [1], "operations": EPV}


@pytest.mark.parametrize("checkpoint", ["different", "missing", "stale", "golden"])
def test_job_driven_switch_loads_once_through_root_and_keeps_the_active_set(tmp_path, monkeypatch, checkpoint):
    co, digest, loads, kwargs = _switch_fixture(tmp_path, monkeypatch)
    path = kwargs["root_state"]
    if checkpoint == "missing":
        path.unlink()
    elif checkpoint in {"stale", "golden"}:
        state = json.loads(path.read_text())
        if checkpoint == "stale":
            state["boot_id"] = "old-boot"
        else:
            state["status"] = "RECOVERY"
        path.write_text(json.dumps(state))
    active_before = assets.read_active(co.paths.product_root)
    requirement = {**REQ, "site_ids": [1, 2]}
    plan = co.plan_job_fpga(requirement, **kwargs)
    assert (plan["decision"], plan["asset_set_sha256"]) == ("switch", digest)
    result = co.switch_job_fpga(digest, requirement, api_transaction_id="c" * 32, **kwargs)
    assert loads == [digest] and result["decision"] == "switch"
    assert result["fpga_load"]["identity"] == "IDENTITY_PASS"
    assert result["runtime_site_readmission"] == "REQUIRED" and result["dut"] == "NOT_RUN"
    record = json.loads(co.journal.path.read_text())
    assert (record["kind"], record["state"]) == ("fpga-resolve", "fpga_loaded")
    assert assets.read_active(co.paths.product_root) == active_before
    assert co.plan_job_fpga(requirement, **kwargs)["decision"] == "reuse"
    assert co.switch_job_fpga(digest, requirement, api_transaction_id="d" * 32,
                              **kwargs)["decision"] == "reuse"
    assert loads == [digest]


def test_compatible_active_image_is_reused_without_any_load(tmp_path, monkeypatch):
    co, digest, loads, kwargs = _switch_fixture(tmp_path, monkeypatch, loaded_image="same")
    assert co.plan_job_fpga(REQ, **kwargs)["decision"] == "reuse"
    assert co.switch_job_fpga(digest, REQ, api_transaction_id="c" * 32, **kwargs)["decision"] == "reuse"
    assert loads == []


def test_busy_ppu_refuses_the_switch_before_any_pl_write(tmp_path, monkeypatch):
    co, digest, loads, kwargs = _switch_fixture(tmp_path, monkeypatch)

    def busy():
        raise RuntimeError("PPU_BUSY: Site active")
    co.quiescence_lease = busy
    with pytest.raises(engine.DeploymentError, match="b3_runtime_quiesce_denied"):
        co.switch_job_fpga(digest, REQ, api_transaction_id="c" * 32, **kwargs)
    assert loads == []
    assert json.loads(co.journal.path.read_text())["state"] == "fpga_load_denied"


@pytest.mark.parametrize(("outcome", "state"), [
    ({"result": "fpga_load_denied", "code": "SAFE_OFF_NOT_PROVEN"}, "fpga_load_denied"),
    ({"result": "fpga_identity_failed", "code": "IDENTITY_MISMATCH"}, "fpga_identity_failed"),
    ({"result": "recovery_required", "code": "DOWNLOAD_UNKNOWN"}, "recovery_required"),
    ({"result": "fpga_loaded", "asset_set_sha256": "f" * 64, "fpga_image_id": IMAGE_ID,
      "fpga_bin_sha256": "0" * 64, "identity": "IDENTITY_PASS"}, "recovery_required"),
])
def test_root_refusal_identity_failure_and_unknown_outcome_are_never_success(
        tmp_path, monkeypatch, outcome, state):
    co, digest, loads, kwargs = _switch_fixture(tmp_path, monkeypatch)
    co.root_bundle_loader = lambda sha: (loads.append(sha), outcome)[1]
    with pytest.raises(engine.DeploymentError):
        co.switch_job_fpga(digest, REQ, api_transaction_id="c" * 32, **kwargs)
    assert loads == [digest]  # never retried
    assert json.loads(co.journal.path.read_text())["state"] == state


def test_a_switch_whose_plan_changed_is_refused_without_loading(tmp_path, monkeypatch):
    co, _digest, loads, kwargs = _switch_fixture(tmp_path, monkeypatch)
    with pytest.raises(engine.DeploymentError, match="FPGA_RESOLUTION_CHANGED"):
        co.switch_job_fpga("e" * 64, REQ, api_transaction_id="c" * 32, **kwargs)
    with pytest.raises(engine.DeploymentError, match="FPGA_RESOLUTION_CHANGED:FPGA_IMAGE_INCOMPATIBLE"):
        co.switch_job_fpga(_digest, {"site_ids": [3], "operations": EPV},
                           api_transaction_id="c" * 32, **kwargs)
    assert loads == []
    record = json.loads(co.journal.path.read_text())
    assert (record["kind"], record["state"], record["error_code"]) == (
        "fpga-resolve", "fpga_load_denied", "fpga_resolution_changed")


def _counted_digests(monkeypatch):
    real, calls = assets._digest, []
    monkeypatch.setattr(assets, "_digest", lambda path: calls.append(path) or real(path))
    return calls


def test_one_request_hashes_each_file_once_and_the_next_request_hashes_again(tmp_path, monkeypatch):
    co, sha, *_ = fixture(tmp_path)
    product, calls = co.paths.product_root, _counted_digests(monkeypatch)
    plain = assets.fpga_library(product)
    without_proofs = len(calls)
    for _request in range(2):
        calls.clear()
        proofs: dict = {}
        assert assets.read_active(product, _proofs=proofs)["asset_set_sha256"] == sha
        assert assets.resolve_staged_fpga_handoff(product, sha, _proofs=proofs) == \
            assets.resolve_staged_fpga_handoff(product, sha, _proofs=proofs)
        assert assets.fpga_library(product, _proofs=proofs) == plain
        files = {path for path in (product / "assets/staged" / sha).rglob("*")
                 if path.is_file() and path.name != "b3-install.json"}
        assert set(calls) == files and len(calls) == len(files)
    # A caller without request proofs (switch, Root handoff, execution) is unchanged.
    calls.clear()
    assets.resolve_staged_fpga_handoff(product, sha)
    assert len(calls) == len(files) + 3 and without_proofs == 2 * len(files) + 3


@pytest.mark.parametrize("name", ["swd.bin", "swd.hwh", "image.json"])
def test_a_file_changed_inside_one_request_is_never_a_handoff(tmp_path, monkeypatch, name):
    """Same size and restored mtime, after its hash and before the handoff ends."""
    co, sha, *_, root = fixture(tmp_path)
    product, proofs = co.paths.product_root, {}
    assets.verify_staged(product, sha, _proofs=proofs)
    target, read_json = root / "payload/packages/custom-swd/fpga" / name, assets._json_file

    def change_before_last_read(path, **kwargs):
        value = read_json(path, **kwargs)
        if path.name == "image.json":
            before = target.stat()
            target.chmod(0o600)
            raw = target.read_bytes()
            target.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
            os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
            target.chmod(before.st_mode & 0o777)
        return value

    monkeypatch.setattr(assets, "_json_file", change_before_last_read)
    with pytest.raises(assets.AssetSetError, match="ASSET_HANDOFF_SET_CHANGED"):
        assets.resolve_staged_fpga_handoff(product, sha, _proofs=proofs)
    monkeypatch.setattr(assets, "_json_file", read_json)
    for later in (proofs, {}, None):                       # the same and every later request
        with pytest.raises(assets.AssetSetError, match="ASSET_SET_FILE_MISMATCH"):
            assets.resolve_staged_fpga_handoff(product, sha, _proofs=later)
    assert assets.fpga_library(product, _proofs={}) == []


def _copies(product, sha, count):
    """More stored Sets, as every used Bundle leaves one."""
    staged, names = product / "assets/staged", []
    for number in range(count):
        name = hashlib.sha256(b"copy %d" % number).hexdigest()
        shutil.copytree(staged / sha, staged / name)
        path = staged / name / "b3-install.json"
        receipt = json.loads(path.read_text())
        path.chmod(0o600)
        path.write_text(json.dumps({**receipt, "archive_sha256": name}))
        path.chmod(0o444)
        names.append(name)
    return names


def test_stored_sets_cost_no_hash_until_they_are_used(tmp_path, monkeypatch):
    """#2050: a status read hashed every stored Bundle and passed the 10 s limit."""
    co, sha, *_ = fixture(tmp_path)
    product = co.paths.product_root
    others = _copies(product, sha, 100)
    calls, proofs = _counted_digests(monkeypatch), {}
    assert assets.read_active(product, _proofs=proofs)["asset_set_sha256"] == sha
    listed = assets.fpga_library(product, verify={sha}, _proofs=proofs)
    assert {e["asset_set_sha256"]: e["verified"] for e in listed} == {sha: True, **dict.fromkeys(others, False)}
    assert calls and all(sha in path.parts for path in calls) and len(calls) == len(set(calls))
    # Same facts as the full check, apart from the word "verified".
    assert [{**e, "verified": True} for e in listed] == assets.fpga_library(product)
    # A changed byte in a stored Set: not seen by the list, refused at every use.
    target = next((product / "assets/staged" / others[0]).rglob("swd.bin"))
    target.chmod(0o600)
    target.write_bytes(target.read_bytes()[:-1] + b"?")
    assert others[0] in {e["asset_set_sha256"] for e in assets.fpga_library(product, verify={sha})}
    for use in (assets.verify_staged, assets.resolve_staged_fpga_handoff):
        with pytest.raises(assets.AssetSetError, match="ASSET_SET_FILE_MISMATCH"):
            use(product, others[0])
    assert others[0] not in {e["asset_set_sha256"] for e in assets.fpga_library(product)}


@pytest.mark.parametrize("manifest", ["", "[]", "{}", '{"packages": [1]}', '{"packages": [{"kind": "fpga-image"}]}'])
def test_a_set_with_an_unreadable_manifest_costs_only_itself(tmp_path, manifest):
    co, sha, *_ = fixture(tmp_path)
    product = co.paths.product_root
    bad, good = _copies(product, sha, 2)
    path = product / "assets/staged" / bad / "manifest.json"
    path.chmod(0o600)
    path.write_text(manifest)
    assert {e["asset_set_sha256"] for e in assets.fpga_library(product, verify={sha})} == {sha, good}


def test_a_job_never_resolves_to_a_damaged_catalogued_set(tmp_path, monkeypatch):
    """No Image in the Active Set: only catalogued Sets are hashed, and a damaged one is no choice."""
    real = assets.fpga_library
    co, sha, _loads, kwargs = _switch_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(assets, "fpga_library", real)
    product = co.paths.product_root
    kwargs["target"] = json.loads((product / "assets/staged" / sha / "manifest.json").read_text())["target"]
    _copies(product, sha, 5)
    calls = _counted_digests(monkeypatch)
    before = co.plan_job_fpga(REQ, **kwargs)
    assert len(before["library"]) == 6 and before["code"] != "FPGA_IMAGE_NOT_IN_LIBRARY"
    assert all(sha in path.parts for path in calls if "payload" in path.parts)
    target = next((product / "assets/staged" / sha).rglob("swd.bin"))
    target.chmod(0o600)
    target.write_bytes(target.read_bytes()[:-1] + b"?")
    after = co.plan_job_fpga(REQ, **kwargs)
    assert after["decision"] == "refuse" and sha not in {e["asset_set_sha256"] for e in after["library"]}


def test_request_proofs_never_accept_a_foreign_image_identity(tmp_path):
    co, sha, *_, root = fixture(tmp_path)
    receipt = json.loads((root / "b3-install.json").read_text())
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["target"]["fpga_part"] = "xc7z010clg400-1"     # self-consistent files, other device
    for path, value in (("manifest.json", manifest), ("b3-install.json", receipt)):
        (root / path).chmod(0o600)
        (root / path).write_text(json.dumps(value))
        receipt["manifest_sha256"] = hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest()
    with pytest.raises(assets.AssetSetError, match="ASSET_HANDOFF_FPGA_MANIFEST_INCOMPATIBLE"):
        assets.resolve_staged_fpga_handoff(co.paths.product_root, sha, _proofs={})


def _rewrite(root, change):
    """A stored Set whose own Manifest was changed after the installation."""
    path = root / "manifest.json"
    manifest = json.loads(path.read_text())
    package = next(p for p in manifest["packages"] if p["kind"] == "fpga-image")
    entry = next(f for f in package["files"] if f["path"].endswith("image.json"))
    change(root, manifest, package, entry)
    path.chmod(0o600)
    path.write_text(json.dumps(manifest))


def _outside(root, where):
    """A well-formed FPGA Manifest that does not belong to this Package."""
    where.parent.mkdir(parents=True, exist_ok=True)
    value = json.loads((root / "payload/packages/custom-swd/fpga/image.json").read_text())
    where.write_text(json.dumps({**value, "image_id": "OUTSIDE"}))
    return where


def _linked(root, manifest, package, entry):
    outside = _outside(root, root.parents[2] / "outside/image.json")
    (root / "payload/packages/custom-swd").chmod(0o755)
    (root / "payload/packages/custom-swd/link").symlink_to(outside.parent)
    entry["path"] = "payload/packages/custom-swd/link/image.json"


BAD_MANIFESTS = {
    "absolute": lambda r, m, p, e: e.update(path=str(_outside(r, r.parents[2] / "outside/image.json"))),
    "parent": lambda r, m, p, e: (_outside(r, r.parents[2] / "outside/image.json"),
                                  e.update(path="../../../outside/image.json")),
    "parent-inside-the-prefix": lambda r, m, p, e: (
        _outside(r, r.parents[2] / "outside/image.json"),
        e.update(path="payload/packages/custom-swd/../../../../../../outside/image.json")),
    "another-set": lambda r, m, p, e: (_outside(r, r.parent / ("f" * 64) / "image.json"),
                                       e.update(path="../" + "f" * 64 + "/image.json")),
    "another-package": lambda r, m, p, e: (_outside(r, r / "payload/packages/other/image.json"),
                                           e.update(path="payload/packages/other/image.json")),
    "linked-folder": _linked,
    # A separator on Windows only, but refused everywhere, as at the admission.
    "backslash-parent": lambda r, m, p, e: (
        _outside(r, r / "payload/packages/other/image.json"),
        e.update(path="payload/packages/custom-swd/..\\other\\image.json")),
    "backslash-inside": lambda r, m, p, e: e.update(path="payload/packages/custom-swd/fpga\\image.json"),
    "image-outside": lambda r, m, p, e: next(
        f for f in p["files"] if f["path"].endswith(".bin")).update(path="/etc/swd.bin"),
    "path-type": lambda r, m, p, e: e.update(path=7),
    "sha256": lambda r, m, p, e: e.update(sha256="nonsense"),
    "size": lambda r, m, p, e: e.update(size="big"),
    "negative-size": lambda r, m, p, e: e.update(size=-1),
    "entry-type": lambda r, m, p, e: p["files"].append("payload/packages/custom-swd/x.json"),
    "files-type": lambda r, m, p, e: p.update(files={}),
    "schema": lambda r, m, p, e: m.update(schema="plasma.ppu.bundle.v2"),
}


@pytest.mark.parametrize("kind", BAD_MANIFESTS)
def test_the_list_reads_nothing_outside_a_stored_set(tmp_path, monkeypatch, kind):
    """#2050: the light list must not follow a damaged Manifest out of its Set."""
    co, sha, *_ = fixture(tmp_path)
    product = co.paths.product_root
    bad, good = _copies(product, sha, 2)
    root = product / "assets/staged" / bad
    _rewrite(root, BAD_MANIFESTS[kind])
    read, read_json = [], assets._json_file
    monkeypatch.setattr(assets, "_json_file", lambda path, **kw: (read.append(path), read_json(path, **kw))[1])
    listed = assets.fpga_library(product, verify={sha})
    assert {e["asset_set_sha256"] for e in listed} == {sha, good}
    assert "OUTSIDE" not in {e["image_id"] for e in listed}
    assert [path for path in read if bad in str(path) or "outside" in str(path)] == [root / "manifest.json"]
    with pytest.raises(assets.AssetSetError):                      # every use still refuses it, as before
        assets.verify_staged(product, bad)


@pytest.mark.parametrize("name", ["..\\other\\image.json", "fpga\\link\\image.json", "fpga\\image.json"])
def test_a_backslash_is_refused_before_any_file_is_touched(tmp_path, monkeypatch, name):
    """The stored Manifest follows the path rule of the admission."""
    contract = load("ppu_path_contract", "ppu_unified_deployment.py")
    good, bad = "payload/packages/x/fpga/image.json", "payload/packages/x/" + name
    assert contract._safe_relative_path(good) and not contract._safe_relative_path(bad)
    monkeypatch.setattr(assets.os, "lstat", lambda path: pytest.fail(f"touched {path}"))
    with pytest.raises(assets.AssetSetError, match="ASSET_SET_FILE_DESCRIPTOR_INVALID"):
        assets._declared_file(tmp_path, "x", {"path": bad, "sha256": "0" * 64, "size": 1}, set())


def test_a_reparse_point_is_no_folder_of_a_set(tmp_path, monkeypatch):
    """Only the attribute is simulated here. The native Windows test is
    test_a_stored_manifest_never_leads_out_of_its_set."""
    co, sha, *_ = fixture(tmp_path)
    product, lstat = co.paths.product_root, os.lstat
    assert len(assets.fpga_library(product, verify=())) == 1

    def junction(path):
        info = lstat(path)
        if not str(path).endswith("custom-swd/fpga"):
            return info
        return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x410)

    monkeypatch.setattr(assets.os, "lstat", junction)
    assert assets.fpga_library(product, verify=()) == []
    with pytest.raises(assets.AssetSetError, match="ASSET_SET_PARENT_UNTRUSTED"):
        assets.verify_staged(product, sha)


def test_a_manifest_nested_too_deep_costs_only_its_own_set(tmp_path):
    co, sha, *_ = fixture(tmp_path)
    product = co.paths.product_root
    bad, good = _copies(product, sha, 2)
    path = product / "assets/staged" / bad / "manifest.json"
    path.chmod(0o600)
    path.write_text("[" * 60000)
    assert {e["asset_set_sha256"] for e in assets.fpga_library(product, verify={sha})} == {sha, good}
