from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from .ppu_control_plane_fixture import release_with_root_code, verify_real_control_plane
from .ppu_control_plane_fixture import staged_control_plane

ROOT = Path(__file__).resolve().parents[3]
Z2_BACKEND = ROOT / "utilities" / "plasmactl" / "backends" / "plasmactl-z2-ps"
BOOTSTRAP_KIT = staged_control_plane() / "ppu-bootstrap-kit.py"
BOOTSTRAP_DEPLOYMENT = staged_control_plane() / "ppu-bootstrap-deployment.py"
Z2_RELEASE = ROOT / ".github" / "workflows" / "z2-ps-release.yml"

SPEC = importlib.util.spec_from_file_location(
    "ppu_bootstrap_deployment_qualification", BOOTSTRAP_DEPLOYMENT
)
assert SPEC and SPEC.loader
deployment = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = deployment
SPEC.loader.exec_module(deployment)
KIT_SPEC = importlib.util.spec_from_file_location("ppu_bootstrap_kit_api_correlation", BOOTSTRAP_KIT)
assert KIT_SPEC and KIT_SPEC.loader
kit_tool = importlib.util.module_from_spec(KIT_SPEC)
sys.modules[KIT_SPEC.name] = kit_tool
KIT_SPEC.loader.exec_module(kit_tool)


class QualificationInstallPaths:
    def __init__(self, *, product_root, config_root, state_root, log_root, systemd_root):
        self.product_root = Path(product_root)
        self.config_root = Path(config_root)
        self.state_root = Path(state_root)
        self.log_root = Path(log_root)
        self.systemd_root = Path(systemd_root)

    @property
    def releases_root(self) -> Path:
        return self.product_root / "releases"

    @property
    def current(self) -> Path:
        return self.product_root / "current"


class QualificationInstaller:
    InstallPaths = QualificationInstallPaths

    def __init__(self, previous: Path | None):
        self.previous = previous
        self.real_health_calls = 0

    def verify_release(self, artifact, *, sidecar, extract_to):
        Path(extract_to).mkdir(parents=True)
        return SimpleNamespace(release_id="1.2.3-cccccccccccc", archive_sha256="d" * 64,
                               git_sha="c" * 40, root=release_with_root_code(extract_to))

    def verify_control_plane(self, verified):
        return verify_real_control_plane(verified)

    def stop_python_consumers(self, paths):
        return None

    def _systemctl(self, *args):
        if args[:2] == ("enable", "--no-reload"):
            wants = self.systemd_root / "multi-user.target.wants"
            wants.mkdir(exist_ok=True)
            for name in args[2:]:
                link = wants / name
                link.unlink(missing_ok=True)
                link.symlink_to("../" + name)
        return None

    def validate_plasma_python(self, path, *, product_root):
        return SimpleNamespace(path=path, version="3.12.13", architecture="armv7l", releaselevel="final")

    def _require_target_baseline(self):
        return None

    def _previous_current(self, current):
        return self.previous

    def _copy_release(self, verified, target, *, in_use=False, proofs=None):
        Path(target).mkdir(parents=True, exist_ok=True)

    def _health_ready(self, host):
        self.real_health_calls += 1
        return {"ok": True, "gateway": "alive", "execution": "ready"}

    def install_release(self, verified, **kwargs):
        try:
            kwargs["health_check"](kwargs["gateway_host"])
        except Exception as exc:
            kwargs["on_rollback"]()
            raise RuntimeError(
                f"activation failed and previous configuration/release was restored: {exc}"
            ) from exc
        raise AssertionError("qualification health-check injection did not fire")


def _qualification_request(tmp_path: Path):
    artifact = tmp_path / "release.tar.gz"
    sidecar = tmp_path / "release.tar.gz.sha256"
    python = tmp_path / "opt" / "plasma" / "python" / "3.12.13" / "bin" / "python3"
    artifact.write_bytes(b"artifact")
    sidecar.write_text("sidecar", encoding="utf-8")
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("python", encoding="utf-8")
    return deployment.DeploymentRequest(
        release_artifact=artifact,
        sidecar=sidecar,
        plasma_python=python,
        gateway_host="192.168.2.99",
        ppu_id="z2-hil",
        facility_id="lab",
        display_name="PYNQ-Z2 HIL",
        qualification_fail_health_check=True,
    )


def _qualification_coordinator(tmp_path: Path, installer: QualificationInstaller):
    installer.systemd_root = tmp_path / "etc" / "systemd" / "system"
    return deployment.DeploymentCoordinator(
        paths=deployment.DeploymentPaths(
            bootstrap_state_root=tmp_path / "bootstrap",
            product_root=tmp_path / "opt" / "plasma",
            config_root=tmp_path / "etc" / "plasma",
            runtime_state_root=tmp_path / "var" / "lib" / "plasma",
            log_root=tmp_path / "var" / "log" / "plasma",
            systemd_root=tmp_path / "etc" / "systemd" / "system",
            root_lock_dir=tmp_path / "run" / "plasma-z2-swd05",
            reload_fence=tmp_path / "run" / "lock" / "plasma-mmio.lock",
            legacy_root_entry=tmp_path / "libexec" / "z2-path2-root-entry",
        ),
        installer=installer,
        transaction_id_factory=lambda: "qualification-tx",
        runtime_restart_quiesce=lambda: {"token": "quiesce-test", "ttl_s": 60},
    )


def test_z2_backend_routes_activation_through_durable_coordinator():
    source = Z2_BACKEND.read_text(encoding="utf-8")
    assert "PLASMA_Z2_BOOTSTRAP_DEPLOYMENT" in source
    assert "ppu-bootstrap-deployment.py" in source
    assert 'python3 "$deployment_tool" "${args[@]}"' in source
    assert 'python3 "$ppu_installer" "${args[@]}"' not in source
    assert '--installer "$ppu_installer"' in source
    assert '--product-root "$product_root"' in source
    assert '--api-transaction-id) ' in source
    assert 'args+=(--api-transaction-id "$api_transaction_id")' in source


def test_kit_propagates_api_id_to_existing_plasmactl_without_new_installer(tmp_path: Path):
    product = tmp_path / "product"
    evidence = product / "install" / "last-install.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text('{"result":"PASS","release_id":"v1"}', encoding="utf-8")
    kit = kit_tool.VerifiedKit(
        root=tmp_path, release_id="v1", kit_sha256="d" * 64,
        ppu_artifact=tmp_path / "ppu.tar.gz", ppu_sidecar=tmp_path / "ppu.sha256",
        python_artifact=tmp_path / "python.tar.gz", python_sidecar=tmp_path / "python.sha256",
        openocd_artifact=tmp_path / "openocd.tar.gz", openocd_sidecar=tmp_path / "openocd.sha256",
        plasmactl=tmp_path / "plasmactl",
    )
    commands = []

    def runner(argv, **kwargs):
        commands.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="")

    result = kit_tool.install_verified_kit(
        kit, gateway_host="127.0.0.1", ppu_id="ppu-01", facility_id="lab",
        display_name="PPU", product_root=product, runner=runner,
        api_transaction_id="f" * 32,
    )
    assert result["result"] == "PASS"
    assert commands[0][-2:] == ["--api-transaction-id", "f" * 32]
    # Update (deploy) carries the verified Python artifact so its installed
    # tree is re-proved, reused or repaired (DEP-B B06-04).
    assert commands[0][2] == "deploy"
    python_args = commands[0].index("--python-artifact")
    assert commands[0][python_args:python_args + 4] == [
        "--python-artifact", str(kit.python_artifact), "--python-sidecar", str(kit.python_sidecar)]
    kit_tool.install_verified_kit(
        kit, gateway_host="127.0.0.1", ppu_id="ppu-01", facility_id="lab",
        display_name="PPU", product_root=product, runner=runner,
    )
    assert "--api-transaction-id" not in commands[1]
    with pytest.raises(kit_tool.BootstrapKitError, match="API transaction identity"):
        kit_tool.install_verified_kit(
            kit, gateway_host="127.0.0.1", ppu_id="ppu-01", facility_id="lab",
            display_name="PPU", product_root=product, runner=runner,
            api_transaction_id="unsafe",
        )
    assert len(commands) == 2


def test_kit_copies_coordinator_phase_timings_into_its_evidence(tmp_path: Path):
    """DPS-03 R5: API transactions keep the Coordinator phase timings; evidence only."""
    product = tmp_path / "product"
    (product / "install").mkdir(parents=True)
    (product / "install" / "last-install.json").write_text('{"result":"PASS","release_id":"v1"}')
    kit = kit_tool.VerifiedKit(
        root=tmp_path, release_id="v1", kit_sha256="d" * 64,
        ppu_artifact=tmp_path / "p", ppu_sidecar=tmp_path / "ps", python_artifact=tmp_path / "y",
        python_sidecar=tmp_path / "ys", openocd_artifact=tmp_path / "o", openocd_sidecar=tmp_path / "os",
        plasmactl=tmp_path / "plasmactl",
    )
    def install(stdout):
        return kit_tool.install_verified_kit(
            kit, gateway_host="127.0.0.1", product_root=product,
            runner=lambda argv, **kwargs: SimpleNamespace(returncode=0, stdout=stdout))
    out = 'x\nplasma-deployment-phases {"staging": 1.5, "verifying": 2.0}\n{"result": "PASS"}\n'
    assert install(out)["phase_durations_ms"] == {"staging": 1.5, "verifying": 2.0}
    assert install("plasma-deployment-phases not-json\n")["phase_durations_ms"] is None
    assert install("")["phase_durations_ms"] is None
    source = (ROOT / "ps/bootstrap/ppu-bootstrap-deployment.py").read_text(encoding="utf-8")
    finish = source[source.index('self.journal.write(record, "runtime_active")'):]
    assert finish.index('"plasma-deployment-phases "') < finish.index("return {")


def test_bootstrap_kit_requires_current_durable_coordinator_and_installer_core():
    source = BOOTSTRAP_KIT.read_text(encoding="utf-8")
    assert 'scripts / "ppu-bootstrap-deployment.py"' in source
    assert 'scripts / "ppu-z2-installer.py"' in source
    assert 'scripts / "openocd-runtime.py"' in source
    assert '"plasma-openocd-*-linux-armv7l.tar.gz"' in source
    assert '"--openocd-artifact"' in source
    assert '"--openocd-sidecar"' in source
    assert "missing required deployment tooling" in source


def test_z2_release_candidate_packages_and_tests_durable_coordinator():
    source = Z2_RELEASE.read_text(encoding="utf-8")
    assert source.count('"ps/bootstrap/ppu-bootstrap-deployment.py"') >= 2
    assert "python -m py_compile ps/bootstrap/ppu-bootstrap-deployment.py" in source
    assert "software/python/tests/test_z2_bootstrap_deployment_call_graph.py" in source
    assert 'cp ps/bootstrap/ppu-bootstrap-deployment.py "$root/scripts/ppu-bootstrap-deployment.py"' in source
    assert '"$root/scripts/ppu-bootstrap-deployment.py"' in source


def test_rollback_qualification_injection_is_packaged_but_not_a_normal_plasmactl_option():
    deployment_source = BOOTSTRAP_DEPLOYMENT.read_text(encoding="utf-8")
    backend_source = Z2_BACKEND.read_text(encoding="utf-8")
    assert "--qualification-fail-health-check" in deployment_source
    assert deployment.QUALIFICATION_HEALTH_FAILURE in deployment_source
    assert "--qualification-fail-health-check" not in backend_source


def test_rollback_qualification_injection_reaches_real_rollback_classification(tmp_path: Path):
    previous = Path("/opt/plasma/releases/1.2.2-bbbbbbbbbbbb")
    installer = QualificationInstaller(previous=previous)
    coordinator = _qualification_coordinator(tmp_path, installer)

    with pytest.raises(deployment.DeploymentError, match=deployment.QUALIFICATION_HEALTH_FAILURE):
        coordinator.execute(_qualification_request(tmp_path))

    journal = json.loads(coordinator.paths.journal.read_text(encoding="utf-8"))
    assert journal["state"] == "rolled_back"
    assert journal["error_code"] == "activation_failed_rolled_back"
    assert journal["previous_release"] == str(previous)
    assert deployment.QUALIFICATION_HEALTH_FAILURE in journal["error_message"]
    assert installer.real_health_calls == 0


def test_rollback_qualification_injection_requires_existing_previous_release(tmp_path: Path):
    installer = QualificationInstaller(previous=None)
    coordinator = _qualification_coordinator(tmp_path, installer)

    with pytest.raises(deployment.DeploymentError, match="requires an existing previous release"):
        coordinator.execute(_qualification_request(tmp_path))

    assert not coordinator.paths.journal.exists()
