"""Unified engine install identity and the pre-install rejection contract
(#1584, ADR-0011). Host-only; no Docker, network, Z2 or hardware."""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from .test_plasma_openocd_engine_v3 import MODULE, _compile_dir, _package, fake_host  # noqa: F401
from .ppu_control_plane_fixture import staged_control_plane

ROOT = Path(__file__).resolve().parents[3]
PLASMACTL = ROOT / "utilities/plasmactl/backends/plasmactl-z2-ps"

_spec = importlib.util.spec_from_file_location("plasma_kit_openocd_identity",
                                               staged_control_plane() / "ppu-bootstrap-kit.py")
kit = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = kit
_spec.loader.exec_module(kit)


def _build(tmp_path: Path, name: str) -> dict:
    return _package(tmp_path, name, _compile_dir(tmp_path / name))


def _engines(product: Path) -> Path:
    return product / "programming-engines" / "openocd"


def test_a_different_engine_installs_alongside_and_never_overwrites(tmp_path, fake_host):
    product = tmp_path / "product"
    first = _build(tmp_path, "a")
    MODULE.install_artifact(Path(first["artifact"]), product_root=product)
    tree = {p.relative_to(product): p.read_bytes()
            for p in (_engines(product) / first["engine_id"]).rglob("*") if p.is_file()}
    other = _package(tmp_path, "b", _compile_dir(tmp_path / "b"),
                     admission=ROOT / "README.md")
    assert other["engine_id"] != first["engine_id"]
    MODULE.install_artifact(Path(other["artifact"]), product_root=product)
    for relative, data in tree.items():
        assert (product / relative).read_bytes() == data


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
    with pytest.raises(MODULE.OpenOCDPreinstallRefused) as refused:
        MODULE.install_artifact(Path(built["artifact"]), product_root=product)
    assert refused.value.code == "OPENOCD_INSTALLED_CONTENT_MISMATCH"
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
    Path(built["artifact"] + ".sha256").write_text(
        "0" * 64 + "  " + Path(built["artifact"]).name + "\n")
    with pytest.raises(MODULE.OpenOCDPreinstallRefused):
        MODULE.install_artifact(Path(built["artifact"]), product_root=product)
    assert not product.exists()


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


def test_plasmactl_leaves_python_activation_to_the_deployment_coordinator():
    source = PLASMACTL.read_text(encoding="utf-8")
    python_step = re.search(r"\ninstall_or_reuse_python\(\) \{\n.*?\n\}\n", source, re.S).group(0)
    activation = re.search(r"\nactivate_release\(\) \{\n.*?\n\}\n", source, re.S).group(0)
    assert 'python3 "$python_runtime_tool"' not in python_step
    assert 'args+=(--python-artifact "$python_artifact")' in activation
    assert activation.index('args+=(--python-artifact "$python_artifact")') < activation.index(
        'python3 "$deployment_tool" "${args[@]}"')


# --- kit tool: only a structured, unmutated refusal becomes exit 3 ---------------------
def _refusal(**overrides) -> str:
    body = {"component": "openocd-runtime", "code": "OPENOCD_INSTALLED_CONTENT_MISMATCH",
            "mutation": False, "message": "content mismatch", **overrides}
    return "noise\n" + kit.PREINSTALL_REFUSAL_PREFIX + json.dumps(body) + "\n"


@pytest.mark.parametrize("output,accepted", [
    (_refusal(), True),
    (_refusal(component="os-provisioning", code="OS_PREFLIGHT_REFUSED"), True),
    (_refusal(component="os-provisioning", mutation=True), False),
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
    with pytest.raises(kit.KitPreinstallRefused, match="OS_PREFLIGHT_REFUSED"):
        install(_refusal(component="os-provisioning", code="OS_PREFLIGHT_REFUSED"))
    for unproven in (_refusal(mutation=True), "exit 3 without a structured refusal\n"):
        with pytest.raises(kit.BootstrapKitError) as failed:
            install(unproven)
        assert not isinstance(failed.value, kit.KitPreinstallRefused)
