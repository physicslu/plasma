"""The Linux package: contents and scripts. The installation itself runs in CI,
tools/qualification/linux-control-station-package-acceptance.py."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import re
import subprocess
import sys
import tarfile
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


def _inputs(root: Path, monkeypatch: pytest.MonkeyPatch, platform: str = "linux-x86_64") -> dict[str, Path]:
    """A runtime and small locked archives with stand-in programs."""
    (root / "runtime/console").mkdir(parents=True)
    (root / "runtime/console/server.js").write_text("server", encoding="utf-8")
    runtimes = tool._load(REPO_ROOT / "controller/packaging/tools/product-runtimes.py")
    lock, library = runtimes.load_lock(), "python/lib/python3.12/"
    files = {"python": ("python/bin/python3.12", "python/lib/libpython3.12.so.1.0", library + "LICENSE.txt",
                        library + "venv/__init__.py", library + "ensurepip/_bundled/pip-1-py3-none-any.whl",
                        library + "lib-dynload/_dbm.cpython-312-x86_64-linux-gnu.so",
                        library + "lib-dynload/_curses.cpython-312-x86_64-linux-gnu.so",
                        library + "lib-dynload/_sqlite3.cpython-312-x86_64-linux-gnu.so"),
             "node": ("node-v1/bin/node", "node-v1/LICENSE")}
    for name, members in files.items():
        lock[name]["archives"].pop("linux-x86_64")
        path = root / f"{name}.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            for member in members:
                info = tarfile.TarInfo(member)
                info.size = len(member)
                archive.addfile(info, io.BytesIO(member.encode()))
        lock[name]["archives"][platform] = {"url": f"https://example.invalid/{path.name}",
                                            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    monkeypatch.setattr(runtimes, "load_lock", lambda: lock)
    load = tool._load
    monkeypatch.setattr(tool, "_load", lambda path: runtimes if path.name == "product-runtimes.py" else load(path))
    return {"runtime_dir": root / "runtime", "runtime_archives": root}


RELEASE = {"product_version": "9.8.7", "git_sha": "a" * 40, "artifact_sha256": "b" * 64, "target": "linux-x86_64"}


def test_package_has_only_what_plasma_runs_and_hashes_every_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = tmp_path / "package"
    tool.stage_package(package_root=package, release=RELEASE, release_id="9.8.7-aaaaaaaaaaaa", **_inputs(tmp_path / "in", monkeypatch))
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


@pytest.mark.parametrize("fault, message", [("platform", "no locked python"), ("changed", "SHA-256 mismatch"), ("missing", "No such file")])
def test_package_refuses_other_archives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, message: str) -> None:
    inputs = _inputs(tmp_path / "in", monkeypatch, "macos-arm64" if fault == "platform" else "linux-x86_64")
    if fault == "changed":
        with (tmp_path / "in/node.tar.gz").open("ab") as stream:
            stream.write(b"x")
    elif fault == "missing":
        (tmp_path / "in/python.tar.gz").unlink()
    with pytest.raises(tool.LinuxPackageError, match=message):
        tool.stage_package(package_root=tmp_path / "package", release=RELEASE, release_id="x", **inputs)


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
