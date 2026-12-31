"""Unified PLASMA OpenOCD Engine (ADR-0011, U1): compile/packaging identity split,
Manifest v3, repack without recompiling, verification and pins.
Host-only; no Docker, network, Z2, FPGA or hardware."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import struct
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
_SPEC = importlib.util.spec_from_file_location("plasma_openocd_runtime", ROOT / "scripts/openocd-runtime.py")
MODULE = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = MODULE
_SPEC.loader.exec_module(MODULE)
INPUTS = ROOT / "release/plasma-openocd-engine.json"
PINS = ROOT / "release/plasma-openocd-engine-artifacts.json"
UPSTREAM = "5088db4c9154ca833c6d558381074b33672e127a"


def _fake_elf(path: Path, machine: int = 62) -> None:
    header = bytearray(64)
    header[:4], header[4], header[5] = b"\x7fELF", 2, 1
    struct.pack_into("<H", header, 18, machine)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + b"fixture")
    path.chmod(0o755)


def _inject():
    spec = importlib.util.spec_from_file_location(
        "plasma_inject_test", ROOT / "scripts/ci/inject-plasma-openocd5088-native.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def fake_host(monkeypatch):
    monkeypatch.setattr(MODULE.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(MODULE, "_probe_openocd", lambda _p: (
        "0.12.0+dev", "Open On-Chip Debugger 0.12.0+dev-g5088db4c9-dirty (2026-10-21-21:26)"))
    monkeypatch.setattr(MODULE, "_ldd_dependencies", lambda _p: ["libc.so.6 => /lib/libc.so.6"])
    monkeypatch.setattr(MODULE, "_require_install_target", lambda arch: arch)


def _compile_dir(tmp_path: Path, *, inputs: Path = INPUTS, repo: Path = ROOT) -> Path:
    """A sealed compile fixture as build-plasma-openocd.sh + seal-compile write it."""
    directory = tmp_path / "compile"
    prefix = directory / "prefix"
    _fake_elf(prefix / "bin/openocd")
    scripts = prefix / "share/openocd/scripts"
    (scripts / "interface").mkdir(parents=True)
    (scripts / "target").mkdir(parents=True)
    (scripts / "target/stm32f1x.cfg").write_text("# upstream fixture\n", encoding="utf-8")
    (scripts / "interface/dummy.cfg").write_text("adapter driver dummy\n", encoding="utf-8")
    stated = MODULE.engine_build_inputs(inputs, architecture="x86_64", repo_root=repo)
    count, digest = MODULE._upstream_scripts_digest(scripts, exclude=set())
    compiled = {
        "schema": MODULE.COMPILE_SCHEMA, "architecture": "x86_64", **stated,
        "binary_sha256": MODULE._sha256(prefix / "bin/openocd"),
        "version_banner": "Open On-Chip Debugger 0.12.0+dev-g5088db4c9-dirty",
        "adapter_drivers": ["dummy", "linuxgpiod", "plasma_swd", "remote_bitbang"],
        "target_types": ["cortex_m"], "flash_drivers": ["stm32f1x"],
        "upstream_scripts": count, "upstream_scripts_sha256": digest,
        "integration_patch_sha256": "a" * 64, "toolchain_sha256": "b" * 64,
        "shared_library_dependencies": ["libc.so.6 => /lib/libc.so.6"],
        "host_denials": {"unowned_init": "PS_OWNER_SITE_NOT_SELECTED",
                         "site1_init": "PS_OWNER_SITE_LOCK_UNAVAILABLE"},
    }
    (directory / "compile.json").write_text(json.dumps(compiled), encoding="utf-8")
    return directory


def _package(tmp_path: Path, name: str, compile_dir: Path, **kwargs) -> dict:
    return MODULE.package_engine(compile_dir=compile_dir, inputs_path=kwargs.pop("inputs", INPUTS),
                                 output_dir=tmp_path / name, repo_root=kwargs.pop("repo", ROOT),
                                 **kwargs)


def test_inputs_pin_one_upstream_baseline_and_no_generic_engine_remains():
    spec = json.loads(INPUTS.read_text())
    assert spec["upstream"]["commit"] == UPSTREAM == _inject().OPENOCD_SHA
    assert spec["upstream"]["version"] == "0.12.0+dev"            # never labelled v0.12.0
    assert set(spec["upstream"]["submodules"]) == {"jimtcl"}
    flags = spec["compile"]["configure_flags"]
    for flag in ("--enable-dummy", "--enable-remote-bitbang", "--enable-linuxgpiod"):
        assert flag in flags
    assert spec["packaging"]["extra_scripts"] == {
        "target/plasma_stm32f103xl.cfg": "data/ic-support/target/plasma_stm32f103xl.cfg"}
    assert (ROOT / spec["packaging"]["admission"]).is_file()
    # ADR-0011 consolidation: one engine; the Generic build/pins/workflow are gone.
    for retired in ("scripts/build-openocd-runtime.sh", "release/openocd-engine-build.json",
                    "release/openocd-artifacts.json",
                    ".github/workflows/openocd-engine-reproducibility.yml",
                    ".github/workflows/swd-openocd5088-armv7-candidate.yml"):
        assert not (ROOT / retired).exists(), retired
    assert not hasattr(MODULE, "build_artifact")


def test_compile_identity_excludes_packaging_and_tracks_driver_source(tmp_path):
    base = MODULE.engine_build_inputs(INPUTS, architecture="armv7l")
    assert base == MODULE.engine_build_inputs(INPUTS, architecture="armv7l")
    native = base["build_inputs"]["native_driver"]
    assert set(native["files"]) == set(_inject().COPIES)
    other = json.loads(INPUTS.read_text())
    other["packaging"]["admission"] = "README.md"
    other["packaging"]["extra_scripts"] = {}
    other["qualification"] = {}
    changed = tmp_path / "inputs.json"
    changed.write_text(json.dumps(other))
    assert MODULE.engine_build_inputs(changed, architecture="armv7l") == base
    assert MODULE.engine_build_inputs(INPUTS, architecture="x86_64")["build_inputs_sha256"] \
        != base["build_inputs_sha256"]
    repo = tmp_path / "repo"
    for rel in ("software/native", "scripts/ci/inject-plasma-openocd5088-native.py",
                "scripts/build-plasma-openocd.sh"):
        source, target = ROOT / rel, repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        (shutil.copytree if source.is_dir() else shutil.copyfile)(source, target)
    same = MODULE.engine_build_inputs(INPUTS, architecture="armv7l", repo_root=repo)
    assert same["build_inputs_sha256"] == base["build_inputs_sha256"]
    driver = repo / "software/native/swd/plasma_swd_fifo_core.c"
    driver.write_text(driver.read_text() + "\n/* change */\n")
    moved = MODULE.engine_build_inputs(INPUTS, architecture="armv7l", repo_root=repo)
    assert moved["build_inputs_sha256"] != base["build_inputs_sha256"]
    assert moved["build_inputs"]["native_driver"]["source_identity"] != native["source_identity"]


def test_inputs_refuse_an_unlocked_baseline(tmp_path):
    spec = json.loads(INPUTS.read_text())
    spec["upstream"]["commit"] = "9ea7f3d647c8ecf6b0f1424002dfc3f4504a162c"
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(spec))
    with pytest.raises(MODULE.OpenOCDRuntimeArtifactError, match="source-locked"):
        MODULE.engine_build_inputs(bad, architecture="x86_64")
    spec = json.loads(INPUTS.read_text())
    spec["compile"]["images"]["x86_64"] = "docker.io/library/ubuntu:22.04"
    bad.write_text(json.dumps(spec))
    with pytest.raises(MODULE.OpenOCDRuntimeArtifactError, match="digest-pinned"):
        MODULE.engine_build_inputs(bad, architecture="x86_64")


def test_manifest_v3_separates_every_identity(tmp_path, fake_host):
    built = _package(tmp_path, "a", _compile_dir(tmp_path))
    artifact = Path(built["artifact"])
    detached = json.loads(Path(str(artifact) + ".manifest.json").read_text())
    for key in ("upstream_version", "upstream_commit", "plasma_driver_source_identity",
                "build_inputs_sha256", "target_arch", "binary_sha256", "scripts_sha256",
                "admission_sha256", "payload_sha256", "artifact_sha256", "engine_id",
                "adapter_driver", "driver_abi"):
        assert detached[key] == built[key] and built[key] not in (None, "")
    assert detached["upstream_version"] == "0.12.0+dev"
    assert detached["engine_id"] == f"0.12.0+dev-5088db4c9154-{detached['payload_sha256'][:16]}"
    assert (detached["adapter_driver"], detached["driver_abi"]) == ("plasma_swd", 5)
    assert detached["artifact_sha256"] == MODULE._sha256(artifact)
    assert set(detached["plasma_extensions"]) == {"target/plasma_stm32f103xl.cfg"}
    assert detached["admission_sha256"] == MODULE._sha256(
        ROOT / "scripts/z2/plasma_swd_site_admission.py")
    verified = MODULE.verify_artifact(artifact, extract_to=tmp_path / "v")
    assert "artifact_sha256" not in verified["manifest"]          # detached, never circular
    assert artifact.name == f"plasma-openocd-{detached['engine_id']}-linux-x86_64.tar.gz"


def test_identical_payload_gives_identical_bytes(tmp_path, fake_host):
    compile_dir = _compile_dir(tmp_path)
    a = _package(tmp_path, "a", compile_dir)
    b = _package(tmp_path, "b", compile_dir)
    assert a["artifact_sha256"] == b["artifact_sha256"] and a["engine_id"] == b["engine_id"]


@pytest.mark.parametrize("kind", ["admission", "cfg"])
def test_non_compile_change_repacks_the_same_binary_under_a_new_engine_id(tmp_path, fake_host, kind):
    compile_dir = _compile_dir(tmp_path)
    base = _package(tmp_path, "base", compile_dir)
    if kind == "admission":
        changed = tmp_path / "admission.py"
        changed.write_text((ROOT / "scripts/z2/plasma_swd_site_admission.py").read_text() + "# r2\n")
        repacked = _package(tmp_path, "new", compile_dir, admission=changed)
        moved = "admission_sha256"
    else:
        changed = tmp_path / "plasma_stm32f103xl.cfg"
        changed.write_text((ROOT / "data/ic-support/target/plasma_stm32f103xl.cfg").read_text() + "#\n")
        repacked = _package(tmp_path, "new", compile_dir,
                            extra_overrides={"target/plasma_stm32f103xl.cfg": changed})
        moved = "scripts_sha256"
    for same in ("binary_sha256", "build_inputs_sha256", "plasma_driver_source_identity"):
        assert repacked[same] == base[same]                       # nothing recompiled
    for diff in (moved, "payload_sha256", "engine_id", "artifact_sha256"):
        assert repacked[diff] != base[diff]


def test_stale_compile_cache_is_refused(tmp_path, fake_host):
    compile_dir = _compile_dir(tmp_path)
    compiled = json.loads((compile_dir / "compile.json").read_text())
    compiled["build_inputs"]["configure_flags"].append("--enable-ftdi")
    (compile_dir / "compile.json").write_text(json.dumps(compiled))
    with pytest.raises(MODULE.OpenOCDRuntimeArtifactError) as excinfo:
        _package(tmp_path, "x", compile_dir)
    assert excinfo.value.code == "OPENOCD_COMPILE_INPUTS_MISMATCH"


def test_packaging_never_modifies_or_shadows_official_scripts(tmp_path, fake_host):
    compile_dir = _compile_dir(tmp_path)
    (compile_dir / "prefix/share/openocd/scripts/target/stm32f1x.cfg").write_text("# edited\n")
    with pytest.raises(MODULE.OpenOCDRuntimeArtifactError, match="changed after sealing"):
        _package(tmp_path, "edited", compile_dir)
    compile_dir = _compile_dir(tmp_path / "2")
    spec = json.loads(INPUTS.read_text())
    spec["packaging"]["extra_scripts"] = {"target/stm32f1x.cfg": "data/ic-support/target/plasma_stm32f103xl.cfg"}
    shadow = tmp_path / "shadow.json"
    shadow.write_text(json.dumps(spec))
    with pytest.raises(MODULE.OpenOCDRuntimeArtifactError, match="plasma_ prefix"):
        _package(tmp_path, "shadow", compile_dir, inputs=shadow)


@pytest.mark.parametrize("member, message", [
    ("payload/libexec/plasma_swd_site_admission.py", "SHA-256 mismatch"),
    ("payload/share/openocd/scripts/target/stm32f1x.cfg", "SHA-256 mismatch"),
])
def test_tampered_v3_artifact_is_rejected(tmp_path, fake_host, member, message):
    built = _package(tmp_path, "a", _compile_dir(tmp_path))
    artifact = Path(built["artifact"])
    extracted = tmp_path / "x"
    with tarfile.open(artifact) as archive:
        archive.extractall(extracted)
    target = extracted / "plasma-openocd" / member
    target.write_text(target.read_text() + "# tamper\n")
    MODULE._write_reproducible_archive(extracted / "plasma-openocd", artifact.with_name("t.tar.gz"))
    forged = artifact.with_name("t.tar.gz")
    MODULE._write_sidecar(forged)
    with pytest.raises(MODULE.OpenOCDRuntimeArtifactError, match=message):
        MODULE.verify_artifact(forged, extract_to=tmp_path / "v")


def test_install_is_immutable_reusable_and_selects_nothing(tmp_path, fake_host):
    built = _package(tmp_path, "a", _compile_dir(tmp_path))
    product = tmp_path / "product"
    first = MODULE.install_artifact(Path(built["artifact"]), product_root=product)
    again = MODULE.install_artifact(Path(built["artifact"]), product_root=product)
    assert (first["reused"], again["reused"]) == (False, True)
    root = Path(first["engine_root"])
    assert root == product / "programming-engines/openocd" / built["engine_id"]
    assert (root / "libexec/plasma_swd_site_admission.py").is_file()
    assert (root / "share/openocd/scripts/target/plasma_stm32f103xl.cfg").is_file()
    assert not (product / "install/openocd-runtime.json").exists()   # no Generic receipt
    (root / "libexec/plasma_swd_site_admission.py").write_text("tampered\n")
    with pytest.raises(MODULE.OpenOCDPreinstallRefused):
        MODULE.install_artifact(Path(built["artifact"]), product_root=product)


def test_v3_pin_includes_the_binary(tmp_path, fake_host):
    built = _package(tmp_path, "a", _compile_dir(tmp_path))
    pins = {"artifacts": {"x86_64": {k: built[k] for k in (
        "engine_id", "payload_sha256", "build_inputs_sha256", "artifact_sha256", "binary_sha256")}}}
    path = tmp_path / "pins.json"
    path.write_text(json.dumps(pins))
    assert MODULE.check_pin(Path(built["artifact"]), sidecar=None, pins_path=path)["result"] == "PASS"
    pins["artifacts"]["x86_64"]["binary_sha256"] = "0" * 64
    path.write_text(json.dumps(pins))
    with pytest.raises(MODULE.OpenOCDRuntimeArtifactError, match="binary_sha256"):
        MODULE.check_pin(Path(built["artifact"]), sidecar=None, pins_path=path)


def test_registry_parsers():
    assert MODULE._parse_adapters("The following debug adapters are available:\n"
                                  "1: ftdi\n2: dummy\n3: plasma_swd\n") == ["dummy", "ftdi", "plasma_swd"]
    assert MODULE._parse_adapters("Licensed under GNU GPL v2\ndummy          { jtag }\n"
                                  "plasma_swd     { swd }\nshutdown command invoked\n") == [
        "dummy", "plasma_swd"]
    assert MODULE._parse_target_types("x\nPLASMA_TARGET_TYPES=cortex_m arm7tdmi\n") == [
        "arm7tdmi", "cortex_m"]
    assert MODULE._parse_target_types("PLASMA_TARGET_TYPES=aarch64\ncortex_m\n"
                                      "shutdown command invoked\n") == ["aarch64", "cortex_m"]
    drivers = "static const struct flash_driver * const flash_drivers[] = {\n\t&rp2xxx_flash,\n" \
              "\t&stm32f1x_flash,\n\tNULL,\n};\n"
    assert MODULE.flash_driver_registry(drivers) == ["rp2xxx", "stm32f1x"]


def test_repository_production_pin_tracks_armv7_and_historical_x86_is_well_formed():
    pins = json.loads(PINS.read_text())
    assert pins["schema"] == "plasma.openocd.unified-engine-artifact-pins.v1"
    for arch in ("x86_64", "armv7l"):
        pin = pins["artifacts"][arch]
        assert pin["engine_id"].startswith("0.12.0+dev-5088db4c9154-")
        assert pin["engine_id"].endswith(pin["payload_sha256"][:16])
        # x86 is historical qualification evidence, not a current product
        # compile identity or the independently pinned RPC test tool.
        for key in ("build_inputs_sha256", "binary_sha256", "artifact_sha256", "admission_sha256"):
            assert len(pin[key]) == 64
        if arch == "armv7l":
            assert pin["build_inputs_sha256"] == MODULE.engine_build_inputs(
                INPUTS, architecture=arch)["build_inputs_sha256"]
            assert pin["admission_sha256"] == MODULE._sha256(ROOT / "scripts/z2/plasma_swd_site_admission.py")


def test_consistently_forged_admission_still_fails_payload_identity(tmp_path, fake_host):
    built = _package(tmp_path, "a", _compile_dir(tmp_path))
    extracted = tmp_path / "x"
    with tarfile.open(built["artifact"]) as archive:
        archive.extractall(extracted)
    root = extracted / "plasma-openocd"
    (root / "payload/libexec/plasma_swd_site_admission.py").write_text("print('forged')\n")
    MODULE._write_internal_hashes(root)                            # attacker refreshes SUMS
    forged = tmp_path / "forged.tar.gz"
    MODULE._write_reproducible_archive(root, forged)
    MODULE._write_sidecar(forged)
    with pytest.raises(MODULE.OpenOCDRuntimeArtifactError, match="payload identity mismatch"):
        MODULE.verify_artifact(forged, extract_to=tmp_path / "v")


def test_xl_extension_lock_v2_binds_the_new_baseline_without_touching_v1():
    spec = json.loads(INPUTS.read_text())
    v2 = json.loads((ROOT / spec["qualification"]["xl_target_source_lock"]).read_text())
    v1 = json.loads((ROOT / "release/openocd-qualification/"
                     "stm32f103-xl-target-config-source-lock-v1.json").read_text())
    assert v2["source_commit"] == UPSTREAM and v1["source_commit"] != UPSTREAM
    assert v2["extension"]["sha256"] == v1["extension"]["sha256"] == MODULE._sha256(
        ROOT / "data/ic-support/target/plasma_stm32f103xl.cfg")       # extension byte-identical
    assert v2["reviewed_contract"] == v1["reviewed_contract"]          # 768/1024, 0x430, 2 banks
    assert v2["base_delta_from_v1"]["v1_git_blob_sha1"] == v1["base_target_config"]["git_blob_sha1"]
    assert v2["non_claims"]["catalog_level_promoted"] is False


def test_packaging_script_is_outside_the_compile_identity():
    stated = MODULE.engine_build_inputs(INPUTS, architecture="x86_64")["build_inputs"]
    assert stated["recipe_sha256"] == MODULE._sha256(ROOT / "scripts/build-plasma-openocd.sh")
    recipe = (ROOT / "scripts/build-plasma-openocd.sh").read_text()
    import re
    assert re.search(r"package-engine\s+--", recipe) is None       # never packages (compile only)
    package = (ROOT / "scripts/package-plasma-openocd.sh").read_text()
    assert '["compile"]["images"]["x86_64"]' in package             # pinned image zlib, not host


def test_archive_rejects_symlink_members(tmp_path: Path) -> None:
    artifact = tmp_path / "bad.tar.gz"
    with tarfile.open(artifact, "w:gz") as archive:
        root = tarfile.TarInfo("plasma-openocd")
        root.type, root.mode = tarfile.DIRTYPE, 0o755
        archive.addfile(root)
        link = tarfile.TarInfo("plasma-openocd/payload/bin/openocd")
        link.type, link.linkname, link.mode = tarfile.SYMTYPE, "/usr/bin/openocd", 0o755
        archive.addfile(link)
    Path(str(artifact) + ".sha256").write_text(
        f"{hashlib.sha256(artifact.read_bytes()).hexdigest()}  {artifact.name}\n")
    with pytest.raises(MODULE.OpenOCDRuntimeArtifactError, match="non-regular archive member"):
        MODULE.verify_artifact(artifact, extract_to=tmp_path / "verify")


def test_non_unified_artifact_is_refused_before_any_write(tmp_path, fake_host):
    """A retired Generic (schema 1/2) artifact is never installed: exit 3, no write."""
    built = _package(tmp_path, "a", _compile_dir(tmp_path))
    extracted = tmp_path / "x"
    with tarfile.open(built["artifact"]) as archive:
        archive.extractall(extracted)
    root = extracted / "plasma-openocd"
    manifest = json.loads((root / "runtime.json").read_text())
    manifest["schema_version"] = 2
    (root / "runtime.json").write_text(json.dumps(manifest))
    MODULE._write_internal_hashes(root)
    generic = tmp_path / "generic.tar.gz"
    MODULE._write_reproducible_archive(root, generic)
    MODULE._write_sidecar(generic)
    product = tmp_path / "product"
    with pytest.raises(MODULE.OpenOCDPreinstallRefused) as refused:
        MODULE.install_artifact(generic, product_root=product)
    assert refused.value.code == "OPENOCD_ENGINE_NOT_UNIFIED"
    assert not product.exists()


def test_z2_release_kit_carries_the_pinned_unified_armv7_engine() -> None:
    source = (ROOT / ".github/workflows/z2-ps-release.yml").read_text(encoding="utf-8")
    assert "plasma-openocd-engine:" in source and "openocd-runtime:\n" not in source
    assert "build-openocd-runtime.sh" not in source
    assert "name: plasma-openocd-engine-linux-armv7l\n" in source
    assert 'python "$root/scripts/openocd-runtime.py" verify' in source
    assert "release/plasma-openocd-engine-artifacts.json" in source


def test_product_code_never_reads_the_historical_generic_release_file() -> None:
    """ADR-0011 consolidation: release/openocd.json is frozen 0.12.0 research and
    historical-evidence identity only. Product, deployment and Catalog-provider
    code must take the OpenOCD identity from the Unified engine inputs."""
    offenders = []
    for base in ("software/python/plasma_web", "software/python/plasma_server",
                 "software/python/plasma_core", "utilities/plasmactl", "pl"):
        for path in (ROOT / base).rglob("*"):
            if path.is_file() and path.suffix in ("", ".py", ".sh"):
                if "release/openocd.json" in path.read_text(encoding="utf-8", errors="ignore"):
                    offenders.append(str(path.relative_to(ROOT)))
    for path in (*(ROOT / "scripts").glob("*.py"), *(ROOT / "ps").rglob("*.py")):
        if "release/openocd.json" in path.read_text(encoding="utf-8"):
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []
