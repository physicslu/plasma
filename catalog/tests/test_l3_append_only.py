"""L3 records are append only (ADR-0002, "ICPN Database Independence").

Every added record here is synthetic: it exercises the rules only and is not a
physical result. The trees are temporary copies of the committed Catalog.
"""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from catalog.catalog_engineering_repository import publish_product_catalog, validate_accepted_catalog_delta
from catalog.qualification import family_ready, physical_compatibility
from plasma_web.catalog_product_projection import _configuration
from plasma_web.device_catalog import DeviceCatalogIntegrityError

ROOT = Path(__file__).resolve().parents[2]
L3 = "release/physical-compatibility/l3-configurations-v2.json"
ACCEPTED = "data/device-catalog/production/accepted/stmicroelectronics/stm32f1.json"
FOLDER = "docs/evidence/synthetic-l3-test"


def _runtime():
    spec = importlib.util.spec_from_file_location(
        "l3_append_runtime", ROOT / "controller/packaging/tools/control-station-runtime.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


RUNTIME = _runtime()


def _dump(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False) + "\n").encode()


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _blob(raw: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(raw) + raw, usedforsecurity=False).hexdigest()


def _loaded(case, name):
    return case["fpga"][name]["status"]["inventory"]["components"][0]["loaded_image"]


def _addition(root: Path, change=None) -> dict[str, bytes]:
    """Files of one complete synthetic addition; ``change`` breaks one thing."""
    document = json.loads((root / L3).read_bytes())
    old = document["configurations"][0]
    new = copy.deepcopy(old)
    source, engine = old["provenance"], new["engine"]
    new["configuration_id"] = "synthetic-new-combination"
    engine.update(engine_id="synthetic-engine", openocd_binary_sha256="b" * 64, fpga_image_id="synthetic-image")
    selection = json.loads((root / source["engine_selection"]).read_bytes())
    selection["engine_selection"].update(engine_id="synthetic-engine", binary_sha256="b" * 64)
    capture = b"synthetic capture\n"
    selection["extracted_from"].update(path=FOLDER + "/capture.txt", sha256=_sha(capture))
    run = json.loads((root / old["evidence"][0]["path"]).read_bytes())
    batch = json.loads((root / source["batch"]).read_text().replace(run["receipt"]["job_id"], "synthetic-job"))
    run["receipt"]["job_id"] = "synthetic-job"
    status = {
        "identity": {"device_id": new["ppu_site"]["device_id"]},
        "runtime": {"git_sha": engine["runtime_sha"], "release_id": engine["runtime_release"]},
        "deployment": {"transaction_id": "synthetic-deployment", "state": "succeeded"},
        "runtime_deployment": {"api_transaction_id": "synthetic-runtime"},
        "inventory": {"components": [{"id": "fpga-image", "loaded_image": {
            "status": "IMAGE", "image_id": "synthetic-image", "firmware_sha256": "c" * 64, "boot_id": "boot"}}]},
    }
    case = {
        "document": document, "new": new, "selection": selection, "batch": batch, "run": run,
        "fpga": {"before": {"captured_at": batch["batch"]["created_at"], "status": status},
                 "after": {"captured_at": batch["batch"]["finished_at"], "status": copy.deepcopy(status)}},
        "accepted": json.loads((root / ACCEPTED).read_bytes()), "old_receipt": False, "last": None,
    }
    case["direct"] = next(row for row in case["accepted"] if row[0].get("ppu_readiness_source") == "DIRECT_HIL")
    if change:
        change(case)
    files = {f"{FOLDER}/{name}.json": _dump(case[name]) for name in ("selection", "batch", "run", "fpga")}
    files[FOLDER + "/capture.txt"] = capture
    provenance = new["provenance"]
    for field, name in (("engine_selection", "selection"), ("batch", "batch"), ("fpga_state", "fpga")):
        path = f"{FOLDER}/{name}.json"
        provenance.update({field: path, field + "_sha256": _sha(files[path])})
    if not case["old_receipt"]:
        new["evidence"] = [{"path": FOLDER + "/run.json", "sha256": _sha(files[FOLDER + "/run.json"])}]
    document["configurations"].append(new)
    result, proof, _ = case["direct"]
    result["verified_configurations"].append(_configuration(new))
    if case["last"]:
        case["last"](case)
    files[L3] = _dump(document)
    proof["data"][L3] = _blob(files[L3])
    files[ACCEPTED] = _dump(case["accepted"])
    return files


@pytest.fixture(scope="module")
def committed(tmp_path_factory):
    root = tmp_path_factory.mktemp("l3") / "before"
    root.mkdir()
    RUNTIME._export_canonical_catalog(ROOT, root)
    return root


def _candidate(committed: Path, target: Path, files: dict[str, bytes]) -> Path:
    shutil.copytree(committed, target, copy_function=os.link)
    # The exporter keeps the proved old bytes that accepted results still name.
    old = (committed / L3).read_bytes()
    files = {**files, f".catalog-engine-pin-history/{_blob(old)}": old}
    for path, raw in files.items():
        (target / path).parent.mkdir(parents=True, exist_ok=True)
        (target / path).unlink(missing_ok=True)  # Never write through the hard link.
        (target / path).write_bytes(raw)
    return target


def _validate(committed: Path, candidate: Path):
    manifest = RUNTIME.CATALOG_MANIFEST_RELATIVE
    changed = {p.relative_to(candidate).as_posix() for p in (candidate / FOLDER).iterdir()} | {L3}
    return validate_accepted_catalog_delta(committed / manifest, candidate / manifest, changed)


def test_a_complete_addition_changes_only_its_own_result(tmp_path, monkeypatch) -> None:
    """Through a real commit: exporter, history proof, delta check, publication."""
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "--quiet", "--shared", str(ROOT), str(repo)], check=True, timeout=120)

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), "-c", "user.name=Catalog regression",
             "-c", "user.email=catalog-regression@example.invalid", *args], text=True, timeout=120).strip()

    base = git("rev-parse", "HEAD")
    for path, raw in _addition(repo).items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_bytes(raw)
    git("add", "-A")
    git("commit", "-qm", "Synthetic L3 addition")
    report = RUNTIME.validate_catalog_delta(repo, base)
    assert (report["qualified"], report["unchanged"]) == ([], 6996)
    exported = tmp_path / "exported"
    exported.mkdir()
    RUNTIME._export_canonical_catalog(repo, exported)
    for module, default in ((physical_compatibility, "get_default_physical_compatibility_registry"),
                            (family_ready, "get_default_family_ready_registry")):
        # Publish from the synthetic tree, without touching the shared caches.
        monkeypatch.setattr(module, "default_runtime_evidence_root", lambda: exported)
        monkeypatch.setattr(module, default, getattr(module, default).__wrapped__)
    assert publish_product_catalog(exported / RUNTIME.CATALOG_MANIFEST_RELATIVE,
                                   tmp_path / "product.sqlite3", actor="engineering-publisher")


def _set(*path, **values):
    def change(case):
        node = case
        for key in path:
            node = node[key]
        node.update(values)
    return change


def _both(**values):
    return lambda case: [_loaded(case, name).update(values) for name in ("before", "after")]


def _last(action):
    return lambda case: case.update(last=action)


APPEND = "append only"
IMAGE = "loaded FPGA Image does not match"
CHANGED = "changed during the Batch"
RECEIPT = "receipt identity"
ONLY_NEW = "changes more than its new record"


@pytest.mark.parametrize(("change", "reason"), [
    pytest.param(_last(lambda c: c["document"]["configurations"][0]["engine"].update(engine_id="other")),
                 APPEND, id="old-record-changed"),
    pytest.param(_last(lambda c: c["document"]["configurations"].pop(0)), APPEND, id="old-record-deleted"),
    pytest.param(_last(lambda c: c["document"]["configurations"].reverse()), APPEND, id="new-record-first"),
    pytest.param(_last(lambda c: c["new"]["provenance"].pop("fpga_state")),
                 "FPGA Image evidence required", id="no-fpga-evidence"),
    pytest.param(_both(image_id="other"), IMAGE, id="another-image"),
    pytest.param(_both(status="UNKNOWN"), IMAGE, id="image-not-loaded"),
    pytest.param(_both(firmware_sha256=None), IMAGE, id="no-image-sha256"),
    pytest.param(lambda c: [c["fpga"][n]["status"]["identity"].update(device_id="other")
                            for n in ("before", "after")], IMAGE, id="another-ppu"),
    pytest.param(lambda c: _loaded(c, "after").update(firmware_sha256="d" * 64), CHANGED, id="image-replaced"),
    pytest.param(lambda c: _loaded(c, "after").update(boot_id="other"), CHANGED, id="ppu-restarted"),
    pytest.param(_set("fpga", "after", "status", "deployment", transaction_id="other"),
                 CHANGED, id="same-image-reloaded"),
    pytest.param(lambda c: c["batch"]["batch"].update(resource_activation={
        c["new"]["provenance"]["manager_alias"]: {"fpga_load": True}}), CHANGED, id="batch-activated-resources"),
    pytest.param(lambda c: c["fpga"].pop("after"), "one loaded FPGA Image", id="no-status-after"),
    pytest.param(lambda c: c["fpga"]["before"].update(captured_at=c["batch"]["batch"]["finished_at"]),
                 "not captured before and after", id="status-too-late"),
    pytest.param(_set("selection", "engine_selection", engine_id="other"),
                 "engine selection", id="another-engine"),
    pytest.param(_set("run", "receipt", job_id="other"), RECEIPT, id="another-job"),
    pytest.param(_set("run", "receipt", safe_off=False), RECEIPT, id="no-safe-off"),
    pytest.param(lambda c: c.update(old_receipt=True), "one receipt cannot prove two", id="old-receipt-reused"),
    pytest.param(_last(lambda c: c["direct"][0]["programming"].update(programming_profile_id="other")),
                 ONLY_NEW, id="other-field-changed"),
    pytest.param(_last(lambda c: c["direct"][0]["verified_configurations"].pop(0)),
                 ONLY_NEW, id="old-configuration-dropped"),
])
def test_an_incomplete_or_rewriting_addition_is_refused(committed, tmp_path, change, reason) -> None:
    candidate = _candidate(committed, tmp_path / "after", _addition(committed, change))
    with pytest.raises(DeviceCatalogIntegrityError, match=reason):
        _validate(committed, candidate)


def test_another_change_of_the_l3_reader_stays_refused(tmp_path) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "--quiet", "--shared", str(ROOT), str(repo)], check=True, timeout=120)
    reader = repo / "catalog/qualification/physical_compatibility.py"
    reader.write_text(reader.read_text() + "# another change\n")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    base = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    subprocess.run([*git, "commit", "-qam", "Synthetic reader change"], check=True)
    with pytest.raises(RUNTIME.RuntimePackagingError, match="unproved Exact ownership"):
        RUNTIME.validate_catalog_delta(repo, base)


def test_the_unchanged_addition_passes_the_same_check(committed, tmp_path) -> None:
    candidate = _candidate(committed, tmp_path / "after", _addition(committed))
    assert _validate(committed, candidate)["unchanged"] == 6996


def test_an_invented_old_l3_file_is_refused(committed, tmp_path) -> None:
    files = _addition(committed)
    accepted = json.loads(files[ACCEPTED])
    family = next(row for row in accepted if row[0].get("ppu_readiness_source") == "FAMILY_DERIVED")
    family[1]["data"][L3] = "0" * 40
    files[ACCEPTED] = _dump(accepted)
    with pytest.raises(DeviceCatalogIntegrityError, match="source lock drift|historical|ancestry|custody"):
        _validate(committed, _candidate(committed, tmp_path / "after", files))
