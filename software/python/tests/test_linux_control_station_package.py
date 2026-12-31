"""The Linux package: contents and scripts. The installation itself runs in CI,
tools/qualification/linux-control-station-package-acceptance.py."""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
LINUX = REPO_ROOT / "controller/packaging/linux"


def _tool():
    path = REPO_ROOT / "controller/packaging/tools/linux-control-station-package.py"
    spec = importlib.util.spec_from_file_location("linux_control_station_package", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tool = _tool()


def _inputs(root: Path, platform: str = "linux-x86_64") -> dict[str, Path]:
    runtimes = tool._load(REPO_ROOT / "controller/packaging/tools/product-runtimes.py")
    library = "python/lib/python3.12/"
    for name in ("python/bin/python3.12", "python/lib/libpython3.12.so.1.0", library + "LICENSE.txt",
                 library + "venv/__init__.py", library + "ensurepip/_bundled/pip-1-py3-none-any.whl",
                 library + "lib-dynload/_dbm.cpython-312-x86_64-linux-gnu.so",
                 library + "lib-dynload/_curses.cpython-312-x86_64-linux-gnu.so",
                 library + "lib-dynload/_sqlite3.cpython-312-x86_64-linux-gnu.so",
                 "node/bin/node", "node/LICENSE", "runtime/console/server.js"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(name, encoding="utf-8")
    for name in ("python", "node"):
        (root / name / runtimes.RECORD).write_text(
            json.dumps(runtimes.record(runtimes.load_lock(), name, platform)), encoding="utf-8")
    return {"runtime_dir": root / "runtime", "python_runtime_dir": root / "python", "node_runtime_dir": root / "node"}


RELEASE = {"product_version": "9.8.7", "git_sha": "a" * 40, "artifact_sha256": "b" * 64, "target": "linux-x86_64"}


def test_package_has_only_what_plasma_runs_and_hashes_every_file(tmp_path: Path) -> None:
    package = tmp_path / "package"
    tool.stage_package(package_root=package, release=RELEASE, release_id="9.8.7-aaaaaaaaaaaa", **_inputs(tmp_path / "in"))
    release = package / "release"
    shipped = {path.relative_to(release).as_posix() for path in release.rglob("*") if path.is_file()}
    listed = {line.split("  ", 1)[1] for line in (release / "SHA256SUMS").read_text(encoding="utf-8").splitlines()}
    assert listed == shipped - {"SHA256SUMS"}
    names = {path.rsplit("/", 1)[-1].split(".")[0] for path in shipped}
    assert "_sqlite3" in names
    assert not names & {"_dbm", "_curses", "libpython3"}  # _dbm has Berkeley DB: its license asks for source code
    manifest = json.loads((release / "linux-installer.json").read_text(encoding="utf-8"))
    for runtime in manifest["bundled_runtimes"].values():
        assert {runtime["executable"], runtime["license"]} <= shipped
    assert 'release_id="9.8.7-aaaaaaaaaaaa"' in (package / "install.sh").read_text(encoding="utf-8")


def test_package_refuses_a_runtime_of_another_platform(tmp_path: Path) -> None:
    with pytest.raises(tool.LinuxPackageError, match="not the locked runtime"):
        tool.stage_package(package_root=tmp_path / "package", release=RELEASE, release_id="x",
                           **_inputs(tmp_path / "in", "macos-arm64"))


def test_scripts_and_services_use_only_the_product() -> None:
    texts = {path.name: path.read_text(encoding="utf-8") for path in LINUX.iterdir()}
    assert set(tool.UNITS) | {"install.sh", "uninstall.sh"} == set(texts)
    for name, text in texts.items():
        for foreign in ("python3 ", "/usr/bin/python", "/usr/bin/node", ".nvm", "curl", "wget", "apt", "pip install", "npm"):
            assert foreign not in text, (name, foreign)
    for unit in ("manager", "mock"):
        assert "\nUnsetEnvironment=PYTHONHOME PYTHONPATH\n" in texts[f"plasma-cs-{unit}.service"]
    assert "\nUnsetEnvironment=NODE_OPTIONS NODE_PATH\n" in texts["plasma-cs-console.service"]
    assert "[Install]" not in texts["plasma-cs-mock.service"]  # starts only on request
    # A script that runs as root removes only fixed paths, or stops when a name is empty.
    for name in ("install.sh", "uninstall.sh"):
        for target in re.findall(r"\brm -r?f (\S+)", texts[name]):
            assert target.startswith(("/opt/plasma/control-station", "/etc/systemd/user/plasma-cs-", '"/opt/plasma/')) or ":?" in target


def test_shell_scripts_parse() -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX shell")
    for name in ("install.sh", "uninstall.sh"):
        subprocess.run(["bash", "-n", str(LINUX / name)], check=True)
