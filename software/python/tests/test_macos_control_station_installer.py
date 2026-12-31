from __future__ import annotations
from product_catalog_fixture import product_catalog_inputs

import hashlib
import importlib.util
import io
import json
import plistlib
import sys
import tarfile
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
    (runtime / "control-station-runtime.json").write_text("{}\n", encoding="utf-8")
    return runtime


def _locked_archives(root: Path, monkeypatch: pytest.MonkeyPatch, extra: dict[str, str] | None = None) -> Path:
    """A copy of small archives with stand-in programs, and a lock with their hashes."""
    root.mkdir(parents=True)
    library = "python/lib/python3.12/"
    files = {"python": ["python/bin/python3.12", "python/lib/libpython3.12.dylib", library + "os.py", library + "LICENSE.txt",
                        library + "venv/__init__.py", library + "ensurepip/_bundled/pip-1-py3-none-any.whl",
                        library + "tkinter/__init__.py", library + "site-packages/pip/__init__.py",
                        library + "lib-dynload/_tkinter.cpython-312-darwin.so",
                        library + "lib-dynload/_sqlite3.cpython-312-darwin.so"],
             "node": ["node-v1/bin/node", "node-v1/LICENSE", "node-v1/bin/npm"]}
    tool = pkg._runtimes_tool()
    lock = tool.load_lock()
    for name, members in files.items():
        _archive(root / f"{name}.tar.gz", {member: member for member in members}, extra if name == "python" else None)
        lock[name]["archives"]["macos-arm64"] = {
            "url": f"https://example.invalid/{name}.tar.gz",
            "sha256": hashlib.sha256((root / f"{name}.tar.gz").read_bytes()).hexdigest()}
    monkeypatch.setattr(tool, "load_lock", lambda: lock)
    monkeypatch.setattr(pkg, "_runtimes_tool", lambda: tool)
    return root


def _archive(path: Path, files: dict[str, str], links: dict[str, str] | None = None) -> None:
    with tarfile.open(path, "w:gz") as archive:
        for name, text in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(text)
            archive.addfile(info, io.BytesIO(text.encode()))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type, info.linkname = tarfile.SYMTYPE, target
            archive.addfile(info)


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


def test_stage_payload_separates_immutable_runtime_from_user_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
        runtime_archives=_locked_archives(tmp_path / "archives", monkeypatch),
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
    assert "external_prerequisites" not in manifest
    lock = pkg._runtimes_tool().load_lock()
    for name, runtime in manifest["bundled_runtimes"].items():
        assert runtime["version"] == lock[name]["version"]
        assert runtime["archive_sha256"] == lock[name]["archives"]["macos-arm64"]["sha256"]
        assert (release / runtime["executable"]).is_file() and (release / runtime["license"]).is_file()
    assert (release / "THIRD_PARTY_LICENSES/Python-components.txt").is_file()
    shipped = {path.name for path in (release / "host-runtime").rglob("*")}
    assert "_sqlite3.cpython-312-darwin.so" in shipped
    assert not shipped & {"libpython3.12.dylib", "tkinter", "_tkinter.cpython-312-darwin.so", "pip"}
    assert manifest["console"] == {"host": "127.0.0.1", "port": 18000}
    assert manifest["manager"] == {"host": "127.0.0.1", "port": 18180}
    assert manifest["architecture"] == "arm64"
    assert manifest["source_release"] == source_release
    assert manifest["signed"] is False
    assert manifest["notarized"] is False
    assert not (stage / "Users").exists()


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


def test_package_takes_its_runtimes_only_from_the_locked_archives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archives = _locked_archives(tmp_path / "archives", monkeypatch, {"python/lib/python3.12/inside.py": "os.py"})
    # What somebody unpacked or added next to the archives is not used.
    for name in ("python/bin/python3.12", "python/lib/python3.12/foreign.py", "node/bin/node", "foreign.dylib"):
        (archives / name).parent.mkdir(parents=True, exist_ok=True)
        (archives / name).write_text("foreign", encoding="utf-8")
    pkg._stage_bundled_runtimes(release_root=tmp_path / "release", architecture="arm64", runtime_archives=archives)
    root = tmp_path / "release/host-runtime"
    staged = {path.relative_to(root).as_posix(): path.read_text(encoding="utf-8") for path in root.rglob("*") if path.is_file()}
    library = "python/lib/python3.12/"
    names = ["python/bin/python3.12", *(library + name for name in (
        "os.py", "LICENSE.txt", "venv/__init__.py", "ensurepip/_bundled/pip-1-py3-none-any.whl",
        "lib-dynload/_sqlite3.cpython-312-darwin.so"))]
    assert staged == {**{name: name for name in names}, library + "inside.py": library + "os.py",
                      "node/bin/node": "node-v1/bin/node", "node/LICENSE": "node-v1/LICENSE"}
    for option in ("--python-runtime-dir", "--node-runtime-dir"):
        assert option not in SCRIPT.read_text(encoding="utf-8")


@pytest.mark.parametrize("change", ["python/bin/python3.12", "python/lib/python3.12/os.py", "python/lib/libpython3.12.dylib",
                                    "python/lib/python3.12/foreign.py", "node-v1/bin/node"])
def test_package_refuses_changed_archives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    archives = _locked_archives(tmp_path / "archives", monkeypatch)
    archive = archives / ("node.tar.gz" if change.startswith("node") else "python.tar.gz")
    with tarfile.open(archive) as bundle:
        files = {member.name: bundle.extractfile(member).read().decode() for member in bundle}
    _archive(archive, files | {change: "changed"})
    with pytest.raises(pkg.MacOSInstallerError, match="SHA-256 mismatch"):
        pkg._stage_bundled_runtimes(release_root=tmp_path / "release", architecture="arm64", runtime_archives=archives)
    assert not (tmp_path / "release").exists()


@pytest.mark.parametrize("target, message", [("../../../outside", "unsafe python archive"), ("/etc/passwd", "unsafe python archive"),
                                             ("../libpython3.12.dylib", "link to a file outside")])
def test_package_refuses_a_link_that_leaves_the_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, message: str,
) -> None:
    archives = _locked_archives(tmp_path / "archives", monkeypatch, {"python/lib/python3.12/link": target})
    with pytest.raises(pkg.MacOSInstallerError, match=message):
        pkg._stage_bundled_runtimes(release_root=tmp_path / "release", architecture="arm64", runtime_archives=archives)
    assert not (tmp_path / "release").exists()


def test_scripts_use_only_the_runtimes_of_the_package() -> None:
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
    mock = (REPO_ROOT / "controller" / "packaging" / "macos" / "run-mock.sh").read_text(encoding="utf-8")
    for script in (manager, console, mock, postinstall):
        for foreign in ("homebrew", "/usr/local", "/usr/bin/python", "/usr/bin/node", ".pyenv", ".nvm", "command -v"):
            assert foreign not in script
    # A setting of the Mac's own runtime is cleared before the product starts one.
    assert console.index("unset NODE_OPTIONS NODE_PATH") < console.index("exec ")
    assert manager.index("unset PYTHONHOME PYTHONPATH") < manager.index("--seed-catalog")
    assert mock.index("unset PYTHONHOME PYTHONPATH") < mock.index("exec ")
    assert postinstall.index("unset PYTHONHOME PYTHONPATH NODE_OPTIONS NODE_PATH") < postinstall.index('"$PYTHON" -I')
    # Paths recorded by an older release go away, and come back with a rollback.
    assert 'rm -f "$INSTALL_ROOT/python-path" "$INSTALL_ROOT/node-path"' in postinstall
    assert postinstall.count("for name in python-path node-path user; do") == 2
    assert 'exec "$PYTHON_PATH"' in manager
    assert 'NODE="$CURRENT_ROOT/host-runtime/node/bin/node"' in console
    assert 'exec "$NODE"' in console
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
