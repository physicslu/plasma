from __future__ import annotations
from product_catalog_fixture import product_catalog_inputs

import hashlib
import importlib.util
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "controller" / "packaging" / "tools" / "control-station-runtime.py"
SPEC = importlib.util.spec_from_file_location("control_station_runtime", SCRIPT)
assert SPEC and SPEC.loader
runtime = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runtime)


def _standalone(tmp_path: Path) -> Path:
    root = tmp_path / "standalone"
    root.mkdir()
    (root / "server.js").write_text("console.log('standalone');\n", encoding="utf-8")
    (root / "package.json").write_text('{"private":true,"type":"module"}\n', encoding="utf-8")
    modules = root / "node_modules" / "vinext"
    modules.mkdir(parents=True)
    (modules / "package.json").write_text('{"name":"vinext"}\n', encoding="utf-8")
    return root


def test_build_runtime_creates_console_manager_manifest_and_license(tmp_path: Path) -> None:
    standalone = _standalone(tmp_path)
    output = tmp_path / "runtime"

    result = runtime.build_legacy_fixture(**product_catalog_inputs(),
        repo_root=ROOT,
        standalone_console=standalone,
        output_dir=output,
    )

    assert result == output.resolve()
    assert (output / "console" / "server.js").is_file()
    manager = output / "manager" / "manager.pyz"
    assert manager.is_file()
    assert (output / "manager" / "THIRD_PARTY_LICENSES" / "PyYAML.txt").is_file()

    with zipfile.ZipFile(manager, "r") as archive:
        assert "plasma_manager/bootstrap_server.py" in archive.namelist()
        entrypoint = archive.read("__main__.py").decode("utf-8")
    assert "from plasma_manager.bootstrap_server import legacy_fixture_main as main" in entrypoint
    assert "from plasma_manager.server import main" not in entrypoint
    assert "PLASMA_CATALOG_PRODUCT_ONLY" not in entrypoint
    assert "PLASMA_RUNTIME_EVIDENCE_ROOT" not in entrypoint
    catalog = output / "manager" / "catalog"
    assert (catalog / "product.sqlite3").is_file()
    # The approved FPGA Image of the Official Config, byte for byte (#2052).
    image = "data/opf/programming-routes/official/z2-swd-opp-v1-cd216fca3509.zip"
    assert (catalog / image).read_bytes() == (ROOT / image).read_bytes()
    assert (catalog / "product-revision.json").is_file()
    assert not (catalog / "data/device-catalog").exists()
    assert not (catalog / "docs").exists()

    manifest = json.loads((output / "control-station-runtime.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    assert manifest["role"] == "control-station"
    assert manifest["processes"]["console"]["entrypoint"] == "console/server.js"
    assert manifest["processes"]["manager"]["entrypoint"] == "manager/manager.pyz"
    assert manifest["packaging"] == {
        "console": "vinext-standalone",
        "manager": "python-zipapp",
    }
    assert manifest["third_party"]["PyYAML"]["version"]

    completed = subprocess.run(
        [sys.executable, str(manager), "--help"],
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
    assert "Plasma Manager fleet control plane" in completed.stdout


def test_runtime_builder_refuses_to_overwrite_output(tmp_path: Path) -> None:
    standalone = _standalone(tmp_path)
    output = tmp_path / "runtime"
    output.mkdir()

    with pytest.raises(runtime.RuntimePackagingError, match="refusing to overwrite"):
        runtime.build_legacy_fixture(**product_catalog_inputs(), repo_root=ROOT, standalone_console=standalone, output_dir=output)


def test_runtime_builder_rejects_secret_or_source_files(tmp_path: Path) -> None:
    standalone = _standalone(tmp_path)
    (standalone / ".env").write_text("SECRET=value\n", encoding="utf-8")

    with pytest.raises(runtime.RuntimePackagingError, match="prohibited"):
        runtime.build_legacy_fixture(**product_catalog_inputs(),
            repo_root=ROOT,
            standalone_console=standalone,
            output_dir=tmp_path / "runtime",
        )


def test_validate_runtime_rejects_missing_manager(tmp_path: Path) -> None:
    standalone = _standalone(tmp_path)
    output = tmp_path / "runtime"
    runtime.build_legacy_fixture(**product_catalog_inputs(), repo_root=ROOT, standalone_console=standalone, output_dir=output)
    (output / "manager" / "manager.pyz").unlink()

    with pytest.raises(runtime.RuntimePackagingError, match="manager.pyz"):
        runtime.validate_runtime(output)


@pytest.mark.parametrize(
    "system_name,machine,expected",
    [
        ("Darwin", "arm64", ("macos", "arm64")),
        ("Darwin", "x86_64", ("macos", "x86_64")),
        ("Linux", "AMD64", ("linux", "x86_64")),
        ("Linux", "aarch64", ("linux", "arm64")),
        ("Windows", "AMD64", ("windows", "x86_64")),
    ],
)
def test_host_target_normalization(monkeypatch, system_name: str, machine: str, expected: tuple[str, str]) -> None:
    monkeypatch.setattr(runtime.platform, "system", lambda: system_name)
    monkeypatch.setattr(runtime.platform, "machine", lambda: machine)
    assert runtime.host_target() == expected


def test_windows_arm64_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr(runtime.platform, "system", lambda: "Windows")
    monkeypatch.setattr(runtime.platform, "machine", lambda: "ARM64")
    with pytest.raises(runtime.RuntimePackagingError, match="Windows ARM64"):
        runtime.host_target()


def test_wheel_runtime_identity_rejects_modified_lock(tmp_path: Path, monkeypatch):
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    for name in ("plasma_multichannel", "fastapi", "uvicorn", "pydantic_core", "fastapi_offline"):
        wheel = wheelhouse / f"{name}-1.0-py3-none-any.whl"
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr(f"{name}-1.0.dist-info/METADATA",
                             f"Name: {name}\nVersion: 1.0\n")
    import hashlib
    tool = runtime._wheelhouse_tool()
    with pytest.raises(ValueError, match="unapproved Swagger asset wheel digest"):
        tool.lock_bytes(wheelhouse)
    monkeypatch.setattr(tool, "SWAGGER_ASSET_WHEEL_SHA256",
                        hashlib.sha256((wheelhouse / "fastapi_offline-1.0-py3-none-any.whl").read_bytes()).hexdigest())
    monkeypatch.setattr(runtime, "_wheelhouse_tool", lambda: tool)
    lock = wheelhouse / "requirements.lock"
    lock.write_bytes(tool.lock_bytes(wheelhouse))
    assert runtime._wheelhouse_identity(wheelhouse)["wheel_count"] == 5
    lock.write_bytes(b"invalid")
    with pytest.raises(runtime.RuntimePackagingError, match="lock mismatch"):
        runtime._wheelhouse_identity(wheelhouse)


def test_pinned_browser_assets_ship_their_original_notices() -> None:
    import hashlib
    notices = (ROOT / "controller/packaging/common" / runtime.ASSET_NOTICES).read_bytes()
    assert hashlib.sha256(notices).hexdigest() == runtime.ASSET_NOTICES_SHA256
    for name in (b"swagger-ui-bundle.js", b"swagger-ui.css", b"redoc.standalone.js",
                 b"favicon.png", b"Swagger UI 5.32.6", b"ReDoc 2.5.3",
                 b"normalize.css 7.0.0", b"Apache License", b"The MIT License"):
        assert name in notices


def test_packaged_smoke_requires_matching_manager_interpreter(tmp_path: Path):
    smoke_path = ROOT / "tools/qualification/control-station-runtime-smoke.py"
    spec = importlib.util.spec_from_file_location("control_station_smoke_test", smoke_path)
    assert spec and spec.loader
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    manifest = tmp_path / "control-station-runtime.json"
    manifest.write_text(json.dumps({"schema_version": 2, "processes": {
        "manager": {"entrypoint": "manager/run-manager.py"}}}), encoding="utf-8")
    with pytest.raises(smoke.SmokeError, match="requires its installed venv"):
        smoke._manager_launch_command(tmp_path, None)
    python = tmp_path / "python"
    python.touch()
    assert smoke._manager_launch_command(tmp_path, python) == [
        str(python.absolute()), "-I", "-B", str(tmp_path / "manager/run-manager.py")]
    manifest.write_text(json.dumps({"schema_version": 1, "processes": {
        "manager": {"entrypoint": "manager/manager.pyz"}}}), encoding="utf-8")
    with pytest.raises(smoke.SmokeError, match="must not use a wheel candidate"):
        smoke._manager_launch_command(tmp_path, python)


def test_release_preparation_rejects_wrong_interpreter_before_install(tmp_path: Path):
    tool = runtime._wheelhouse_tool()
    (tmp_path / "control-station-runtime.json").write_text(json.dumps({
        "schema_version": 2, "role": "control-station",
        "processes": {"manager": {"target": {"platform": "not-this-host"}}},
    }), encoding="utf-8")
    target = tmp_path / "manager-venv"
    with pytest.raises(ValueError, match="does not match installer interpreter"):
        tool.prepare_release(tmp_path, target)
    assert not target.exists()


def test_wheel_license_inventory_preserves_notice_bytes(tmp_path: Path):
    tool = runtime._wheelhouse_tool()
    wheel = tmp_path / "demo-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("demo-1.0.dist-info/METADATA", "Name: demo\nVersion: 1.0\nLicense-Expression: MIT\n")
        archive.writestr("demo-1.0.dist-info/licenses/LICENSE", b"example notice\n")
    records, notices = tool.wheel_license_inventory(tmp_path)
    assert records["demo"]["version"] == "1.0"
    assert records["demo"]["license_expression"] == "MIT"
    assert notices == {"demo/licenses/LICENSE": b"example notice\n"}
    assert records["demo"]["license_files"][0]["path"] == "demo/licenses/LICENSE"


def test_failed_release_preparation_never_marks_existing_version_ready(tmp_path: Path, monkeypatch):
    tool = runtime._wheelhouse_tool()
    target = tmp_path / "manager-venv"
    monkeypatch.setattr(tool, "release_wheelhouse", lambda root: (root, "a" * 64))
    target.mkdir()
    with pytest.raises(FileExistsError, match="no matching installation evidence"):
        tool.prepare_release(tmp_path, target)
    assert not (target / ".plasma-wheel-lock").exists()


def test_windows_smoke_cleanup_targets_spawned_process_tree(monkeypatch):
    from unittest.mock import Mock

    # The native Packaging acceptance exercises the real Windows redirector.
    source = (ROOT / "controller" / "utilities" / "install" / "control-station-wheelhouse.py").read_text(encoding="utf-8")
    assert '["taskkill.exe", "/PID", str(process.pid), "/T", "/F"]' in source
    smoke_path = ROOT / "tools/qualification/control-station-runtime-smoke.py"
    spec = importlib.util.spec_from_file_location("control_station_cleanup_test", smoke_path)
    assert spec and spec.loader
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    process = Mock(pid=1234)
    process.poll.return_value = None
    monkeypatch.setattr(smoke, "os", type("WindowsOS", (), {"name": "nt"})())
    run = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(smoke.subprocess, "run", run)
    smoke._terminate(process)
    run.assert_called_once_with(
        ["taskkill.exe", "/PID", "1234", "/T", "/F"],
        capture_output=True, text=True, timeout=20,
    )
    process.wait.assert_called_once_with(timeout=20)
    process.terminate.assert_not_called()
    run.return_value = Mock(returncode=1, stdout="", stderr="cleanup failed")
    with pytest.raises(smoke.SmokeError, match="cleanup failed"):
        smoke._terminate(process)


def test_offline_ensurepip_bootstrap_preserves_base_runtime(monkeypatch, tmp_path):
    from unittest.mock import Mock

    tool = runtime._wheelhouse_tool()
    builder = Mock()
    monkeypatch.setattr(tool.venv, "EnvBuilder", builder)
    run = Mock()
    monkeypatch.setattr(tool.subprocess, "run", run)
    monkeypatch.setenv("PYTHONPATH", "untrusted")
    monkeypatch.setenv("PIP_INDEX_URL", "https://example.invalid")
    tool._install_verified(tmp_path, tmp_path / "venv", tmp_path / "requirements.lock")
    builder.assert_called_once_with(with_pip=False, system_site_packages=False)
    args = run.call_args_list[0].args[0]
    env = run.call_args_list[0].kwargs["env"]
    assert args[1:] == ["-B", "-s", "-P", "-m", "ensurepip", "--upgrade", "--default-pip"]
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert env["PYTHONSAFEPATH"] == "1"
    assert env["PYTHONNOUSERSITE"] == "1"
    assert "PYTHONPATH" not in env
    assert "PIP_INDEX_URL" not in env
    assert "--no-index" in run.call_args_list[1].args[0]
    assert "--require-hashes" in run.call_args_list[1].args[0]


def test_native_rollback_fixture_targets_only_activation_boundary():
    from xml.etree import ElementTree

    path = ROOT / "scripts/control-station-installer-rollback-fixture.py"
    spec = importlib.util.spec_from_file_location("controller_rollback_fixture_test", path)
    assert spec and spec.loader
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    template = (ROOT / "controller/packaging/macos/postinstall.sh").read_text(encoding="utf-8")
    injected = fixture.inject_pkg_failure(template)
    point = 'set_current "$RELEASE_ROOT"\n'
    assert injected == template.replace(point, point + f'fail "{fixture.FAULT}"\n', 1)
    assert injected.index(f'fail "{fixture.FAULT}"') < injected.index("start_service com.plasma.manager ||")
    with pytest.raises(RuntimeError, match="injection point changed"):
        fixture.inject_pkg_failure("unrelated shell")
    wix = (
        '<Wix><Package>\n'
        '    <InstallExecuteSequence>\n'
        '      <Custom Action="PrepareManagerVenv" Before="StartServices" Condition="NOT REMOVE" />\n'
        '    </InstallExecuteSequence>\n'
        '</Package></Wix>'
    )
    document = ElementTree.fromstring(fixture.inject_msi_failure(wix))
    action = document.find("./Package/CustomAction")
    assert action is not None
    assert action.attrib["Execute"] == "deferred"
    assert action.attrib["Return"] == "check"
    assert fixture.FAULT in action.attrib["ExeCommand"]
    sequence = document.find("./Package/InstallExecuteSequence")
    assert sequence is not None
    assert [(entry.attrib["Action"], entry.attrib["Before"]) for entry in sequence] == [
        ("PrepareManagerVenv", "InjectAcceptanceFailure"),
        ("InjectAcceptanceFailure", "StartServices"),
    ]
    with pytest.raises(RuntimeError, match="injection point changed"):
        fixture.inject_msi_failure("<Wix/>")


def test_controller_resolved_inputs_bind_dependency_bytes_and_project(tmp_path: Path) -> None:
    import shutil
    tool_spec = importlib.util.spec_from_file_location(
        "wheelhouse_input_fixture", ROOT / "controller/utilities/install/control-station-wheelhouse.py")
    assert tool_spec and tool_spec.loader
    tool = importlib.util.module_from_spec(tool_spec)
    tool_spec.loader.exec_module(tool)
    project = tmp_path / "project"
    project.mkdir()
    shutil.copyfile(ROOT / "software/python/pyproject.toml", project / "pyproject.toml")
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    # Synthetic metadata-only wheels are for lock validation only; the
    # existing connected CI publisher performs the real wheel build/install.
    for group, names in (("runtime", tool.RUNTIME_INPUT_WHEELS - {"fastapi-offline"}),
                         ("backend", {"setuptools", "wheel"})):
        folder = inputs / group
        folder.mkdir()
        for name in sorted(names):
            filename = name.replace("-", "_")
            with zipfile.ZipFile(folder / f"{filename}-1.0-py3-none-any.whl", "w") as archive:
                archive.writestr(f"{filename}-1.0.dist-info/METADATA",
                                 f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n")
    # The existing canonical validator pins the real Swagger wheel. Do not
    # weaken that digest rule for a synthetic wheel.
    required = set(tool.RUNTIME_INPUT_WHEELS)
    with pytest.raises(ValueError, match="missing Controller wheels"):
        tool.lock_bytes(inputs / "runtime", required=required)
    # Test the generic lock parser with its actual complete synthetic input
    # set; full resolver and pinned Swagger validation run in CI.
    tool.RUNTIME_INPUT_WHEELS = required - {"fastapi-offline"}
    for group, names in (("runtime", tool.RUNTIME_INPUT_WHEELS), ("backend", {"setuptools", "wheel"})):
        folder = inputs / group
        (folder / "requirements.lock").write_bytes(tool.lock_bytes(folder, required=names))
    (project / "requirements").mkdir()
    for group, relative in tool.SOURCE_LOCKS.items():
        shutil.copyfile(inputs / group / "requirements.lock", project / relative)
    manifest = tool._resolved_manifest(project, inputs)
    (inputs / "resolved.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert tool.validate_resolved_inputs(project, inputs) == manifest
    wheel = next((inputs / "runtime").glob("*.whl"))
    original = wheel.read_bytes()
    wheel.write_bytes(original + b"corrupt")
    with pytest.raises(ValueError, match="resolved input lock mismatch"):
        tool.validate_resolved_inputs(project, inputs)
    wheel.write_bytes(original)
    # A wheel that the committed lock does not name is refused, even when the
    # download folder agrees with itself.
    committed = project / tool.SOURCE_LOCKS["runtime"]
    approved = committed.read_text(encoding="utf-8")
    committed.write_text(approved.replace(hashlib.sha256(original).hexdigest(), "0" * 64), encoding="utf-8")
    with pytest.raises(ValueError, match="not in the dependency lock"):
        tool.validate_resolved_inputs(project, inputs)
    committed.write_text(approved, encoding="utf-8")
    with (project / "pyproject.toml").open("a", encoding="utf-8") as stream:
        stream.write("\n# changed recipe\n")
    with pytest.raises(ValueError, match="identity mismatch"):
        tool.validate_resolved_inputs(project, inputs)


def test_wheel_lock_ignores_nested_vendor_metadata_and_rejects_ambiguous_root(tmp_path: Path) -> None:
    tool_spec = importlib.util.spec_from_file_location(
        "wheelhouse_vendor_fixture", ROOT / "controller/utilities/install/control-station-wheelhouse.py")
    assert tool_spec and tool_spec.loader
    tool = importlib.util.module_from_spec(tool_spec)
    tool_spec.loader.exec_module(tool)
    wheel = tmp_path / "setuptools-84.2.1-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("setuptools-84.2.1.dist-info/METADATA", "Name: setuptools\nVersion: 84.2.1\n")
        archive.writestr("setuptools/_vendor/packaging-26.4.dist-info/METADATA", "Name: packaging\nVersion: 26.4\n")
    lock = tool.lock_bytes(tmp_path, required={"setuptools"})
    assert lock.startswith(b"setuptools==84.2.1 --hash=sha256:")
    assert b"packaging==" not in lock
    with zipfile.ZipFile(wheel, "a") as archive:
        archive.writestr("other-1.0.dist-info/METADATA", "Name: other\nVersion: 1.0\n")
    with pytest.raises(ValueError, match="invalid wheel metadata"):
        tool.lock_bytes(tmp_path, required={"setuptools"})


def test_console_component_cache_uses_distinct_isolated_npm_configs(tmp_path: Path, monkeypatch) -> None:
    import os
    import shutil

    cache_spec = importlib.util.spec_from_file_location(
        "console_component_cache", ROOT / "tools/ci/component-artifact-cache.py")
    assert cache_spec and cache_spec.loader
    cache = importlib.util.module_from_spec(cache_spec)
    cache_spec.loader.exec_module(cache)
    monkeypatch.setenv("NPM_CONFIG_USERCONFIG", "/untrusted/user")
    monkeypatch.setenv("NPM_CONFIG_GLOBALCONFIG", "/untrusted/global")
    monkeypatch.setenv("VITE_UNTRUSTED", "not-an-input")
    monkeypatch.setenv("PLASMA_UNTRUSTED", "not-an-input")
    home = tmp_path / "home"
    home.mkdir()
    env = cache.console_environment(home)
    user = Path(env["NPM_CONFIG_USERCONFIG"])
    global_config = Path(env["NPM_CONFIG_GLOBALCONFIG"])
    assert user != global_config
    assert user.parent == global_config.parent == home
    assert user.read_bytes() == global_config.read_bytes() == b""
    assert not os.path.samefile(user, global_config)
    assert env["HOME"] == str(home)
    assert "VITE_UNTRUSTED" not in env
    assert "PLASMA_UNTRUSTED" not in env
    assert env["PLASMA_COMPONENT_CACHE_BUILD"] == "1"
    # Run the real npm config resolver when the test runner provides Node.
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if npm:
        command = [npm]
        if os.name == "nt":
            # Invoke the bundled CLI without the batch shim's shell and host profile.
            node_root = Path(npm).parent
            command = [str(node_root / "node.exe"),
                       str(node_root / "node_modules/npm/bin/npm-cli.js")]
            env.update(SystemRoot=os.environ["SystemRoot"], USERPROFILE=str(home))
        result = subprocess.run([*command, "--version"], cwd=home, env=env,
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr


def test_controller_product_staging_excludes_source_qualification(tmp_path: Path):
    tool = runtime._wheelhouse_tool()
    source = tmp_path / "source"
    tool.stage_product_source(ROOT / "software/python", source)
    original = ROOT / "software/python"
    sources = tool.package_sources(original)
    # Research is a separate source root: nothing of it is a Product module,
    # under any package, and no research module name reappears in Product.
    research = {path.stem for path in (ROOT / "catalog").rglob("*.py")
                if "tests" not in path.relative_to(ROOT / "catalog").parts}
    assert {"programming_qualification", "catalog_engineering_repository", "ic_support"} <= research
    staged = {path.stem for path in source.rglob("*.py")}
    assert not research & staged, sorted(research & staged)
    assert not (source / tool.RESEARCH_PACKAGE).exists()
    for package, directory in sources.items():
        assert package.split(".", 1)[0] != tool.RESEARCH_PACKAGE, package
    for child in ("catalog_product_projection", "catalog_sqlite_selector", "catalog_sqlite_repository"):
        package = "plasma_web." + child
        relative = "plasma_web/" + child + "/__init__.py"
        implementation = sources[package] / "__init__.py"
        assert (source / relative).read_bytes() == implementation.read_bytes()
        assert not (original / "plasma_web" / (child + ".py")).exists()
        assert not (source / "plasma_web" / (child + ".py")).exists()
        roots = tool.package_source_roots(sources)
        probe = f"import {package} as p; assert p.__file__ == {str(implementation)!r}"
        subprocess.run([sys.executable, "-I", "-S", "-B", "-c",
                        f"import sys; sys.path[:0] = {roots!r}; {probe}"], cwd=tmp_path, check=True)
    assert (source / "plasma_web/catalog_sqlite_repository/__main__.py").read_bytes() == (sources["plasma_web.catalog_sqlite_repository"] / "__main__.py").read_bytes()
    for roots in (tool.package_source_roots(sources), [str(source.resolve())]):
        cli = subprocess.run([sys.executable, "-I", "-S", "-B", "-c",
                              f"import sys, runpy; sys.path[:0] = {roots!r}; sys.argv = ['plasma_web.catalog_sqlite_repository', '--help']; runpy.run_module('plasma_web.catalog_sqlite_repository', run_name='__main__')"],
                             cwd=tmp_path, check=True, capture_output=True, text=True, timeout=30)
        assert "--seed-product" in cli.stdout and "--restore" in cli.stdout
    for relative in ("plasma_web/device_catalog.py", "plasma_manager/asgi.py",
                     "plasma_manager/persistence.py", "plasma_manager/observation.py",
                     "plasma_manager/programming_profiles.py",
                     "plasma_manager/programming_batch.py", "plasma_manager/registry.py"):
        package, filename = relative.split("/", 1)
        assert (source / relative).read_bytes() == (sources[package] / filename).read_bytes()
    for package in ("plasma_web.mock_runtime_settings",
                    "plasma_web.shared_image_mock_provider", "plasma_core.mock_flash",
                    "plasma_core.mock_image_store", "plasma_core.mock_profile", "plasma_core.mock_profile_io",
                    "plasma_interfaces.mock", "plasma_server.mock_ppu",
                    "plasma_server.mock_fleet_role", "plasma_server.mock_resources"):
        parent, child = package.split(".")
        relative = parent + "/" + child + "/__init__.py"
        mock_source = sources[package] / "__init__.py"
        assert mock_source == ROOT / "software/mock/src" / relative
        assert (source / relative).read_bytes() == mock_source.read_bytes()
        assert not (original / parent / (child + ".py")).exists()
        assert not (source / parent / (child + ".py")).exists()
    for module in ("plasma_server.mock_ppu", "plasma_server.mock_fleet_role"):
        relative = module.replace(".", "/") + "/__main__.py"
        assert (source / relative).read_bytes() == (sources[module] / "__main__.py").read_bytes()
    # The regular parents retain their public exports while composing the
    # shared Mock children. Check concrete origins under both source layouts.
    for roots, expected_root in ((tool.package_source_roots(sources), ROOT / "software/mock/src"),
                                 ([str(source.resolve())], source.resolve())):
        probe = """from pathlib import Path
from plasma_core import ErrorCode, PlasmaError, JobRequest
from plasma_core.errors import ErrorCode as ExpectedErrorCode
from plasma_core import mock_flash, mock_image_store, mock_profile, mock_profile_io
from plasma_interfaces import MockInterface, mock
from plasma_server import mock_ppu, mock_fleet_role, mock_resources
assert MockInterface is mock.MockInterface
assert all(Path(m.__file__).resolve().is_relative_to(expected_root)
           for m in (mock, mock_ppu, mock_fleet_role, mock_resources))
assert ErrorCode is ExpectedErrorCode
assert all(Path(m.__file__).resolve().is_relative_to(expected_root)
           for m in (mock_flash, mock_image_store, mock_profile, mock_profile_io))
"""
        subprocess.run([sys.executable, "-I", "-B", "-c",
                        f"import sys; from pathlib import Path; sys.path[:0] = {roots!r}; expected_root = Path({str(expected_root)!r}); exec({probe!r})"],
                       cwd=tmp_path, check=True, timeout=30)
        for module in ("plasma_server.mock_ppu", "plasma_server.mock_fleet_role"):
            cli = subprocess.run([sys.executable, "-I", "-B", "-c",
                                  f"import sys, runpy; sys.path[:0] = {roots!r}; sys.argv = [{module!r}, '--help']; runpy.run_module({module!r}, run_name='__main__')"],
                                 cwd=tmp_path, check=True, capture_output=True, text=True, timeout=30)
            assert "usage:" in cli.stdout
    assert not (source / "demo").exists()


def test_product_wheel_rejects_engineering_member(tmp_path: Path):
    tool = runtime._wheelhouse_tool()
    wheel = tmp_path / "plasma_multichannel-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("plasma_multichannel-1.0.dist-info/METADATA",
                         "Metadata-Version: 2.1\nName: plasma-multichannel\nVersion: 1.0\n")
        archive.writestr("catalog/qualification/stm32f7_qualification.py", "# research-only")
    with pytest.raises(ValueError, match="research modules in product Wheel"):
        tool.lock_bytes(tmp_path, required={"plasma-multichannel"})


def test_controller_wheel_cache_key_ignores_source_qualification(tmp_path: Path, monkeypatch):
    import shutil
    import tomllib
    tool = runtime._wheelhouse_tool()
    target = tool.release_target()
    if target["platform"] != "linux" or target["architecture"] != "x86_64":
        pytest.skip("Controller component cache is Linux x86_64 only")
    cache_path = ROOT / "tools/ci/component-artifact-cache.py"
    spec = importlib.util.spec_from_file_location("icpn_sep_cache", cache_path)
    assert spec and spec.loader
    cache = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cache)
    repo = tmp_path / "repo"
    project = repo / "software/python"
    original = ROOT / "software/python"
    project.mkdir(parents=True)
    config = tomllib.loads((original / "pyproject.toml").read_text())
    for name in ("pyproject.toml", config["project"]["readme"]):
        shutil.copy2(original / name, project / name)
    shutil.copytree(original / "requirements", project / "requirements")
    # Flatten only the Manager in this historical-layout fixture. Preserve
    # the independently mapped Storage child so it remains a distinct input.
    manifest = project / "pyproject.toml"
    manager_mapping = config["tool"]["setuptools"]["package-dir"].pop("plasma_manager")
    manager_line = 'plasma_manager = "' + manager_mapping + '"\n'
    original_text = manifest.read_text(encoding="utf-8")
    assert original_text.count(manager_line) == 1
    manifest.write_text(original_text.replace(manager_line, ""), encoding="utf-8")
    assert tomllib.loads(manifest.read_text()) == config
    for package, directory in tool.package_sources(original).items():
        target = project / package if package == "plasma_manager" else repo / directory.relative_to(ROOT)
        shutil.copytree(directory, target,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
    for name in ("controller/utilities/install/control-station-wheelhouse.py", "tools/ci/component-artifact-cache.py"):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, path)
    # The Research source root sits beside the Product sources in the same Git tree.
    shutil.copytree(ROOT / "catalog", repo / "catalog",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "tests"))
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()
    git("init", "-q")
    git("config", "user.name", "Component fixture")
    git("config", "user.email", "component@example.invalid")
    def commit(message):
        git("add", "-A")
        git("commit", "-qm", message)
    commit("baseline")
    # Keep the resolved dependency identity constant; the actual source key
    # still comes from committed bytes via the canonical CBO function.
    monkeypatch.setattr(tool, "validate_resolved_inputs", lambda *_: {"fixture": "same"})
    monkeypatch.setattr(cache, "load_script", lambda *_: tool)
    def key():
        return cache.key_for(cache.controller_inputs(repo, cache.CONTROLLER_WHEELHOUSE, tmp_path))
    baseline = key()
    for name in ("catalog/qualification/stm32f7_qualification.py",
                 "catalog/qualification/programming_qualification.py",
                 "catalog/research/ic_support.py",
                 "catalog/catalog_engineering_repository.py"):
        engineering = repo / name
        engineering.write_bytes(engineering.read_bytes() + b"\n# research-only change\n")
        commit("research delta " + name)
        assert key() == baseline, name
    product = tool.package_sources(project)["plasma_web.catalog_product_projection"] / "__init__.py"
    product.write_bytes(product.read_bytes() + b"\n# product validation change\n")
    commit("product delta")
    assert key() != baseline

    # The same package namespace can move to its Controller-owned source root.
    # Verify actual staged bytes and cache input identity, not just path strings.
    flat = tmp_path / "flat"
    tool.stage_product_source(project, flat)
    before_move = key()
    manager = project / "plasma_manager"
    relocated = repo / "controller/manager/src/plasma_manager"
    relocated.parent.mkdir(parents=True)
    manager.rename(relocated)
    manifest = project / "pyproject.toml"
    text = manifest.read_text(encoding="utf-8")
    assert "plasma_manager =" not in text
    manifest.write_text(text.replace("[tool.setuptools.package-dir]\n",
                                    "[tool.setuptools.package-dir]\n" + manager_line), encoding="utf-8")
    commit("isolated Manager source move")
    assert tool.package_sources(project)["plasma_manager"] == relocated
    inputs = cache.controller_inputs(repo, cache.CONTROLLER_WHEELHOUSE, tmp_path)
    assert "controller/manager/src/plasma_manager/asgi.py" in inputs["files"]
    assert "controller/storage/src/plasma_web/catalog_product_projection/__init__.py" in inputs["files"]
    assert "software/python/plasma_web/catalog_product_projection.py" not in inputs["files"]
    assert "controller/storage/src/plasma_web/catalog_sqlite_selector/__init__.py" in inputs["files"]
    assert "software/python/plasma_web/catalog_sqlite_selector.py" not in inputs["files"]
    assert "controller/storage/src/plasma_web/catalog_sqlite_repository/__init__.py" in inputs["files"]
    assert "controller/storage/src/plasma_web/catalog_sqlite_repository/__main__.py" in inputs["files"]
    assert "software/python/plasma_web/catalog_sqlite_repository.py" not in inputs["files"]
    for child in ("mock_runtime_settings", "shared_image_mock_provider"):
        assert f"software/mock/src/plasma_web/{child}/__init__.py" in inputs["files"]
        assert f"software/python/plasma_web/{child}.py" not in inputs["files"]
    for child in ("mock_flash", "mock_image_store", "mock_profile", "mock_profile_io"):
        assert f"software/mock/src/plasma_core/{child}/__init__.py" in inputs["files"]
        assert f"software/python/plasma_core/{child}.py" not in inputs["files"]
    for package in ("plasma_interfaces.mock", "plasma_server.mock_ppu",
                    "plasma_server.mock_fleet_role", "plasma_server.mock_resources"):
        relative = package.replace(".", "/")
        assert f"software/mock/src/{relative}/__init__.py" in inputs["files"]
        assert f"software/python/{relative}.py" not in inputs["files"]
    for relative in ("plasma_server/mock_ppu", "plasma_server/mock_fleet_role"):
        assert f"software/mock/src/{relative}/__main__.py" in inputs["files"]
    assert "software/python/plasma_manager/asgi.py" not in inputs["files"]
    assert key() != before_move
    staged = tmp_path / "relocated"
    tool.stage_product_source(project, staged)
    assert cache.tree_records(flat) == cache.tree_records(staged)
    del config["tool"]["setuptools"]["package-dir"]
    assert tomllib.loads((staged / "pyproject.toml").read_text()) == config
    (relocated / "asgi.py").write_bytes((relocated / "asgi.py").read_bytes() + b"\n# mapped source delta\n")
    moved_key = cache.key_for(inputs)
    commit("mapped Manager delta")
    assert key() != moved_key
    manager.mkdir()
    with pytest.raises(ValueError, match="duplicate package source"):
        tool.package_sources(project)


def test_source_only_catalog_repository_is_absent_from_staged_product(tmp_path: Path):
    tool = runtime._wheelhouse_tool()
    source = tmp_path / "source"
    tool.stage_product_source(ROOT / "software/python", source)
    probe = """import importlib.util, sys\nfrom plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository\nfrom plasma_web.catalog_product_projection import validate_product_qualification\nimport plasma_web.legacy_device_selector\nassert importlib.util.find_spec("catalog") is None\nassert not any("catalog_engineering" in name for name in sys.modules)\n"""
    # A native namespace can merge installed site-packages into a staged tree.
    # Disable site discovery so this checks only the staged product and stdlib.
    subprocess.run([sys.executable, "-I", "-S", "-B", "-c",
                    f"import sys; sys.path.insert(0, {str(source)!r}); exec({probe!r})"],
                   cwd=tmp_path, check=True, timeout=30)


def test_split_namespace_package_source_and_artifacts(tmp_path: Path, monkeypatch):
    import zipapp
    tmp_path = tmp_path.resolve()
    tool = runtime._wheelhouse_tool()
    project = tmp_path / "software/python"
    gateway = project / "plasma_web"
    catalog = tmp_path / "controller/storage/src/plasma_web/catalog_probe"
    gateway.mkdir(parents=True)
    catalog.mkdir(parents=True)
    (gateway / "gateway.py").write_text("value = 40\n")
    (catalog / "__init__.py").write_text("from ..gateway import value\nresult = value + 2\n")
    (project / "README.md").write_text("fixture\n")
    (project / "pyproject.toml").write_text(
        '[project]\nname = "probe"\nversion = "1.0"\nreadme = "README.md"\n'
        '[tool.setuptools]\npackages = ["plasma_web", "plasma_web.catalog_probe"]\n'
        '[tool.setuptools.package-dir]\n'
        '"plasma_web.catalog_probe" = "../../controller/storage/src/plasma_web/catalog_probe"\n')
    sources = tool.package_sources(project)
    roots = tool.package_source_roots(sources)
    assert set(roots) == {str(project), str(catalog.parents[1])}
    assert json.loads(runtime._python_source_roots(tmp_path)) == roots
    probe = "from plasma_web.catalog_probe import result; assert result == 42"
    subprocess.run([sys.executable, "-I", "-S", "-B", "-c",
                    f"import sys; sys.path[:0] = {roots!r}; {probe}"], cwd=tmp_path, check=True)
    staged = tmp_path / "staged"
    tool.stage_product_source(project, staged)
    assert (staged / "plasma_web/catalog_probe/__init__.py").read_bytes() == (catalog / "__init__.py").read_bytes()
    assert not (staged / "plasma_web/__init__.py").exists()
    # A namespace parent has no __file__; verify the imported implementation,
    # rather than treating the package container as a source artifact.
    source_probe = "import plasma_web.catalog_probe as catalog; assert catalog.__file__.startswith(sys.path[0])"
    subprocess.run([sys.executable, "-I", "-S", "-B", "-c",
                    f"import sys; sys.path.insert(0, {str(staged)!r}); {source_probe}"], cwd=tmp_path, check=True)
    subprocess.run([sys.executable, "-I", "-S", "-B", "-c",
                    f"import sys; sys.path.insert(0, {str(staged)!r}); {probe}"], cwd=tmp_path, check=True)
    app = tmp_path / "app"
    app.mkdir()
    for name in ("plasma_web", "plasma_web.catalog_probe", "plasma_web.gateway"):
        runtime._copy_traced_module(name, sources, app)
    (app / "__main__.py").write_text(probe + "\n")
    archive = tmp_path / "probe.pyz"
    zipapp.create_archive(app, archive)
    subprocess.run([sys.executable, "-I", "-S", "-B", str(archive)], cwd=tmp_path, check=True)
    # A separate PPU artifact has the Gateway namespace portion but no Catalog
    # child. Test actual archive import origin as well as absence of the child.
    ppu = tmp_path / "ppu"
    ppu.mkdir()
    runtime._copy_traced_module("plasma_web", sources, ppu)
    runtime._copy_traced_module("plasma_web.gateway", sources, ppu)
    (ppu / "__main__.py").write_text(
        "import sys, importlib.util\n"
        "from plasma_web import gateway\n"
        "assert gateway.__file__.startswith(sys.path[0])\n"
        "assert gateway.value == 40\n"
        "assert importlib.util.find_spec('plasma_web.catalog_probe') is None\n")
    ppu_archive = tmp_path / "ppu.pyz"
    zipapp.create_archive(ppu, ppu_archive)
    subprocess.run([sys.executable, "-I", "-S", "-B", str(ppu_archive)], cwd=tmp_path, check=True)
    # The original root must not retain an importable shadow of the moved child.
    (gateway / "catalog_probe.py").write_text("result = -1\n")
    with pytest.raises(ValueError, match="duplicate package source"):
        tool.package_sources(project)
    (gateway / "catalog_probe.py").unlink()
    (gateway / "__init__.py").touch()
    with pytest.raises(ValueError, match="invalid package source"):
        tool.package_sources(project)


def _locked_versions(path: Path) -> dict[str, str]:
    import re
    return {re.sub(r"[-_.]+", "-", name).lower(): version for name, version in
            re.findall(r"^([A-Za-z0-9._-]+)==([^ ;\\\n]+)", path.read_text(encoding="utf-8"), re.M)}


def test_ci_tests_the_versions_that_the_products_ship() -> None:
    project = ROOT / "software/python"
    tested = _locked_versions(project / "ci-constraints.txt")
    for name in ("controller", "ppu", "build-backend"):
        shipped = _locked_versions(project / f"requirements/{name}.lock")
        assert shipped
        differs = {k: (v, tested.get(k)) for k, v in shipped.items() if k in tested and tested[k] != v}
        assert not differs, f"{name}.lock and ci-constraints.txt differ: {differs}"
    controller = _locked_versions(project / "requirements/controller.lock")
    assert controller.keys() <= tested.keys()
    assert _locked_versions(project / "requirements/ppu.lock").items() <= controller.items()


def test_product_builds_download_only_locked_bytes(monkeypatch, tmp_path: Path) -> None:
    tool = runtime._wheelhouse_tool()
    calls = []

    def refuse(command, **_):
        calls.append(command)
        raise RuntimeError("no network in this test")

    monkeypatch.setattr(tool.subprocess, "run", refuse)
    monkeypatch.setattr(tool.venv, "EnvBuilder", lambda **_: SimpleNamespace(create=lambda _path: None))
    with pytest.raises(RuntimeError, match="no network"):
        tool.build(ROOT / "software/python", tmp_path / "wheelhouse")
    assert len(calls) == 1 and "download" in calls[0] and "--require-hashes" in calls[0]
    assert calls[0][-2:] == ["-r", str(ROOT / "software/python/requirements/controller.lock")]
    assert not (tmp_path / "wheelhouse").exists()


@pytest.mark.parametrize("failure", [None, "download", "--dry-run"])
def test_the_resolver_never_uses_the_pip_of_the_system_python(monkeypatch, tmp_path: Path, failure) -> None:
    """#2109: Ubuntu 24.04 marks its Python as externally managed (PEP 668),
    and its pip 24.0 then refuses ``install``, also as a dry run."""
    tool = runtime._wheelhouse_tool()
    created, calls = [], []

    def create(path):
        assert Path(path).is_dir()
        created.append(Path(path))

    def pip(command, **kwargs):
        assert command[1:3] == ["-m", "pip"] and kwargs["check"] is True
        if command[0] == sys.executable and "install" in command:
            raise subprocess.CalledProcessError(1, command, "externally-managed-environment")
        calls.append(command)
        if failure in command:
            raise subprocess.CalledProcessError(1, command)

    def builder(*, with_pip, system_site_packages):
        assert with_pip is True and system_site_packages is False
        return SimpleNamespace(create=create)

    monkeypatch.setattr(tool.subprocess, "run", pip)
    monkeypatch.setattr(tool.venv, "EnvBuilder", builder)
    monkeypatch.setattr(tool, "lock_bytes", lambda *_args, **_kwargs: b"")
    monkeypatch.setattr(tool, "_resolved_manifest", lambda *_args: {"schema": "test"})
    inputs = tmp_path / "inputs"
    if failure is None:
        assert tool.resolve_inputs(ROOT / "software/python", inputs) == {"schema": "test"}
        assert ["download" in c for c in calls] == [True, False, True, False]
    else:
        with pytest.raises(subprocess.CalledProcessError):
            tool.resolve_inputs(ROOT / "software/python", inputs)
        assert not inputs.exists()
    [environment] = created
    assert all(Path(command[0]).is_relative_to(environment) for command in calls)
    assert not environment.exists()
    assert not any("--break-system-packages" in command for command in calls)
