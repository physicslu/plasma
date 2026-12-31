from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import re
import sys
import tarfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "controller" / "packaging" / "tools" / "windows-control-station-msi.py"
ACCEPTANCE_SCRIPT = REPO_ROOT / "tools/qualification/windows-control-station-installer-acceptance.py"
PRODUCT_BUILD_SCRIPT = REPO_ROOT / "controller" / "web" / "scripts" / "build-product.mjs"
VINEXT_PATCH_SCRIPT = REPO_ROOT / "controller" / "web" / "scripts" / "patch-vinext-windows-static-assets.mjs"


def _load():
    spec = importlib.util.spec_from_file_location("plasma_windows_installer", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_acceptance():
    spec = importlib.util.spec_from_file_location("plasma_windows_installer_acceptance", ACCEPTANCE_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_failed_browser_batch_stays_failed_and_reports_partial_memory(tmp_path, monkeypatch, capsys):
    module = _load_acceptance()
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(module, "_managed_mock_identity", lambda: [("mock-ppu-01",)])
    monkeypatch.setattr(module, "_mock_fleet", lambda *_a, **_k: {})
    monkeypatch.setattr(module, "_assert_mock_not_running",
                        lambda _release: {"processes": 7, "working_set_bytes": 1, "private_bytes": 1})
    sample = {"working_set_bytes": 42, "role_process_candidates": []}
    monkeypatch.setattr(module, "_runtime_memory_sample", lambda _release: sample)
    monkeypatch.setattr(module, "_shared_role_workers", lambda _release, _roles: [])
    monkeypatch.setattr(module, "_direct_installed_manager",
                        lambda _release, _sample: {"pid": 7, "private_bytes": 31})
    cli = tmp_path / "node_modules" / "@playwright" / "test" / "cli.js"
    cli.parent.mkdir(parents=True)
    cli.touch()
    calls = []
    def fail_batch(*args, **kwargs):
        calls.append(1)
        return module.subprocess.CompletedProcess(args, 1, stdout="original batch failure")
    monkeypatch.setattr(module.subprocess, "run", fail_batch)

    with pytest.raises(module.InstallerAcceptanceError, match="did not return one passing proof"):
        module._assert_managed_mock_batch(Path("node.exe"), tmp_path, tmp_path)
    out = capsys.readouterr().out
    assert calls == [1]
    assert "original batch failure" in out
    assert "restart recovery: PASS" not in out
    payload = json.loads(out.split("partial memory (NOT acceptance): ", 1)[1])
    assert payload["completed_batch_ids"] == []
    assert payload["manager_private_bytes_idle_then_after_each_batch"] == [31]


def test_installed_mock_fleet_defaults_and_bounds(tmp_path):
    from plasma_server.mock_ppu._windows_job import mock_fleet_size
    from plasma_server.mock_ppu._windows_pipe import native_mock_host

    config = tmp_path / "mock-fleet.yaml"
    assert mock_fleet_size(config) == (8, 8)
    config.write_text("ppus: 3\nsites_per_ppu: 5\n", encoding="utf-8")
    assert mock_fleet_size(config) == (3, 5)
    for raw in ("ppus: 0\nsites_per_ppu: 8", "ppus: 9\nsites_per_ppu: 8",
                "ppus: true\nsites_per_ppu: 8", "ppus: 8\nsites_per_ppu: 9",
                "ppus: 8", "ppus: 8\nsites_per_ppu: 8\nextra: 1"):
        config.write_text(raw, encoding="utf-8")
        with pytest.raises(ValueError, match="mock-fleet|fleet counts"):
            mock_fleet_size(config)
    assert native_mock_host("127.0.0.1")
    assert all(native_mock_host(f"127.0.80.{n}") for n in range(1, 9))
    assert not any(native_mock_host(host) for host in ("0.0.0.0", "192.168.1.1", "127.0.80.9", "localhost"))


def test_windows_installer_contract_constants_are_pinned() -> None:
    module = _load()
    assert module.WINSW_VERSION == "2.12.0"
    assert module.WINSW_X64_SHA256 == "05b82d46ad331cc16bdc00de5c6332c1ef818df8ceefcd49c726553209b3a0da"
    assert module.WIX_TOOLSET_VERSION == "5.0.2"
    assert module.normalize_architecture("AMD64") == "x86_64"
    with pytest.raises(module.WindowsInstallerError):
        module.normalize_architecture("arm64")


def test_msi_version_rejects_non_semver_and_accepts_prerelease() -> None:
    module = _load()
    assert module._msi_version("1.2.3") == "1.2.3"
    assert module._msi_version("1.2.3-rc.1") == "1.2.3"
    with pytest.raises(module.WindowsInstallerError):
        module._msi_version("1.2")


def test_winsw_hash_fails_closed(tmp_path: Path) -> None:
    module = _load()
    winsw = tmp_path / "WinSW-x64.exe"
    winsw.write_bytes(b"not-winsw")
    with pytest.raises(module.WindowsInstallerError, match="SHA-256 mismatch"):
        module.verify_winsw(winsw)


def test_windows_service_launchers_only_use_bundled_runtimes() -> None:
    from xml.etree import ElementTree

    windows = REPO_ROOT / "controller" / "packaging" / "windows"
    manager = ElementTree.parse(windows / "plasma-manager-service.xml").getroot()
    console = ElementTree.parse(windows / "plasma-console-service.xml").getroot()
    assert manager.findtext("executable") == r"%BASE%\..\manager-venv\Scripts\python.exe"
    assert console.findtext("executable") == r"%BASE%\..\host-runtime\node\node.exe"
    assert '-I -B' in manager.findtext("arguments")
    assert r'runtime\manager\run-manager.py' in manager.findtext("arguments")
    assert r'--require "%BASE%\console-environment.cjs"' in console.findtext("arguments")
    assert r'runtime\console\server.js' in console.findtext("arguments")
    assert manager.find("env[@name='PYTHONDONTWRITEBYTECODE']").get("value") == "1"
    assert manager.find("env[@name='PLASMA_WINDOWS_MOCK_ROOT']").get("value") == r"%ProgramData%\Plasma\mock-ppu"
    assert console.find("env[@name='HOST']").get("value") == "127.0.0.1"
    assert all(service.findtext("stoptimeout") == "15 sec" for service in (manager, console))
    assert not list(windows.glob("run-*.ps1"))


def test_product_build_applies_version_pinned_vinext_windows_asset_patch() -> None:
    package = json.loads((REPO_ROOT / "controller" / "web" / "package.json").read_text(encoding="utf-8"))
    build_source = PRODUCT_BUILD_SCRIPT.read_text(encoding="utf-8")
    patch_source = VINEXT_PATCH_SCRIPT.read_text(encoding="utf-8")

    assert package["devDependencies"]["vinext"] == "0.0.50"
    assert 'PINNED_VINEXT_VERSION = "0.0.50"' in patch_source
    assert 'path.relative(base, batch[j]).split(path.sep).join("/")' in patch_source
    assert "matches.length !== 1" in patch_source
    assert "patchVinextWindowsStaticAssets" in build_source
    assert "Applied pinned vinext Windows static-asset compatibility patch" in build_source


def test_installer_count_excludes_only_bound_venv_shims():
    module = _load_acceptance()
    release = Path("C:/Program Files/Plasma/releases/test")
    roles = ["bootstrap", "gateway", "runtime"]
    workers = [{"role": role, "pid": 200 + i, "parent": 100 + i,
                "image": str(release / "host-runtime/python/python.exe")}
               for i, role in enumerate(roles)]
    shims = [{"role": role, "pid": 100 + i, "parent": 30,
              "image": str(release / "manager-venv/Scripts/python.exe")}
             for i, role in enumerate(roles)]
    assert module._shared_role_workers(release, workers) == roles
    assert module._shared_role_workers(release, workers + shims) == roles
    for invalid in (workers[:-1] + shims, workers + shims + [{**workers[0], "pid": 999}],
                    workers + [{**shims[0], "pid": 999}],
                    workers + [{**shims[0], "image": "C:/unrelated/python.exe"}]):
        with pytest.raises(module.InstallerAcceptanceError, match="observed"):
            module._shared_role_workers(release, invalid)


def test_windows_acceptance_requires_packaged_css_and_javascript_assets() -> None:
    module = _load_acceptance()
    html = """
    <html>
      <head><link rel="stylesheet" href="/assets/app-123.css"></head>
      <body><script type="module" src="/assets/app-456.js"></script></body>
    </html>
    """
    assert module._console_asset_paths(html) == (
        "/assets/app-123.css",
        "/assets/app-456.js",
    )

    source = ACCEPTANCE_SCRIPT.read_text(encoding="utf-8")
    assert "Console HTML does not reference any packaged CSS assets" in source
    assert "Console HTML does not reference any packaged JavaScript assets" in source
    assert "Windows installer Control Station entry/assets after SCM restart: PASS" in source


def _runtimes():
    return _load()._runtimes_tool()


PYTHON_FILES = ("python.exe", "python3.dll", "python312.dll", "LICENSE.txt",
                "Lib/venv/__init__.py", "Lib/ensurepip/__init__.py", "Lib/ensurepip/_bundled/pip-test.whl",
                "DLLs/_socket.pyd", "Lib/site-packages/build_only.py")


def _python_archive(path: Path, files: dict[str, bytes], link: str | None = None) -> None:
    with tarfile.open(path, "w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(f"python/{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        if link:
            info = tarfile.TarInfo("python/Lib/link.py")
            info.type, info.linkname = tarfile.SYMTYPE, link
            archive.addfile(info)


def _locked_archives(root: Path, module, monkeypatch: pytest.MonkeyPatch, link: str | None = None) -> Path:
    """A copy of small archives, and a lock with their hashes."""
    root.mkdir(parents=True)
    _python_archive(root / "python.tar.gz", {name: (name + "\n").encode() for name in PYTHON_FILES}, link)
    with zipfile.ZipFile(root / "node.zip", "w") as archive:
        for name in ("node-v1/node.exe", "node-v1/LICENSE", "node-v1/npm.cmd"):
            archive.writestr(name, name)
    tool = module._runtimes_tool()
    lock = tool.load_lock()
    for name, file in (("python", "python.tar.gz"), ("node", "node.zip")):
        lock[name]["archives"]["windows-x86_64"] = {
            "url": f"https://example.invalid/{file}", "sha256": hashlib.sha256((root / file).read_bytes()).hexdigest()}
    monkeypatch.setattr(tool, "load_lock", lambda: lock)
    monkeypatch.setattr(module, "_runtimes_tool", lambda: tool)
    return root


def test_stage_and_wix_source_keep_scm_mutable_config_and_bundled_runtime_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load()
    repo = tmp_path / "repo"
    packaging = repo / "controller" / "packaging" / "windows"
    packaging.mkdir(parents=True)
    for name in (
        "console-environment.cjs",
        "plasma-manager-service.xml",
        "plasma-console-service.xml",
        "LICENSE-WINSW.txt",
    ):
        (packaging / name).write_text(name + "\n", encoding="utf-8")

    licenses = repo / "controller/packaging/licenses"
    licenses.mkdir()
    (licenses / "python-components.txt").write_text("licenses\n", encoding="utf-8")

    runtime = tmp_path / "runtime"
    (runtime / "console").mkdir(parents=True)
    (runtime / "manager").mkdir(parents=True)
    (runtime / "console" / "server.js").write_text("console\n", encoding="utf-8")
    (runtime / "manager" / "run-manager.py").write_bytes(b"manager")
    archives = _locked_archives(tmp_path / "archives", module, monkeypatch)
    winsw = tmp_path / "WinSW-x64.exe"
    winsw.write_bytes(b"winsw-test")
    monkeypatch.setattr(module, "WINSW_X64_SHA256", hashlib.sha256(winsw.read_bytes()).hexdigest())

    release_id = "1.2.3-abcdef123456"
    release_root, seed = module.stage_payload(
        repo_root=repo,
        runtime_dir=runtime,
        staging_root=tmp_path / "stage",
        version="1.2.3",
        release_id=release_id,
        source_release={"git_sha": "abcdef123456" + "0" * 28, "target": "windows-x86_64"},
        winsw_exe=winsw,
        runtime_archives=archives,
    )
    assert (release_root / "bin" / "plasma-manager-service.exe").is_file()
    assert (release_root / "bin" / "plasma-console-service.exe").is_file()
    assert (release_root / "THIRD_PARTY_LICENSES" / "WinSW.txt").is_file()
    assert (release_root / "host-runtime" / "python" / "python.exe").is_file()
    assert (release_root / "host-runtime" / "node" / "node.exe").is_file()
    assert (release_root / "host-runtime" / "python" / "LICENSE.txt").is_file()
    assert (release_root / "host-runtime" / "node" / "LICENSE.txt").is_file()
    assert not (release_root / "host-runtime/python/python312._pth").exists()
    assert not (release_root / "host-runtime/python/Lib/site-packages").exists()
    assert (release_root / "host-runtime/python/Lib/ensurepip/_bundled/pip-test.whl").is_file()
    assert "ppus: []" in (seed / "manager.yaml").read_text(encoding="utf-8")

    manifest = json.loads((release_root / "windows-installer.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 2
    assert manifest["release_id"] == release_id
    assert manifest["program_files_root"] == rf"%ProgramFiles%\Plasma\releases\{release_id}"
    assert manifest["runtime_ownership"] == "bundled"
    assert "external_prerequisites" not in manifest
    lock = module._runtimes_tool().load_lock()
    for name in ("python", "node"):
        bundled = manifest["bundled_runtimes"][name]
        assert bundled["version"] == lock[name]["version"]
        assert bundled["archive_sha256"] == lock[name]["archives"]["windows-x86_64"]["sha256"]
    assert (release_root / "THIRD_PARTY_LICENSES" / "Python-components.txt").is_file()

    wxs = tmp_path / "installer.wxs"
    module.generate_wix_source(
        release_root=release_root,
        program_data_seed=seed,
        version="1.2.3",
        release_id=release_id,
        output_path=wxs,
    )
    text = wxs.read_text(encoding="utf-8")
    assert '<Files Directory="PlasmaVersion"' in text
    assert f'Name="{release_id}"' in text
    assert 'Name="PlasmaManager"' in text
    assert 'Name="PlasmaControlStationConsole"' in text
    assert 'ServiceDependency Id="PlasmaManager"' in text
    assert 'Start="install"' in text
    assert 'Action="PrepareManagerVenv" Before="StartServices"' in text
    assert 'Execute="rollback"' in text
    assert 'Schedule="afterInstallInitialize"' in text
    assert 'AllowSameVersionUpgrades="yes"' in text
    assert 'Action="RestoreRemovedManagerVenv" After="StopServices"' in text
    assert 'Action="RemoveManagerVenv" After="RestoreRemovedManagerVenv"' in text
    assert 'NOT UPGRADINGPRODUCTCODE' not in text
    assert ' -I -B &quot;' in text
    assert 'Remove="uninstall"' in text
    assert 'Permanent="yes"' in text
    assert 'NeverOverwrite="yes"' in text
    assert "Task Scheduler" not in text
    # #1868: a bounded restart of the Manager only, set where the service is made.
    config = ('<util:ServiceConfig FirstFailureActionType="restart" SecondFailureActionType="restart" '
              'ThirdFailureActionType="none"')
    assert text.count("<util:ServiceConfig") == 1
    assert 'Name="PlasmaManager"' in text[:text.index(config)] and config in text
    assert 'Name="PlasmaControlStationConsole"' in text[text.index(config):]
    assert 'RestartServiceDelayInSeconds="10" ResetPeriodInDays="1"' in text


def test_msi_filename_is_source_sha_qualified() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    assert 'release_id(version, source_git_sha)' in source
    assert 'plasma-control-station-{identity}-windows-x86_64.msi' in source


def test_upgrade_rejects_tampered_native_artifact(tmp_path):
    import hashlib
    acceptance = _load_acceptance()
    artifact = tmp_path / "candidate.msi"
    artifact.write_bytes(b"installer fixture")
    sidecar = artifact.with_suffix(artifact.suffix + ".sha256")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    sidecar.write_text(f"{digest}  {artifact.name}\n", encoding="utf-8")
    acceptance._verify_installer_digest(artifact)
    artifact.write_bytes(b"tampered")
    with pytest.raises(acceptance.InstallerAcceptanceError, match="identity mismatch"):
        acceptance._verify_installer_digest(artifact)


def test_upgrade_requires_actual_durable_registry_and_config(tmp_path):
    acceptance = _load_acceptance()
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


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows kernel Job Objects")
@pytest.mark.parametrize("launcher_dies", [False, True])
def test_manager_owned_mock_stops_completely_and_its_death_is_only_a_state(tmp_path, monkeypatch, launcher_dies):
    import subprocess
    import time
    from plasma_server.mock_ppu import _windows_job as job

    pids = tmp_path / "pids"
    script = ("import os, pathlib, subprocess, sys, time\n"
              "from plasma_server.mock_ppu._windows_job import own_launcher_process_tree\n"
              "own_launcher_process_tree()\n"
              "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
              f"p = pathlib.Path({str(pids)!r}); t = p.with_suffix('.tmp')\n"
              "t.write_text(f'{os.getpid()} {child.pid}'); t.replace(p); time.sleep(60)\n")
    popen = subprocess.Popen
    mock = job.WindowsMockProcess(root=tmp_path / "mock-ppu", control_plane=tmp_path,
                                  manager_url="http://127.0.0.1:18180")
    assert mock.state() == "stopped"
    for _ in range(2):          # a second start gets its own Job
        pids.unlink(missing_ok=True)
        with monkeypatch.context() as patched:      # only the launcher command is replaced
            patched.setattr(subprocess, "Popen",
                            lambda _command, env: popen([sys.executable, "-c", script], env=env))
            mock.start()
        try:
            deadline = time.monotonic() + 20
            while not pids.is_file():
                assert time.monotonic() < deadline and mock.state() == "running"
                time.sleep(0.05)
            if launcher_dies:
                mock._child.kill()
                mock._child.wait(timeout=10)
                assert mock.state() == "failed"
        finally:
            mock.stop()
        assert mock.state() == "stopped"
        for pid in pids.read_text().split():
            listed = subprocess.check_output(["tasklist", "/FI", f"PID eq {pid}", "/NH"], text=True)
            assert "python" not in listed.lower()


def test_installed_manager_entry_never_starts_the_mock_but_always_has_a_catalog():
    source = (REPO_ROOT / "controller/packaging/tools/control-station-runtime.py").read_text(encoding="utf-8")
    entry = source.split("def _manager_entrypoint", 1)[1].split("\ndef ", 1)[0]
    assert "run_with_manager" not in entry and "restrict_installed_credentials" in entry
    assert entry.index("--seed-catalog', db]") < entry.rindex('"main()')


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows kernel Job Objects")
def test_native_mock_job_kills_its_child_when_the_supervisor_stops(tmp_path):
    import ctypes as c
    from ctypes import wintypes as w
    import subprocess
    import time

    # Use a disposable supervisor: joining its job must never capture pytest
    # or the installed Manager. Its only child is our test-controlled process.
    child_pid = tmp_path / "child.pid"
    script = """
import pathlib, subprocess, sys
from plasma_server.mock_ppu._windows_job import own_launcher_process_tree
own_launcher_process_tree()
own_launcher_process_tree()
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(45)"],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
target = pathlib.Path(sys.argv[1])
staging = target.with_suffix(".tmp")
staging.write_text(str(child.pid), encoding="ascii")
staging.replace(target)
child.wait()
"""
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    kernel.WaitForSingleObject.restype = w.DWORD
    kernel.TerminateProcess.argtypes = [w.HANDLE, w.UINT]
    kernel.TerminateProcess.restype = w.BOOL
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.CloseHandle.restype = w.BOOL
    handle = None
    with subprocess.Popen([sys.executable, "-c", script, str(child_pid)], stderr=subprocess.PIPE) as launcher:
        try:
            deadline = time.monotonic() + 15
            while not child_pid.is_file() and launcher.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            if launcher.poll() is not None:
                pytest.fail(launcher.stderr.read().decode(errors="replace"))
            assert child_pid.is_file(), "native supervisor never started its child"
            # Keep the kernel handle for exactly this child across supervisor exit.
            handle = kernel.OpenProcess(0x00100001, False, int(child_pid.read_text(encoding="ascii")))
            assert handle, c.WinError(c.get_last_error())
            assert kernel.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT: child still live
            launcher.kill()  # abrupt stop: no cooperative Python cleanup can satisfy this test
            launcher.wait(timeout=5)
            assert kernel.WaitForSingleObject(handle, 8_000) == 0
        finally:
            if launcher.poll() is None:
                launcher.kill()
                launcher.wait(timeout=5)
            if handle:
                if kernel.WaitForSingleObject(handle, 0) == 258:
                    kernel.TerminateProcess(handle, 1)
                kernel.CloseHandle(handle)


def test_windows_mock_pipe_address_is_instance_scoped_and_local():
    from plasma_server.mock_ppu._windows_pipe import pipe_address

    address = pipe_address("a" * 32, "runtime")
    assert address == "\\\\.\\pipe\\plasma-mock-" + "a" * 32 + "-runtime"
    assert pipe_address("a" * 32, "admission") != address
    for instance, role in (("server\\pipe", "runtime"), ("a" * 32, "deployment"),
                           ("a" * 32, "runtime\\.."), ("A" * 32, "runtime")):
        with pytest.raises(ValueError, match="pipe identity"):
            pipe_address(instance, role)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows named-pipe ACLs")
def test_native_mock_pipe_has_only_its_service_sid_and_refuses_first_instance_conflict():
    import _winapi
    import csv
    import ctypes as c
    from ctypes import wintypes as w
    import os
    import secrets
    import subprocess
    from plasma_server.mock_ppu._windows_pipe import open_server_handle, pipe_address

    # Verify the effective kernel ACL, not merely the SDDL template.
    sid = next(csv.reader(
        subprocess.check_output(
            [str(Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe"),
             "/user", "/fo", "csv", "/nh"], text=True).splitlines()
    ))[1]
    advapi = c.WinDLL("advapi32", use_last_error=True)
    kernel = c.WinDLL("kernel32", use_last_error=True)
    advapi.GetSecurityInfo.argtypes = [
        w.HANDLE, c.c_int, w.DWORD, c.c_void_p, c.c_void_p,
        c.c_void_p, c.c_void_p, c.POINTER(c.c_void_p),
    ]
    advapi.GetSecurityInfo.restype = w.DWORD
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        c.c_void_p, w.DWORD, w.DWORD, c.POINTER(w.LPWSTR), c.POINTER(w.DWORD),
    ]
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = w.BOOL
    kernel.LocalFree.argtypes = [c.c_void_p]
    kernel.LocalFree.restype = c.c_void_p
    instance = secrets.token_hex(16)
    handle = open_server_handle(instance, "runtime", first=True)
    descriptor = c.c_void_p()
    sddl = w.LPWSTR()
    client = None
    connect = None
    try:
        assert advapi.GetSecurityInfo(handle, 1, 4, None, None, None, None,
                                     c.byref(descriptor)) == 0  # SE_FILE_OBJECT, DACL
        assert advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, 4, c.byref(sddl), None)
        from plasma_core import windows_state as state
        assert state.current_sid() == sid  # independent whoami identity
        dacl = sddl.value
        assert dacl.startswith("D:P(A;;") and dacl.count("(") == 1
        present, defaulted, acl = w.BOOL(), w.BOOL(), c.c_void_p()
        assert state.security.GetSecurityDescriptorDacl(descriptor, c.byref(present), c.byref(acl), c.byref(defaulted))
        assert present.value
        state.validate_dacl(acl)  # compare real SIDs, including native LA/SY rendering
        with pytest.raises(OSError) as conflict:
            open_server_handle(instance, "runtime", first=True)
        assert conflict.value.winerror == 5
        connect = _winapi.ConnectNamedPipe(handle, overlapped=True)
        client = _winapi.CreateFile(pipe_address(instance, "runtime"), 0xC0000000,
                                     0, 0, 3, _winapi.FILE_FLAG_OVERLAPPED, 0)
        assert _winapi.WaitForSingleObject(connect.event, 5_000) == 0
        assert connect.GetOverlappedResult(False)[1] == 0
    finally:
        if connect is not None:
            connect.cancel()
        if client is not None:
            _winapi.CloseHandle(client)
        _winapi.CloseHandle(handle)
        if sddl:
            kernel.LocalFree(c.cast(sddl, c.c_void_p))
        if descriptor:
            kernel.LocalFree(descriptor)


def test_mock_pipe_connections_retain_no_ctypes_class(monkeypatch):
    """Every accepted connection opens one handle; none may leave a class behind (#1833)."""
    import ctypes as c
    import gc
    from unittest.mock import MagicMock
    from plasma_server.mock_ppu._windows_pipe import open_server_handle

    if sys.platform == "win32":
        from _winapi import CloseHandle as close
    else:   # the real function and real ctypes; only the Win32 libraries are stand-ins
        def library(*_args, **_options):
            def token_information(_token, _kind, info, _length, size):
                size._obj.value = 64
                return info is not None

            def sid_string(_sid, out):
                out._obj.value = "S-1-5-18"
                return True

            fake = MagicMock()
            fake.GetTokenInformation.side_effect = token_information
            fake.ConvertSidToStringSidW.side_effect = sid_string
            return fake

        monkeypatch.setattr(c, "WinDLL", library, raising=False)
        monkeypatch.setattr(c, "get_last_error", lambda: 122, raising=False)
        monkeypatch.setattr(sys, "platform", "win32")
        close = MagicMock()

    def classes_after(connections):
        for _ in range(connections):
            close(open_server_handle("a" * 32, "admission", first=False))
        gc.collect()   # leaves only classes something still refers to
        return len(c.Structure.__subclasses__())

    before = classes_after(1)
    assert classes_after(32) == before


def test_windows_mock_runtime_refuses_physical_sites_or_package_actions(tmp_path):
    from types import SimpleNamespace
    from plasma_server.runtime_control import RuntimeControlError, RuntimeControlServer

    mock = SimpleNamespace(config=SimpleNamespace(sites=[SimpleNamespace(interface="mock")]))
    physical = SimpleNamespace(config=SimpleNamespace(sites=[
        SimpleNamespace(interface="mock"), SimpleNamespace(interface="swd"),
    ]))
    with pytest.raises(RuntimeControlError, match="only Mock Sites"):
        RuntimeControlServer(physical, None, mock_windows_instance="a" * 32)
    with pytest.raises(RuntimeControlError, match="package actions"):
        RuntimeControlServer(mock, None, object(), mock_windows_instance="a" * 32)
    with pytest.raises(RuntimeControlError, match="cannot expose Unix control"):
        RuntimeControlServer(mock, tmp_path / "socket", mock_windows_instance="a" * 32)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows native Runtime named pipe")
def test_windows_mock_runtime_pipe_keeps_connection_lease_and_denies_package_actions():
    import asyncio
    import secrets
    from types import SimpleNamespace
    from plasma_server.mock_ppu._windows_pipe import pipe_address
    from plasma_server.runtime_control import RuntimeControlServer, RuntimeQuiesceGate

    async def verify():
        # Exercise the real Runtime protocol and lease implementation. This is
        # transport coverage, not evidence of MSI or Manager programming.
        gate = RuntimeQuiesceGate()
        instance = secrets.token_hex(16)
        manager = SimpleNamespace(
            config=SimpleNamespace(sites=[SimpleNamespace(interface="mock")]),
            acquire_asset_set_quiesce=gate.acquire_held,
            release_runtime_quiesce=gate.release,
            end_retention=lambda: None,
        )
        control = RuntimeControlServer(manager, None, mock_windows_instance=instance)
        await control.start()

        async def client(operation):
            loop = asyncio.get_running_loop()
            reader = asyncio.StreamReader()
            protocol = asyncio.StreamReaderProtocol(reader)
            transport, _ = await loop.create_pipe_connection(
                lambda: protocol, pipe_address(instance, "runtime"))
            writer = asyncio.StreamWriter(transport, protocol, reader, loop)
            writer.write(json.dumps({"operation": operation}).encode() + b"\n")
            await writer.drain()
            return writer, json.loads(await asyncio.wait_for(reader.readline(), 5))

        try:
            writer, result = await client("hold_asset_activation")
            assert result["ok"] and gate.active()
            assert result["result"]["lease_kind"] == "connection_held"
            denied, result = await client("package_action")
            assert result["ok"] is False
            assert result["error"]["message"] == "package actions are not enabled on this Runtime"
            denied.close()
            await denied.wait_closed()
            assert gate.active(), "a different request cannot release the held lease"
            writer.close()
            await writer.wait_closed()
            for _ in range(50):
                if not gate.active():
                    break
                await asyncio.sleep(0.02)
            assert not gate.active(), "Windows pipe disconnect must release the Runtime lease"
        finally:
            await control.close()

    asyncio.run(verify())


def test_windows_mock_gateway_cannot_choose_the_unauthenticated_host_lab_mode(tmp_path, capsys):
    from plasma_web import gateway_phase3

    with pytest.raises(SystemExit) as error:
        gateway_phase3.main(argv=[
            "--mock-windows-instance", "a" * 32, "--host-lab-unauthenticated-writes",
        ])
    assert error.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err

    with pytest.raises(SystemExit) as error:
        gateway_phase3.main(argv=[
            "--mock-windows-instance", "a" * 32, "--host", "0.0.0.0",
            "--plasma-host", "127.0.0.1", "--ppu-config", str(tmp_path / "not-opened.yaml"),
        ])
    assert error.value.code == 2
    assert "canonical loopback Mock Runtime" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows state ACL and byte-range locks")
def test_native_mock_state_rejects_foreign_acl_reparse_and_competing_writer(tmp_path):
    import os
    import subprocess
    from plasma_core import windows_state as state

    root = tmp_path / "private"
    state.protect_new_directory(root)
    lock = root / "writer.lock"
    fd = state.open_private(lock, os.O_RDWR | os.O_CREAT)
    os.write(fd, b"protected-state")
    try:
        state.flock(fd, state.LOCK_EX | state.LOCK_NB)
        code = """
import os, sys
from pathlib import Path
from plasma_core import windows_state as state
fd = state.open_private(Path(sys.argv[1]), os.O_RDWR)
try:
    state.flock(fd, state.LOCK_EX | state.LOCK_NB)
except BlockingIOError:
    sys.exit(17)
finally:
    os.close(fd)
"""
        assert subprocess.run([sys.executable, "-c", code, str(lock)], timeout=10).returncode == 17
    finally:
        os.close(fd)
    assert subprocess.run([sys.executable, "-c", code, str(lock)], timeout=10).returncode == 0
    link = root / "untrusted-link"
    link.symlink_to(lock)
    with pytest.raises(OSError, match="reparse"):
        state.open_private(link, os.O_RDONLY)
    subprocess.run([str(Path(os.environ["SystemRoot"]) / "System32/icacls.exe"),
                    str(lock), "/grant", "*S-1-1-0:F"], check=True, capture_output=True, timeout=10)
    with pytest.raises(OSError, match="outside its service identity"):
        state.open_private(lock, os.O_RDONLY)
    with pytest.raises(OSError, match="outside its service identity"):
        state.open_private(lock, os.O_WRONLY | os.O_TRUNC)
    assert lock.read_bytes() == b"protected-state"


def _link(kind, link, folder):
    import subprocess
    if kind == "symlink":
        link.symlink_to(folder, target_is_directory=True)
    elif sys.platform != "win32":
        pytest.skip("requires native Windows junctions")
    else:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(folder)],
                       check=True, capture_output=True, timeout=10)


def _stored_set(tmp_path, monkeypatch, declared="fpga/image.json", stored="SET/fpga/image.json"):
    """One real stored Set. ``read`` gets the real path of every file that is read."""
    import os
    spec = importlib.util.spec_from_file_location("native_asset_set", REPO_ROOT / "scripts/ppu_asset_set.py")
    assert spec and spec.loader
    assets = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(assets)
    sha = lambda data: hashlib.sha256(data).hexdigest()  # noqa: E731
    name, prefix = "a" * 64, "payload/packages/image/"
    target = tmp_path / "assets/staged" / name
    package = target / prefix
    (package / "fpga").mkdir(parents=True)
    image = json.dumps({
        "schema": "plasma.fpga.image.v1", "image_id": "image", "firmware_name": "i.bin",
        "firmware_sha256": sha(b"bin"), "board_id": "board", "fpga_part": "part",
        "recovery_name": "base.bin", "recovery_sha256": "0" * 64, "abi_version": 5}).encode()
    place = package / stored[4:] if stored.startswith("SET/") else tmp_path / "assets" / stored
    place = Path(os.path.normpath(place))
    place.parent.mkdir(parents=True, exist_ok=True)
    files = {"fpga/i.bin": b"bin", "fpga/i.hwh": b"hwh", declared: image}
    for path, data in ((package / "fpga/i.bin", b"bin"), (package / "fpga/i.hwh", b"hwh"), (place, image)):
        path.write_bytes(data)
    manifest = json.dumps({
        "schema": assets.BUNDLE, "name": "bundle", "actions": ["install", "verify"],
        "target": {"board": "board", "fpga_part": "part"},
        "packages": [{"id": "image", "kind": "fpga-image", "version": "1", "requires": [], "files": [
            {"path": prefix + path, "sha256": sha(data), "size": len(data), "executable": False}
            for path, data in files.items()]}]}).encode()
    (target / "manifest.json").write_bytes(manifest)
    (target / "b3-install.json").write_text(json.dumps({
        "schema": "plasma.ppu.b3-install.v1", "archive_sha256": name, "manifest_sha256": sha(manifest),
        "bundle_name": "bundle", "bundle_version": "1", "files_verified": 3}))
    read = []
    for reader in ("_json_file", "_digest"):
        real = getattr(assets, reader)
        monkeypatch.setattr(assets, reader, lambda path, _real=real, **kw: (
            read.append(os.path.realpath(path)), _real(path, **kw))[1])
    return assets, target, place, read


@pytest.mark.parametrize(("declared", "stored", "link"), [
    ("fpga/image.json", "SET/fpga/image.json", None),
    ("../other/image.json", "SET/../other/image.json", None),
    ("..\\other\\image.json", "SET/../other/image.json", None),
    ("..\\..\\..\\..\\..\\outside\\image.json", "outside/image.json", None),
    (".. /other/image.json", "SET/../other/image.json", None),
    (".../other/image.json", "SET/../other/image.json", None),
    ("fpga/link/image.json", "outside/image.json", "symlink"),
    ("fpga\\link\\image.json", "outside/image.json", "symlink"),
    ("fpga/link/image.json", "outside/image.json", "junction"),
    ("fpga\\link\\image.json", "outside/image.json", "junction"),
])
def test_a_stored_manifest_never_leads_out_of_its_set(tmp_path, monkeypatch, declared, stored, link):
    """#2050: real files under the path rules of the system that runs this test."""
    import os
    assets, target, place, read = _stored_set(tmp_path, monkeypatch, declared, stored)
    if link:
        _link(link, target / "payload/packages/image/fpga/link", place.parent)
    listed = assets.fpga_library(tmp_path, verify=())
    if declared == "fpga/image.json":
        assert [entry["image_id"] for entry in listed] == ["image"]
        assert assets.verify_staged(tmp_path, target.name)["state"] == "VERIFIED"
        assert os.path.realpath(place) in read
        return
    assert listed == []
    with pytest.raises(assets.AssetSetError, match="DESCRIPTOR_INVALID|PARENT_UNTRUSTED"):
        assets.verify_staged(tmp_path, target.name)
    assert os.path.realpath(place) not in read


@pytest.mark.parametrize("kind", ["symlink", "junction"])
@pytest.mark.parametrize("folder", ["set", "staged", "assets"])
def test_a_linked_set_folder_is_never_read(tmp_path, monkeypatch, folder, kind):
    """#2050: the Set, or a folder above it, leads out of the store of this PPU."""
    assets, target, _place, read = _stored_set(tmp_path, monkeypatch)
    linked = {"set": target, "staged": target.parent, "assets": target.parents[1]}[folder]
    linked.rename(tmp_path / "outside")
    _link(kind, linked, tmp_path / "outside")
    try:
        listed = assets.fpga_library(tmp_path, verify=())
    except assets.AssetSetError as exc:
        assert str(exc) == "ASSET_SET_ROOT_UNTRUSTED" and folder != "set"
    else:
        assert listed == []
    with pytest.raises(assets.AssetSetError, match="ASSET_SET_NOT_STAGED|ASSET_SET_ROOT_UNTRUSTED"):
        assets.verify_staged(tmp_path, target.name)
    assert read == []


@pytest.mark.parametrize("kind", ["symlink", "junction"])
@pytest.mark.parametrize("where", ["set", "inside"])
def test_a_clean_up_changes_nothing_behind_a_link(tmp_path, monkeypatch, where, kind):
    assets, target, _place, _read = _stored_set(tmp_path, monkeypatch)
    (tmp_path / "assets/active.json").write_text(json.dumps({
        "schema": assets.SCHEMA, "generation": 1, "asset_set_sha256": target.name,
        "previous_asset_set_sha256": None}))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"outside")
    (outside / "file").chmod(0o444)
    old = target.with_name("b" * 64)
    if where == "inside":
        old.mkdir()
    _link(kind, old if where == "set" else old / "link", outside)
    removed = assets.prune_staged(tmp_path, runtime_quiesced=True, limit=1)
    assert removed == ([] if where == "set" else [old.name])
    assert (outside / "file").read_bytes() == b"outside"
    assert (outside / "file").stat().st_mode & 0o222 == 0


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows journal ACLs")
def test_native_b3_reconciles_private_coordinator_journal(tmp_path, monkeypatch):
    import os
    import subprocess
    from plasma_core import windows_state
    from .ppu_control_plane_fixture import staged_control_plane

    plane = staged_control_plane()
    modules = []
    for role in ("deployment", "service"):
        spec = importlib.util.spec_from_file_location(
            f"native_b3_{role}", plane / f"ppu-bootstrap-{role}.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        modules.append(module)
    engine, service = modules
    root = tmp_path / "bootstrap"
    windows_state.protect_new_directory(root)
    paths = service.ServicePaths(state_root=root)
    # The API journal is polled while B3 publishes its next state. It must
    # read from the native ACL-validated handle, not reopen the pathname.
    api_path = paths.deployment_record
    api_record = {"schema_version": 1, "transaction_id": "1" * 32,
                  "upload_id": "2" * 32, "state": "queued"}
    service._atomic_json(api_path, api_record)
    original_read_text = Path.read_text

    def reject_api_path_reopen(path, *args, **kwargs):
        if path == api_path:
            pytest.fail("private API journal was reopened by pathname")
        return original_read_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", reject_api_path_reopen)
        assert service._deployment_api_record(paths) == api_record
        api_record["state"] = "running"
        service._atomic_json(api_path, api_record)
        assert service._deployment_api_record(paths) == api_record

    # A reader holding the record never refuses its publication (#1861), and
    # keeps reading the version it opened.
    with os.fdopen(service._open(api_path, os.O_RDONLY), encoding="utf-8") as reader:
        api_record["state"] = "recovery_required"
        service._atomic_json(api_path, api_record)
        assert json.load(reader)["state"] == "running"
    assert service._deployment_api_record(paths) == api_record
    gate = engine.OperationGate(paths.operation_state)
    gate._write("BOOTING", reason="host test")
    with os.fdopen(engine._open(gate.path, os.O_RDONLY), encoding="utf-8"):
        assert gate.transition("IDLE", reason="host test")["operation_state"] == "IDLE"
    assert gate.state() == "IDLE"

    # A refused publication is reported at once and leaves the old record.
    replacements = []

    def refused_replace(source, destination):
        replacements.append((source, destination))
        raise __import__("ctypes").WinError(5)

    with monkeypatch.context() as patch:
        patch.setattr(service, "_replace", refused_replace)
        with pytest.raises(OSError):
            service._atomic_json(api_path, {**api_record, "state": "succeeded"})
        assert len(replacements) == 1
        assert service._deployment_api_record(paths) == api_record
    subprocess.run([str(Path(os.environ["SystemRoot"]) / "System32/icacls.exe"),
                    str(api_path), "/grant", "*S-1-1-0:F"], check=True, capture_output=True, timeout=10)
    with pytest.raises(service.BootstrapServiceError, match="cannot read bootstrap state"):
        service._deployment_api_record(paths)

    journal = engine.Journal(paths.coordinator_journal)
    assert journal.read() is None
    assert service._read_coordinator_journal(paths) is None
    api_tx, engine_tx, digest = "a" * 32, "b" * 32, "d" * 64
    record = engine.DeploymentRecord(
        1, engine_tx, "received", 0, 0.0, 0.0, "bundle.zip",
        release_id="native-b3", artifact_sha256=digest, kind="bundle",
        api_transaction_id=api_tx,
    )
    journal.write(record, "received")
    journal.write(record, "asset_set_active")
    assert paths.coordinator_journal.stat().st_mode & 0o077  # Windows synthesized mode, not its ACL.
    assert journal.read() == record
    evidence = {"result": "PASS", "mode": "activate", "stage": "bundle_install_and_activate",
                "ready": False, "archive_sha256": digest, "transaction": {"transaction_id": engine_tx},
                "active_asset_set": {"asset_set_sha256": digest}}
    args = {"previous_coordinator_id": None, "runner_result": evidence,
            "fpga_load": False, "mode": "activate"}
    assert service._reconcile_b3_install_result(paths, api_transaction_id=api_tx, **args) == {
        "api_transaction_id": api_tx, "coordinator_transaction_id": engine_tx,
        "coordinator_release_id": "native-b3", "coordinator_state": "asset_set_active",
    }
    with pytest.raises(service.BootstrapServiceError, match="B3_COORDINATOR_RECEIPT_UNRECONCILED"):
        service._reconcile_b3_install_result(paths, api_transaction_id="e" * 32, **args)
    path = paths.coordinator_journal
    original = path.read_bytes()
    subprocess.run([str(Path(os.environ["SystemRoot"]) / "System32/icacls.exe"),
                    str(path), "/grant", "*S-1-1-0:F"], check=True, capture_output=True, timeout=10)
    with pytest.raises(engine.DeploymentError, match="deployment journal is unreadable"):
        journal.read()
    with pytest.raises(service.BootstrapServiceError, match="Coordinator journal is unavailable"):
        service._reconcile_b3_install_result(paths, api_transaction_id=api_tx, **args)
    assert path.read_bytes() == original


@pytest.mark.skipif(sys.platform != "win32", reason="requires the native Windows Mock PPU stack")
@pytest.mark.parametrize("fleet_size,site_count", [(1, 1), (2, 3)])
def test_native_mock_stack_starts_canonical_runtime_bootstrap_and_authenticated_gateway(
        tmp_path, fleet_size, site_count):
    import subprocess
    import time
    from urllib.request import ProxyHandler, build_opener

    from plasma_server.mock_ppu import MockPPUSpec, fleet_specs
    from plasma_server.mock_ppu._windows_pipe import MockPipeConnection, runtime_call

    spec = importlib.util.spec_from_file_location("native_mock_plane_builder", REPO_ROOT / "scripts/ppu-runtime.py")
    builder = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = builder
    spec.loader.exec_module(builder)
    plane = builder.stage_control_plane(REPO_ROOT, tmp_path / "control-plane")
    logs = tmp_path / "logs"
    devices = fleet_specs(MockPPUSpec(tmp_path / "device", plane, sites=site_count, host="127.0.0.1"), fleet_size)
    assert len({item.gateway_url for item in devices}) == fleet_size
    assert len({item.root for item in devices}) == fleet_size
    direct = build_opener(ProxyHandler({}))
    with (tmp_path / "supervisor.log").open("w+b") as output:
        launcher = subprocess.Popen([
            sys.executable, "-m", "plasma_server.mock_ppu", "serve", "--root", str(tmp_path / "device"),
            "--control-plane", str(plane), "--host", "127.0.0.1",
            "--fleet-size", str(fleet_size), "--sites", str(site_count), "--log-dir", str(logs),
            "--mock-runtime-profile", str(tmp_path / "settings.yaml"),
        ], stdout=output, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 90
            observed = {}
            while time.monotonic() < deadline and launcher.poll() is None:
                try:
                    for device in devices:
                        with direct.open(f"{device.bootstrap_url}/v1/status", timeout=2) as response:
                            status = json.load(response)
                        with direct.open(f"{device.gateway_url}/api/auth/challenge", timeout=2) as response:
                            challenge = json.load(response)
                        with direct.open(f"{device.gateway_url}/api/status", timeout=2) as response:
                            runtime = json.load(response)
                        if status["operation"]["operation_state"] != "IDLE":
                            break
                        assert challenge
                        assert status["target"]["platform"] == "mock"
                        assert runtime["ppu"]["ppu_id"] == device.device_id
                        assert runtime["ppu"]["site_count"] == site_count
                        assert runtime["ppu"]["enabled_site_count"] == site_count
                        observed[device.alias] = device.device_id
                    else:
                        with direct.open(f"{devices[0].gateway_url}/api/mock/runtime", timeout=2) as response:
                            settings = json.load(response)
                        assert settings["ok"] is True
                        assert settings["mock_runtime"]["enabled"] is True
                        assert len(set(observed.values())) == fleet_size
                        break
                except (OSError, KeyError):
                    pass
                time.sleep(0.1)
            else:
                output.seek(0)
                evidence = output.read().decode(errors="replace")
                for log in logs.glob("*.log"):
                    evidence += log.read_text(encoding="utf-8", errors="replace")[-6000:]
                pytest.fail(f"native canonical Mock fleet never became IDLE: {observed}\n{evidence}")
            if fleet_size == 2:
                roles = json.loads(subprocess.check_output([
                    "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                    f"@(Get-CimInstance Win32_Process -Filter 'ParentProcessId={launcher.pid}' "
                    "| Where-Object {$_.CommandLine -match 'plasma_server[.]mock_fleet_role'} "
                    "| Select-Object ProcessId,CommandLine) | ConvertTo-Json -Compress",
                ], text=True, timeout=30))
                role_by_name = {re.search(r"--role (runtime|bootstrap|gateway)\b",
                                          row["CommandLine"])[1]: row for row in roles}
                assert len(roles) == 3 and role_by_name.keys() == {"runtime", "bootstrap", "gateway"}
                ids = re.findall(r"--mock-windows-instance ([0-9a-f]{32})\b",
                                 role_by_name["runtime"]["CommandLine"])
                assert len(ids) == len(set(ids)) == 2
                for role in roles:
                    assert re.findall(r"--mock-windows-instance ([0-9a-f]{32})\b", role["CommandLine"]) == ids
                pipe = MockPipeConnection(ids[0], "runtime", timeout_s=5)
                try:
                    hold = json.loads(pipe.exchange(b'{"operation":"hold_asset_activation"}\n', 8192))
                    assert hold["ok"] and hold["result"]["ppu_id"] == devices[0].device_id
                    assert runtime_call(ids[0], {"operation": "status"})["result"]["active"] is True
                    assert runtime_call(ids[1], {"operation": "status"})["result"]["active"] is False
                finally:
                    pipe.close()
                # Kill only the observed role of this disposable, test-owned fleet.
                subprocess.run(["taskkill.exe", "/F", "/PID", str(role_by_name["gateway"]["ProcessId"])],
                               check=True, capture_output=True, timeout=10)
                assert launcher.wait(timeout=30) == 1
                for device in devices:
                    with pytest.raises(OSError):
                        direct.open(f"{device.bootstrap_url}/v1/status", timeout=2)
        finally:
            if launcher.poll() is None:
                launcher.kill()
                launcher.wait(timeout=10)


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows credential ownership and ACLs")
def test_native_manager_credentials_survive_reload_and_refuse_broadened_acl(tmp_path):
    import os
    import subprocess
    from plasma_core import windows_state
    from plasma_manager.bootstrap import BootstrapCredentialStore, BootstrapCredentialError

    path = tmp_path / "bootstrap-credentials.json"
    store = BootstrapCredentialStore(path)
    store.set("native-mock", "ppu-device-native-test-0001", "n" * 40,
              generation=2, controller_id="native-test-controller")
    store.record_class("native-mock", "mock")
    windows_state.validate_path(path)
    restored = BootstrapCredentialStore(path)
    assert restored.credential_for("native-mock") == ("ppu-device-native-test-0001", "n" * 40)
    assert restored.public_state("native-mock") == store.public_state("native-mock")
    assert "token" not in restored.public_state("native-mock")
    link = tmp_path / "credential-link.json"
    link.symlink_to(path)
    with pytest.raises(BootstrapCredentialError, match="cannot load Bootstrap credentials"):
        BootstrapCredentialStore(link)
    subprocess.run([str(Path(os.environ["SystemRoot"]) / "System32/icacls.exe"),
                    str(path), "/grant", "*S-1-1-0:F"], check=True, capture_output=True, timeout=10)
    with pytest.raises(BootstrapCredentialError, match="cannot load Bootstrap credentials"):
        BootstrapCredentialStore(path)


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows ACL policy")
def test_native_inherited_credential_read_execute_mask_never_accepts_write():
    from plasma_core.windows_state import _file_read_execute_only

    for mask in (0x1200A9, 0x120089, 0xA0000000, 0x80000000, 0x20000000):
        assert _file_read_execute_only(mask)
    for extra in (0x40000000, 0x10000000, 0x00000002, 0x00000004,
                  0x00000010, 0x00000100, 0x00010000, 0x00040000,
                  0x00080000, 0x02000000, 0x04000000):
        assert not _file_read_execute_only(0x1200A9 | extra)


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows inherited DACLs")
def test_native_installer_restricts_only_known_inherited_credential_acl(tmp_path):
    import os
    import subprocess
    from plasma_core import windows_state
    from plasma_manager.bootstrap import BootstrapCredentialStore, BootstrapCredentialError

    icacls = str(Path(os.environ["SystemRoot"]) / "System32/icacls.exe")
    sid = windows_state.current_sid()
    fixture = _load_acceptance()
    root = tmp_path / "old-install-state"
    fixture._create_inherited_acl_fixture_directory(root, sid)
    source = tmp_path / "synthetic-private-credentials.json"
    store = BootstrapCredentialStore(source)
    store.set("native-mock", "ppu-device-native-test-0001", "n" * 40,
              generation=2, controller_id="native-test-controller")
    payload = source.read_bytes()
    credential = root / "bootstrap-credentials.json"
    credential.write_bytes(payload)
    with pytest.raises(BootstrapCredentialError, match="cannot load Bootstrap credentials"):
        BootstrapCredentialStore(credential)
    assert windows_state.restrict_inherited_credential_acl(credential)
    assert not windows_state.restrict_inherited_credential_acl(credential)
    assert credential.read_bytes() == payload
    assert BootstrapCredentialStore(credential).public_state("native-mock") == store.public_state("native-mock")
    subprocess.run([icacls, str(credential), "/grant", "*S-1-1-0:F"],
                   check=True, capture_output=True, timeout=10)
    with pytest.raises(OSError, match="unexpected access grants"):
        windows_state.restrict_inherited_credential_acl(credential)
    with pytest.raises(BootstrapCredentialError, match="cannot load Bootstrap credentials"):
        BootstrapCredentialStore(credential)
    assert credential.read_bytes() == payload

    # Reproduce the same directory inheritance, but now grant Users write.
    # The repair must refuse it even though the account is otherwise known.
    writable_root = tmp_path / "writable-users-state"
    fixture._create_inherited_acl_fixture_directory(writable_root, sid, users_write=True)
    writable = writable_root / "bootstrap-credentials.json"
    writable.write_bytes(payload)
    with pytest.raises(OSError, match="unexpected access grants"):
        windows_state.restrict_inherited_credential_acl(writable)
    with pytest.raises(BootstrapCredentialError, match="cannot load Bootstrap credentials"):
        BootstrapCredentialStore(writable)
    assert writable.read_bytes() == payload

    # Reproduce #579's actual rejected class: inherited foreign Full Control.
    # The exact foreign SID was intentionally not logged by the product.
    foreign_root = tmp_path / "foreign-inherited-state"
    fixture._create_inherited_acl_fixture_directory(foreign_root, sid, foreign_full_control=True)
    foreign = foreign_root / "bootstrap-credentials.json"
    foreign.write_bytes(payload)
    with pytest.raises(OSError, match=r"unexpected access grants \(role=foreign, flags=0x10, mask=0x001f01ff\)"):
        windows_state.restrict_inherited_credential_acl(foreign)
    with pytest.raises(BootstrapCredentialError, match="cannot load Bootstrap credentials"):
        BootstrapCredentialStore(foreign)
    assert foreign.read_bytes() == payload


def test_installed_mock_reopens_its_store_after_batch(tmp_path):
    from plasma_core.job_logging import OutputManager, atomic_write_json

    output = OutputManager(tmp_path)
    for name, state in (("done", "success"), ("bad", "failed"), ("open", "success")):
        job = {"job_id": name, "site_id": 1, "operation": "programming", "state": state,
               "job_binding": {"ppu_id": "ppu"}}
        atomic_write_json(tmp_path / name / "job_state.json", job)
        atomic_write_json(tmp_path / name / "result.json", job)
    for name, outcome in (("done", "PASS"), ("bad", "FAIL")):
        assert output.acknowledge_evidence(
            "ppu", 1, name, verified_outcome=outcome, safe_off_verified=True,
            debug_evidence_sha256="d" * 64) == "ACKNOWLEDGED"
    reopened = OutputManager(tmp_path)
    reopened.maintain_receipts()
    assert reopened.pending_evidence_ids() == ["open"]
    assert sorted(path.name for path in tmp_path.iterdir()) == [".diag-bad", "open"]


def test_msi_takes_its_runtimes_only_from_the_locked_archives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load()
    archives = _locked_archives(tmp_path / "archives", module, monkeypatch)
    # What somebody unpacked or added next to the archives is not used.
    for name in ("python/python.exe", "python/Lib/foreign.py", "node/node.exe", "foreign.dll"):
        path = archives / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"foreign")
    release = tmp_path / "release"
    module._stage_bundled_runtimes(release_root=release, runtime_archives=archives)
    staged = {path.relative_to(release / "host-runtime").as_posix(): path.read_bytes()
              for path in (release / "host-runtime").rglob("*") if path.is_file()}
    assert staged == {**{f"python/{name}": (name + "\n").encode() for name in PYTHON_FILES if "site-packages" not in name},
                      "node/node.exe": b"node-v1/node.exe", "node/LICENSE.txt": b"node-v1/LICENSE"}
    for option in ("--python-runtime-dir", "--node-runtime-dir"):
        assert option not in SCRIPT.read_text(encoding="utf-8")


@pytest.mark.parametrize("change", ["python.exe", "python312.dll", "Lib/venv/__init__.py", "Lib/foreign.py", "node.exe", "missing"])
def test_msi_refuses_changed_archives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    module = _load()
    archives = _locked_archives(tmp_path / "archives", module, monkeypatch)
    if change == "missing":
        (archives / "node.zip").unlink()
    elif change == "node.exe":
        with zipfile.ZipFile(archives / "node.zip", "w") as archive:
            archive.writestr("node-v1/node.exe", "changed")
            archive.writestr("node-v1/LICENSE", "node-v1/LICENSE")
    else:
        files = {name: (name + "\n").encode() for name in PYTHON_FILES} | {change: b"changed"}
        _python_archive(archives / "python.tar.gz", files)
    with pytest.raises(module.WindowsInstallerError, match="No such file" if change == "missing" else "SHA-256 mismatch"):
        module._stage_bundled_runtimes(release_root=tmp_path / "release", runtime_archives=archives)
    assert not (tmp_path / "release").exists()


@pytest.mark.parametrize("link", ["../../../outside.py", "/etc/passwd"])
def test_msi_refuses_an_archive_with_a_link_to_the_outside(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link: str) -> None:
    module = _load()
    archives = _locked_archives(tmp_path / "archives", module, monkeypatch, link)
    with pytest.raises(module.WindowsInstallerError, match="unsafe python archive"):
        module._stage_bundled_runtimes(release_root=tmp_path / "release", runtime_archives=archives)
    assert not (tmp_path / "release").exists()


def test_runtime_lock_is_complete_and_packaging_builds_with_its_node() -> None:
    lock = _runtimes().load_lock()
    platforms = {"windows-x86_64", "macos-arm64", "macos-x86_64", "linux-x86_64"}
    for name in ("python", "node"):
        assert lock[name]["archives"].keys() == platforms and lock[name]["license"]
        for archive in lock[name]["archives"].values():
            assert re.fullmatch(r"[0-9a-f]{64}", archive["sha256"]) and lock[name]["version"] in archive["url"]
    for workflow in ("windows-control-station-installer", "macos-control-station-installer", "control-station-runtime"):
        text = (REPO_ROOT / f".github/workflows/{workflow}.yml").read_text(encoding="utf-8")
        assert re.findall(r'node-version: "([^"]+)"', text) == [lock["node"]["version"]]


def test_fetch_takes_only_the_locked_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _runtimes()
    copy = tmp_path / "copy"
    copy.mkdir()
    with tarfile.open(copy / "python.tar.gz", "w:gz") as archive:
        info = tarfile.TarInfo("python/python.exe")
        info.size = 3
        archive.addfile(info, io.BytesIO(b"exe"))
    with zipfile.ZipFile(copy / "node.zip", "w") as archive:
        for name in ("node-v1/node.exe", "node-v1/LICENSE", "node-v1/npm.cmd"):
            archive.writestr(name, name)
    lock = {name: {"version": "1", "archives": {"p": {"url": f"https://example.invalid/{file}",
                   "sha256": hashlib.sha256((copy / file).read_bytes()).hexdigest()}}}
            for name, file in (("python", "python.tar.gz"), ("node", "node.zip"))}
    monkeypatch.setattr(tool, "load_lock", lambda: lock)
    assert tool.fetch("p", tmp_path / "good", copy)["python"]["version"] == "1"
    assert sorted(p.name for p in (tmp_path / "good/node").iterdir()) == ["LICENSE", "node.exe"]
    with (copy / "python.tar.gz").open("ab") as stream:
        stream.write(b"x")
    with pytest.raises(tool.RuntimeLockError, match="SHA-256 mismatch"):
        tool.fetch("p", tmp_path / "bad", copy)
    assert not (tmp_path / "bad/python").exists()
    with pytest.raises(tool.RuntimeLockError, match="no locked python for other"):
        tool.fetch("other", tmp_path / "none", copy)
    with pytest.raises(tool.RuntimeLockError, match="not https"):
        tool._download("http://example.invalid/python.tar.gz", tmp_path / "x")


def test_console_service_clears_node_settings_of_the_computer() -> None:
    import xml.etree.ElementTree as ET

    service = ET.parse(REPO_ROOT / "controller/packaging/windows/plasma-console-service.xml").getroot()
    values = {item.get("name"): item.get("value") for item in service.findall("env")}
    assert values["NODE_OPTIONS"] == "" and values["NODE_PATH"] == ""
