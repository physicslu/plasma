"""OpenOCD engine identity, relocation, reuse and the pre-install rejection
contract (Gate 1 #1584). Host-only; no Docker, network, Z2 or hardware."""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from .test_openocd_runtime_artifact import BUILD_INPUTS, MODULE, SOURCE_COMMIT, _fake_prefix

ROOT = Path(__file__).resolve().parents[3]
PLASMACTL = ROOT / "utilities/plasmactl/backends/plasmactl-z2-ps"

_spec = importlib.util.spec_from_file_location("plasma_kit_openocd_identity",
                                               ROOT / "scripts/ppu-bootstrap-kit.py")
kit = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = kit
_spec.loader.exec_module(kit)


@pytest.fixture
def fake_host(monkeypatch):
    monkeypatch.setattr(MODULE.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(MODULE, "_probe_openocd",
                        lambda _p: ("0.12.0", "Open On-Chip Debugger 0.12.0"))
    monkeypatch.setattr(MODULE, "_ldd_dependencies", lambda _p: ["libc.so.6 => /lib/libc.so.6"])
    monkeypatch.setattr(MODULE, "_require_install_target", lambda arch: arch)


def _build(tmp_path: Path, name: str, *, marker: str | None = None, inputs=None) -> dict:
    prefix = _fake_prefix(tmp_path / name)
    if marker is not None:
        (prefix / "share/openocd/scripts/target/stm32f103xl.cfg").write_text(marker)
    return MODULE.build_artifact(prefix=prefix, output_dir=tmp_path / name / "out",
                                 version="0.12.0", source_commit=SOURCE_COMMIT,
                                 architecture="x86_64", build_inputs=inputs or BUILD_INPUTS)


def _engines(product: Path) -> Path:
    return product / "programming-engines" / "openocd"


def test_identity_separates_source_build_and_content(tmp_path, fake_host):
    built = _build(tmp_path, "a")
    manifest = MODULE.verify_artifact(Path(built["artifact"]), extract_to=tmp_path / "v")["manifest"]
    assert manifest["schema_version"] == 2 and manifest["relocatable"] is True
    assert "install_root" not in manifest                     # no fixed install path
    assert manifest["runtime_id"] == "0.12.0-9ea7f3d647c8"    # source identity (Catalog)
    assert manifest["engine_id"] == f"0.12.0-9ea7f3d647c8-{manifest['payload_sha256'][:16]}"
    assert manifest["build_inputs"] == BUILD_INPUTS
    assert Path(built["artifact"]).name == f"plasma-openocd-{manifest['engine_id']}-linux-x86_64.tar.gz"
    # Provenance never changes the content identity; content always does.
    other_inputs = _build(tmp_path, "b", inputs={**BUILD_INPUTS, "toolchain_sha256": "2" * 64})
    assert other_inputs["engine_id"] == built["engine_id"]
    assert other_inputs["build_inputs_sha256"] != built["build_inputs_sha256"]
    changed_cfg = _build(tmp_path, "c", marker="# extended bank\n")
    assert changed_cfg["engine_id"] != built["engine_id"]


@pytest.mark.parametrize("mutation,message", [
    (lambda m: m.update(engine_id="0.12.0-9ea7f3d647c8-" + "0" * 16), "engine_id does not match"),
    (lambda m: m.update(install_root="/opt/plasma/x"), "must be relocatable"),
    (lambda m: m.pop("relocatable"), "must be relocatable"),
    (lambda m: m["build_inputs"].update(prefix="/elsewhere"), "not hash-bound"),
])
def test_v2_identity_tampering_is_rejected(tmp_path, fake_host, mutation, message):
    built = _build(tmp_path, "a")
    root = tmp_path / "x"
    root.mkdir()
    import tarfile
    with tarfile.open(built["artifact"]) as archive:
        archive.extractall(root)
    manifest_path = root / "plasma-openocd/runtime.json"
    manifest = json.loads(manifest_path.read_text())
    mutation(manifest)
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    MODULE._write_internal_hashes(root / "plasma-openocd")
    tampered = tmp_path / "tampered.tar.gz"
    MODULE._write_reproducible_archive(root / "plasma-openocd", tampered)
    MODULE._write_sidecar(tampered)
    with pytest.raises(MODULE.OpenOCDRuntimeArtifactError, match=message):
        MODULE.verify_artifact(tampered, extract_to=tmp_path / "v2")


def test_a_different_build_installs_alongside_and_never_overwrites(tmp_path, fake_host):
    product = tmp_path / "product"
    legacy = _engines(product) / "0.12.0-9ea7f3d647c8"           # pre-#1584 install
    legacy.mkdir(parents=True)
    (legacy / "marker").write_text("legacy engine in use")
    first = _build(tmp_path, "a")
    second = _build(tmp_path, "b", marker="# changed upstream script\n")
    e1 = MODULE.install_artifact(Path(first["artifact"]), product_root=product)
    tree_1 = {p.relative_to(product): p.read_bytes() for p in _engines(product).rglob("*") if p.is_file()}
    e2 = MODULE.install_artifact(Path(second["artifact"]), product_root=product)
    assert e1["engine_id"] != e2["engine_id"]
    for relative, data in tree_1.items():                        # nothing earlier was touched
        assert (product / relative).read_bytes() == data
    assert (legacy / "marker").read_text() == "legacy engine in use"
    evidence = json.loads((product / "install/openocd-runtime.json").read_text())
    assert evidence["engine_id"] == e2["engine_id"] and evidence["relocatable"] is True
    assert evidence["binary"].startswith(str(_engines(product) / e2["engine_id"]))


def test_the_same_artifact_is_reused_without_rewriting_the_engine(tmp_path, fake_host):
    product = tmp_path / "product"
    built = _build(tmp_path, "a")
    MODULE.install_artifact(Path(built["artifact"]), product_root=product)
    engine = _engines(product) / built["engine_id"]
    before = {p: p.stat().st_mtime_ns for p in engine.rglob("*")}
    MODULE.install_artifact(Path(built["artifact"]), product_root=product)
    assert {p: p.stat().st_mtime_ns for p in engine.rglob("*")} == before


def test_tampered_installed_engine_is_a_preinstall_refusal_with_exit_3(tmp_path, fake_host, capsys):
    product = tmp_path / "product"
    built = _build(tmp_path, "a")
    MODULE.install_artifact(Path(built["artifact"]), product_root=product)
    target = _engines(product) / built["engine_id"] / "share/openocd/scripts/target/stm32f1x.cfg"
    target.write_text("# tampered\n")
    evidence_before = (product / "install/openocd-runtime.json").read_bytes()
    with pytest.raises(MODULE.OpenOCDPreinstallRefused) as refused:
        MODULE.install_artifact(Path(built["artifact"]), product_root=product)
    assert refused.value.code == "OPENOCD_INSTALLED_CONTENT_MISMATCH"
    assert (product / "install/openocd-runtime.json").read_bytes() == evidence_before
    rc = MODULE.main(["install", built["artifact"], "--product-root", str(product)])
    line = [l for l in capsys.readouterr().err.splitlines()
            if l.startswith(MODULE.PREINSTALL_REFUSAL_PREFIX)][-1]
    refusal = json.loads(line[len(MODULE.PREINSTALL_REFUSAL_PREFIX):])
    assert rc == 3 and refusal["mutation"] is False
    assert refusal["code"] == "OPENOCD_INSTALLED_CONTENT_MISMATCH"


def test_failure_after_a_write_is_never_a_preinstall_refusal(tmp_path, fake_host, monkeypatch):
    product = tmp_path / "product"
    built = _build(tmp_path, "a")

    def broken_probe(_path):
        raise MODULE.OpenOCDRuntimeArtifactError("probe failed")

    monkeypatch.setattr(MODULE, "_probe_openocd", broken_probe)
    with pytest.raises(MODULE.OpenOCDRuntimeArtifactError) as failed:
        MODULE.install_artifact(Path(built["artifact"]), product_root=product)
    assert not isinstance(failed.value, MODULE.OpenOCDPreinstallRefused)
    # A fresh target: the engine copy is a write, so the failure is exit 2.
    assert MODULE.main(["install", built["artifact"], "--product-root",
                        str(tmp_path / "fresh")]) == 2
    # Re-running against the already written engine changes nothing: exit 3.
    assert MODULE.main(["install", built["artifact"], "--product-root", str(product)]) == 3


def test_invalid_artifact_is_refused_before_any_write(tmp_path, fake_host):
    product = tmp_path / "product"
    built = _build(tmp_path, "a")
    Path(built["sidecar"]).write_text("0" * 64 + "  " + Path(built["artifact"]).name + "\n")
    with pytest.raises(MODULE.OpenOCDPreinstallRefused):
        MODULE.install_artifact(Path(built["artifact"]), product_root=product)
    assert not product.exists()


def test_pinned_identity_is_required_and_exact(tmp_path, fake_host):
    built = _build(tmp_path, "a")
    pins = tmp_path / "pins.json"
    pins.write_text(json.dumps({"artifacts": {}}))
    with pytest.raises(MODULE.OpenOCDRuntimeArtifactError, match="not pinned"):
        MODULE.check_pin(Path(built["artifact"]), sidecar=None, pins_path=pins)
    exact = {k: built[k] for k in ("engine_id", "payload_sha256", "build_inputs_sha256",
                                   "artifact_sha256")}
    pins.write_text(json.dumps({"artifacts": {"x86_64": exact}}))
    assert MODULE.check_pin(Path(built["artifact"]), sidecar=None, pins_path=pins)["result"] == "PASS"
    pins.write_text(json.dumps({"artifacts": {"x86_64": {**exact, "artifact_sha256": "f" * 64}}}))
    with pytest.raises(MODULE.OpenOCDRuntimeArtifactError, match="differs from the pinned"):
        MODULE.check_pin(Path(built["artifact"]), sidecar=None, pins_path=pins)


def test_repository_pin_file_shape():
    pins = json.loads((ROOT / "release/openocd-artifacts.json").read_text())
    assert pins["schema"] == "plasma.openocd.engine-artifact-pins.v1"
    for arch, pin in pins["artifacts"].items():
        assert arch in ("x86_64", "armv7l")
        assert re.fullmatch(r"0\.12\.0-9ea7f3d647c8-[0-9a-f]{16}", pin["engine_id"])
        for key in ("payload_sha256", "build_inputs_sha256", "artifact_sha256"):
            assert re.fullmatch(r"[0-9a-f]{64}", pin[key])
        assert pin["engine_id"].endswith(pin["payload_sha256"][:16])


def test_ldd_evidence_drops_per_process_load_addresses(monkeypatch):
    monkeypatch.setattr(MODULE.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a, 0, stdout="\tlinux-vdso.so.1 (0x41001000)\n\tlibc.so.6 => /lib/libc.so.6 (0x412c0000)\n"))
    assert MODULE._ldd_dependencies(Path("/x")) == ["linux-vdso.so.1", "libc.so.6 => /lib/libc.so.6"]


# --- plasmactl: exit 3 only without an earlier mutation --------------------------------
def _openocd_step(tmp_path: Path, tool_rc: int, *, mutated: int) -> subprocess.CompletedProcess:
    source = PLASMACTL.read_text(encoding="utf-8")
    function = re.search(r"\ninstall_or_reuse_openocd\(\) \{\n.*?\n\}\n", source, re.S).group(0)
    tool = tmp_path / "tool.py"
    tool.write_text(f"import sys\nsys.exit({tool_rc})\n")
    script = (f"set -euo pipefail\nsay() {{ :; }}\ndie() {{ exit 1; }}\nEXIT_PREINSTALL_REFUSED=3\n"
              f"preinstall_mutated={mutated}\nopenocd_artifact=/a.tar.gz\nopenocd_sidecar=\n"
              f"openocd_runtime_tool={tool}\nproduct_root=/opt/plasma\n{function}\n"
              "install_or_reuse_openocd\n")
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("tool_rc,mutated,expected", [(3, 0, 3), (3, 1, 2), (2, 0, 2), (1, 0, 1)])
def test_plasmactl_reports_exit_3_only_for_an_unmutated_refusal(tmp_path, tool_rc, mutated, expected):
    assert _openocd_step(tmp_path, tool_rc, mutated=mutated).returncode == expected


def test_plasmactl_marks_python_install_as_a_mutation():
    source = PLASMACTL.read_text(encoding="utf-8")
    python_step = re.search(r"\ninstall_or_reuse_python\(\) \{\n.*?\n\}\n", source, re.S).group(0)
    assert python_step.index("preinstall_mutated=1") < python_step.index('python3 "$python_runtime_tool"')


# --- kit tool: only a structured, unmutated refusal becomes exit 3 ---------------------
def _refusal(**overrides) -> str:
    body = {"component": "openocd-runtime", "code": "OPENOCD_INSTALLED_CONTENT_MISMATCH",
            "mutation": False, "message": "content mismatch", **overrides}
    return "noise\n" + kit.PREINSTALL_REFUSAL_PREFIX + json.dumps(body) + "\n"


@pytest.mark.parametrize("output,accepted", [
    (_refusal(), True),
    (_refusal(mutation=True), False),
    (_refusal(component="python-runtime"), False),
    (_refusal(code="bad code"), False),
    ("no structured line\n", False),
    (kit.PREINSTALL_REFUSAL_PREFIX + "{not json\n", False),
])
def test_kit_accepts_only_a_structured_unmutated_refusal(output, accepted):
    assert (kit._structured_preinstall_refusal(output) is not None) is accepted


def test_kit_maps_plasmactl_exit_3_to_its_preinstall_exit(tmp_path):
    product = tmp_path / "opt"
    (product / "install").mkdir(parents=True)
    (product / "install/last-install.json").write_text("{}")
    fields = {name: tmp_path / name for name in kit.VerifiedKit.__dataclass_fields__}
    fake = kit.VerifiedKit(**{**fields, "release_id": "0.2.1-x", "kit_sha256": "a" * 64})

    def install(stdout: str, rc: int = 3):
        return kit.install_verified_kit(
            fake, gateway_host="192.168.2.99", ppu_id="z2", facility_id="lab",
            display_name="z2", product_root=product, api_transaction_id=None,
            runner=lambda argv, **_k: subprocess.CompletedProcess(argv, rc, stdout=stdout))

    with pytest.raises(kit.KitPreinstallRefused, match="OPENOCD_INSTALLED_CONTENT_MISMATCH"):
        install(_refusal())
    for unproven in (_refusal(mutation=True), "exit 3 without a structured refusal\n"):
        with pytest.raises(kit.BootstrapKitError) as failed:
            install(unproven)
        assert not isinstance(failed.value, kit.KitPreinstallRefused)


# --- upstream integrity and extension naming ----------------------------------------
def test_plasma_extensions_are_prefixed_source_locked_and_checked_against_upstream():
    build = json.loads((ROOT / "release/openocd-engine-build.json").read_text())
    extras = build["build_environment"]["extra_scripts"]
    assert extras == {"target/plasma_stm32f103xl.cfg": "data/ic-support/target/plasma_stm32f103xl.cfg"}
    for installed, source in extras.items():
        assert Path(installed).name.startswith("plasma_")
        assert (ROOT / source).is_file()
    lock = json.loads((ROOT / "release/openocd-qualification/"
                       "stm32f103-xl-target-config-source-lock-v1.json").read_text())
    assert lock["extension"]["repository_path"] == "data/ic-support/target/plasma_stm32f103xl.cfg"
    assert lock["extension"]["installed_path"] == "tcl/target/plasma_stm32f103xl.cfg"
    import hashlib
    data = (ROOT / lock["extension"]["repository_path"]).read_bytes()
    assert hashlib.sha256(data).hexdigest() == lock["extension"]["sha256"]   # content unchanged
    script = (ROOT / "scripts/build-openocd-runtime.sh").read_text()
    for check in ("UPSTREAM_INTEGRITY_FAILED", "upstream script modified",
                  "upstream script missing", "extension shadows upstream",
                  "extension without plasma_ prefix", "unexpected non-upstream script"):
        assert check in script
    # The old name is no longer shipped; the adapter still accepts it.
    assert not (ROOT / "data/ic-support/target/stm32f103xl.cfg").exists()
