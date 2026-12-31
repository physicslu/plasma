from __future__ import annotations
from product_catalog_fixture import product_catalog_inputs

import importlib.util
import json
import plistlib
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "controller" / "packaging" / "tools" / "macos-control-station-pkg.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


pkg = _load(SCRIPT, "macos_control_station_pkg")
runtime_tool = _load(
    REPO_ROOT / "controller" / "packaging" / "tools" / "control-station-runtime.py",
    "macos_installer_test_runtime",
)
release_tool = _load(
    REPO_ROOT / "controller" / "packaging" / "tools" / "control-station-release.py",
    "macos_installer_test_release",
)


def _minimal_runtime(root: Path) -> Path:
    runtime = root / "runtime"
    (runtime / "console").mkdir(parents=True)
    (runtime / "manager").mkdir()
    (runtime / "console" / "server.js").write_text("console.log('ok')\n", encoding="utf-8")
    (runtime / "manager" / "manager.pyz").write_bytes(b"placeholder")
    (runtime / "control-station-runtime.json").write_text(
        json.dumps({"processes": {"manager": {"target": {"python_abi": "cpython-312"}}}}), encoding="utf-8")
    return runtime


def _standalone(root: Path) -> Path:
    standalone = root / "standalone"
    standalone.mkdir()
    (standalone / "server.js").write_text("console.log('standalone');\n", encoding="utf-8")
    (standalone / "package.json").write_text('{"private":true,"type":"module"}\n', encoding="utf-8")
    modules = standalone / "node_modules" / "vinext"
    modules.mkdir(parents=True)
    (modules / "package.json").write_text('{"name":"vinext"}\n', encoding="utf-8")
    return standalone


def _canonical_release(root: Path, architecture: str = "arm64") -> Path:
    runtime = root / "control-runtime"
    runtime_tool.build_legacy_fixture(**product_catalog_inputs(),
        repo_root=REPO_ROOT,
        standalone_console=_standalone(root),
        output_dir=runtime,
    )
    return release_tool.build_control_station_release(
        repo_root=REPO_ROOT,
        runtime_dir=runtime,
        output_dir=root / "release-output",
        platform_name="macos",
        architecture=architecture,
        legacy_fixture=True,
        git_sha="a" * 40,
        build_timestamp="2026-08-30T00:00:00Z",
    )


def test_normalize_architecture_supports_macos_targets() -> None:
    assert pkg.normalize_architecture("arm64") == "arm64"
    assert pkg.normalize_architecture("aarch64") == "arm64"
    assert pkg.normalize_architecture("x86_64") == "x86_64"


def test_versioned_pkg_receipts_preserve_legacy_release_for_rollback() -> None:
    first, second = "a" * 40, "b" * 40
    assert pkg.package_identifier(first) == "com.plasma.control-station.r" + first
    assert pkg.package_identifier(first) != pkg.package_identifier(second)
    assert pkg.package_identifier(first) != pkg.PACKAGE_ID
    with pytest.raises(pkg.MacOSInstallerError, match="source SHA is invalid"):
        pkg.package_identifier("not-a-sha")


def test_stage_payload_separates_immutable_runtime_from_user_state(tmp_path: Path) -> None:
    runtime = _minimal_runtime(tmp_path)
    stage = tmp_path / "stage"
    source_release = {
        "artifact_sha256": "b" * 64,
        "git_sha": "a" * 40,
        "target": "macos-arm64",
        "contracts": {"web_rest_api": "3"},
    }
    release_id = "9.8.7-" + "a" * 12
    release = pkg.stage_payload(
        repo_root=REPO_ROOT,
        runtime_dir=runtime,
        staging_root=stage,
        version="9.8.7",
        release_id=release_id,
        architecture="arm64",
        source_release=source_release,
    )
    assert release == (
        stage / "Library" / "Application Support" / "Plasma" / "releases" / release_id
    )
    assert (release / "runtime" / "console" / "server.js").is_file()
    if sys.platform != "win32":  # Windows has no execute permission bits.
        for name in ("run-manager.sh", "run-console.sh", "run-mock.sh", "service-control.sh", "uninstall-pilot.sh"):
            assert (release / "bin" / name).stat().st_mode & 0o111, name
    assert (release / "launchd" / "com.plasma.manager.plist").is_file()
    assert (release / "launchd" / "com.plasma.console.plist").is_file()
    assert (release / "launchd" / "com.plasma.mock.plist").is_file()
    mock_agent = plistlib.loads((release / "launchd" / "com.plasma.mock.plist").read_bytes())
    assert mock_agent["RunAtLoad"] is mock_agent["KeepAlive"] is False
    # Background throttles the PPU until the Manager's 2 s status read times out.
    assert "ProcessType" not in mock_agent
    manifest = json.loads((release / "macos-installer.json").read_text(encoding="utf-8"))
    assert manifest["release_id"] == release_id
    assert manifest["package_identifier"] == pkg.package_identifier("a" * 40)
    assert manifest["runtime_root"] == (
        f"/Library/Application Support/Plasma/releases/{release_id}/runtime"
    )
    assert manifest["service_manager"] == "launchd-launchagent"
    assert manifest["external_prerequisites"] == {"node": ">=22.13", "python": "==3.12.*"}
    assert manifest["console"] == {"host": "127.0.0.1", "port": 18000}
    assert manifest["manager"] == {"host": "127.0.0.1", "port": 18180}
    assert manifest["architecture"] == "arm64"
    assert manifest["source_release"] == source_release
    assert manifest["signed"] is False
    assert manifest["notarized"] is False
    assert not (stage / "Users").exists()


@pytest.mark.parametrize("abi, requirement", [("cpython-312", "==3.12.*"), ("cpython-314", "==3.14.*"),
                                              ("cp312", None), (None, None)])
def test_manifest_python_follows_the_packaged_wheels(tmp_path: Path, abi, requirement) -> None:
    target = {} if abi is None else {"python_abi": abi}
    (tmp_path / "control-station-runtime.json").write_text(
        json.dumps({"processes": {"manager": {"target": target}}}), encoding="utf-8")
    if requirement is None:
        with pytest.raises(pkg.MacOSInstallerError, match="Python ABI"):
            pkg._python_requirement(tmp_path)
    else:
        assert pkg._python_requirement(tmp_path) == requirement


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")
@pytest.mark.parametrize("installed, selected", [
    ({"opt/homebrew/bin/python3": "3.12.13"}, "opt/homebrew/bin/python3"),
    ({"opt/homebrew/bin/python3": "3.14.7", "opt/homebrew/bin/python3.12": "3.12.13"}, "opt/homebrew/bin/python3.12"),
    ({"usr/bin/python3": "3.9.6", "usr/local/bin/python3.12": "3.12.13"}, "usr/local/bin/python3.12"),
    ({"usr/local/bin/python3": "3.12.10", "opt/homebrew/bin/python3.12": "3.12.13"}, "usr/local/bin/python3"),
    ({"opt/homebrew/bin/python3": "3.14.7"}, None),
    ({"opt/homebrew/bin/python3": "3.11.9"}, None),
    ({}, None),
])
def test_postinstall_selects_only_the_python_of_the_wheels(tmp_path: Path, installed, selected) -> None:
    import re
    import subprocess
    source = (REPO_ROOT / "controller/packaging/macos/postinstall.sh").read_text(encoding="utf-8")
    functions = "\n".join(re.findall(r"^(?:version_ge|resolve_python)\(\) \{\n.*?^\}\n", source, re.M | re.S))
    functions = re.sub(r"^(\s+)(/\S+/python3)", rf"\1{tmp_path}\2", functions, flags=re.M)
    for relative, version in installed.items():
        python = tmp_path / relative
        python.parent.mkdir(parents=True, exist_ok=True)
        # Answers the version question; its ABI probe passes for 3.12 only.
        python.write_text(f'#!/bin/sh\n[ "$1" = -c ] && {{ echo {version}; exit 0; }}\n'
                          f'case {version} in 3.12.*) exit 0 ;; esac\nexit 1\n', encoding="utf-8")
        python.chmod(0o755)
    result = subprocess.run(
        ["sh", "-c", f'set -eu\nRELEASE_ROOT="{tmp_path}/release"\n{functions}\nresolve_python "{tmp_path}/home"'],
        text=True, capture_output=True, timeout=60)
    assert result.stdout.strip() == ("" if selected is None else str(tmp_path / selected)), result.stderr
    assert (result.returncode == 0) is (selected is not None)


def test_installer_input_must_pass_common_release_verification(tmp_path: Path) -> None:
    artifact = _canonical_release(tmp_path)
    manifest, release_root = pkg.verify_release_input(
        repo_root=REPO_ROOT,
        release_artifact=artifact,
        extract_to=tmp_path / "verified",
        architecture="arm64",
    )
    assert manifest["role"] == "control-station"
    assert manifest["platform"] == "macos"
    assert manifest["architecture"] == "arm64"
    assert manifest["artifact_sha256"]
    assert (release_root / "runtime" / "console" / "server.js").is_file()
    assert (release_root / "runtime" / "manager" / "manager.pyz").is_file()


def test_installer_rejects_tampered_release_sidecar(tmp_path: Path) -> None:
    artifact = _canonical_release(tmp_path)
    Path(str(artifact) + ".sha256").write_text(f"{'0' * 64}  {artifact.name}\n", encoding="utf-8")
    with pytest.raises(pkg.MacOSInstallerError, match="release verification failed"):
        pkg.verify_release_input(
            repo_root=REPO_ROOT,
            release_artifact=artifact,
            extract_to=tmp_path / "verified",
            architecture="arm64",
        )


def test_installer_rejects_release_for_other_architecture(tmp_path: Path) -> None:
    artifact = _canonical_release(tmp_path, architecture="arm64")
    with pytest.raises(pkg.MacOSInstallerError, match="release verification failed"):
        pkg.verify_release_input(
            repo_root=REPO_ROOT,
            release_artifact=artifact,
            extract_to=tmp_path / "verified",
            architecture="x86_64",
        )


def test_public_pkg_cli_requires_release_artifact_not_raw_runtime() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    assert 'parser.add_argument("--release-artifact", required=True' in source
    assert 'parser.add_argument("--runtime-dir"' not in source
    assert "verify_release(" in source
    assert "expect_role=release_tool.ROLE_CONTROL_STATION" in source
    assert 'expect_platform="macos"' in source
    assert 'release_id(version, source_git_sha)' in source


def test_launch_wrappers_use_recorded_absolute_runtime_paths_not_shell_path() -> None:
    manager = (REPO_ROOT / "controller" / "packaging" / "macos" / "run-manager.sh").read_text(encoding="utf-8")
    console = (REPO_ROOT / "controller" / "packaging" / "macos" / "run-console.sh").read_text(encoding="utf-8")
    postinstall = (REPO_ROOT / "controller" / "packaging" / "macos" / "postinstall.sh").read_text(encoding="utf-8")
    assert 'PYTHON_PATH="$RELEASE_ROOT/manager-venv/bin/python"' in manager
    assert 'MANAGER_ENTRY="$RELEASE_ROOT/runtime/manager/run-manager.py"' in manager
    assert "manager.pyz" not in manager
    assert postinstall.index("prepare-release") < postinstall.index('set_current "$RELEASE_ROOT"')
    assert "trap rollback_activation EXIT" in postinstall
    assert 'set_current "$PREVIOUS_RELEASE"' in postinstall
    assert "os.replace(link, root / " in postinstall
    assert 'wait_health "http://127.0.0.1:18180/api/health/live"' in postinstall
    assert 'NODE_PATH_FILE="$INSTALL_ROOT/node-path"' in console
    assert 'exec "$PYTHON_PATH"' in manager
    assert 'exec "$NODE_PATH"' in console
    assert ".nvm/versions/node/*/bin/node" in postinstall
    assert ".pyenv/versions/*/bin/python3" in postinstall
    assert "Python 3.12" in postinstall
    assert "Node.js >= 22.13" in postinstall
    assert 'RELEASE_ID="__PLASMA_RELEASE_ID__"' in postinstall
    assert 'RELEASE_ROOT="$PRODUCT_ROOT/releases/$RELEASE_ID"' in postinstall
    assert "source " not in manager
    assert "source " not in console


def test_launchagents_are_per_user_and_product_services_are_loopback_only() -> None:
    manager = (REPO_ROOT / "controller" / "packaging" / "macos" / "com.plasma.manager.plist").read_text(encoding="utf-8")
    console = (REPO_ROOT / "controller" / "packaging" / "macos" / "com.plasma.console.plist").read_text(encoding="utf-8")
    run_console = (REPO_ROOT / "controller" / "packaging" / "macos" / "run-console.sh").read_text(encoding="utf-8")
    postinstall = (REPO_ROOT / "controller" / "packaging" / "macos" / "postinstall.sh").read_text(encoding="utf-8")
    assert "com.plasma.manager" in manager
    assert "com.plasma.console" in console
    assert 'export HOST="127.0.0.1"' in run_console
    assert 'PLASMA_MANAGER_API_URL="http://127.0.0.1:18180"' in run_console
    assert 'USER_LAUNCH_ROOT="$INSTALL_HOME/Library/LaunchAgents"' in postinstall
    assert 'DOMAIN="gui/$INSTALL_UID"' in postinstall
    assert "/Library/LaunchDaemons" not in postinstall


def test_pilot_uninstall_preserves_user_mutable_data_by_contract() -> None:
    uninstall = (REPO_ROOT / "controller" / "packaging" / "macos" / "uninstall-pilot.sh").read_text(encoding="utf-8")
    assert 'rm -rf "$PRODUCT_ROOT/releases" "$PRODUCT_ROOT/current" "$PRODUCT_ROOT/install"' in uninstall
    assert "Application Support/Plasma/config" not in uninstall
    assert "Library/Logs/Plasma" not in uninstall
    assert "pkgutil --forget" in uninstall
    assert 'index($0, base ".r") == 1' in uninstall


def test_service_control_uses_installed_owner_and_checked_lifecycle():
    script = (REPO_ROOT / "controller/packaging/macos/service-control.sh").read_text(encoding="utf-8")
    assert 'INSTALL_USER_FILE="$PRODUCT_ROOT/install/user"' in script
    assert '/bin/launchctl bootout "$DOMAIN/$label"' in script
    assert 'while /bin/launchctl print "$DOMAIN/$label"' in script
    assert 'kickstart -k' not in script
    assert 'bootout "$DOMAIN/$label" >/dev/null 2>&1 || true' not in script


def test_acceptance_reports_service_command_output(monkeypatch):
    import subprocess
    acceptance = _load(REPO_ROOT / "tools/qualification/macos-control-station-installer-acceptance.py",
                       "macos_acceptance_diagnostics")
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(5, args[0], output="launchctl diagnostic")
    monkeypatch.setattr(acceptance.subprocess, "run", fail)
    with pytest.raises(acceptance.InstallerAcceptanceError, match="launchctl diagnostic"):
        acceptance._run(["service-control.sh", "restart"])


def test_upgrade_rejects_tampered_native_artifact(tmp_path):
    import hashlib
    acceptance = _load(REPO_ROOT / "tools/qualification/macos-control-station-installer-acceptance.py", "macos_upgrade_acceptance")
    artifact = tmp_path / "candidate.pkg"
    artifact.write_bytes(b"installer fixture")
    sidecar = artifact.with_suffix(artifact.suffix + ".sha256")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    sidecar.write_text(f"{digest}  {artifact.name}\n", encoding="utf-8")
    acceptance._verify_installer_digest(artifact)
    artifact.write_bytes(b"tampered")
    with pytest.raises(acceptance.InstallerAcceptanceError, match="identity mismatch"):
        acceptance._verify_installer_digest(artifact)


def test_upgrade_requires_actual_durable_registry_and_config(tmp_path):
    acceptance = _load(REPO_ROOT / "tools/qualification/macos-control-station-installer-acceptance.py", "macos_upgrade_acceptance")
    for relative in ("config/manager.yaml", "config/selected-ppu-alias"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"preserved")
    with pytest.raises(acceptance.InstallerAcceptanceError, match="durable upgrade state missing"):
        acceptance._snapshot_mutable_state(tmp_path)
    registry = tmp_path / "state/manager-registry.json"
    registry.parent.mkdir()
    registry.write_bytes(b'{"ppus":[]}')
    snapshot = acceptance._snapshot_mutable_state(tmp_path)
    registry.write_bytes(b'{"ppus":[{}]}')
    with pytest.raises(acceptance.InstallerAcceptanceError, match="modified preserved"):
        acceptance._verify_upgrade_state(tmp_path, snapshot)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")
@pytest.mark.parametrize("failures, healthy", [(3, True), (40, True), (99, False)])
def test_health_wait_records_what_a_failed_start_would_otherwise_lose(tmp_path, failures, healthy):
    import re
    import subprocess
    source = (REPO_ROOT / "controller/packaging/macos/postinstall.sh").read_text(encoding="utf-8")
    functions = "\n".join(re.findall(r"^(?:note|wait_health)\(\) \{\n.*?^\}\n", source, re.M | re.S))
    stubs = {
        "curl": f'echo x >> "{tmp_path}/calls"\n'
                f'[ "$(wc -l < "{tmp_path}/calls")" -gt {failures} ] || {{ echo "refused" >&2; exit 7; }}',
        "launchctl": "printf '\\tstate = running\\n\\tpid = 42\\n\\truns = 1\\n\\tother = 1\\n'",
        "ps": "echo '42 1 S 00:31 0:02.10 /Library/Application Support/Plasma/current/bin/run-console.sh'",
        "sleep": ":",
    }
    for name, body in stubs.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (tmp_path / name).chmod(0o755)
        functions = re.sub(rf"/(?:usr/)?bin/{name}\b", str(tmp_path / name), functions)
    result = subprocess.run(
        ["sh", "-c", f'set -eu\nPATH="{tmp_path}:$PATH"\nDOMAIN=gui/501\n{functions}\n'
                     'wait_health http://127.0.0.1:18000/ com.plasma.console || exit 1'],
        text=True, capture_output=True, timeout=60)
    assert (result.returncode == 0) is healthy
    calls = len((tmp_path / "calls").read_text(encoding="utf-8").splitlines())
    if healthy:
        assert calls == failures + 1
        assert re.search(rf"com\.plasma\.console healthy after \d+ s, failed attempts: {failures}$", result.stderr.strip())
    else:
        assert calls == 90  # still bounded: a dead service fails the install
        assert re.search(r"com\.plasma\.console not healthy after \d+ s, failed attempts: 90, last: refused", result.stderr)
        assert "launchd: \tstate = running" in result.stderr and "runs = 1" in result.stderr
        assert "other = 1" not in result.stderr
        assert "process: 42 1 S" in result.stderr
