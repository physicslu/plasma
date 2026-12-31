#!/usr/bin/env python3
"""Build the offline Linux package of a verified Plasma Control Station release."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
PLATFORM = "linux-x86_64"
MINIMUM_GLIBC = "2.28"  # of the locked Node.js; the locked Python and the wheels need no newer one
UNITS = ("plasma-cs-manager.service", "plasma-cs-console.service", "plasma-cs-mock.service")


class LinuxPackageError(RuntimeError):
    pass


def _load(path: Path):
    name = "plasma_linux_package_" + path.stem.replace("-", "_")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def stage_package(*, runtime_dir: Path, package_root: Path, release: dict, release_id: str,
                  python_runtime_dir: Path, node_runtime_dir: Path) -> None:
    """Lay out install.sh and release/. The installer copies release/ as it is."""
    sources = REPO_ROOT / "controller/packaging/linux"
    root = package_root / "release"
    root.mkdir(parents=True)
    runtimes = _load(REPO_ROOT / "controller/packaging/tools/product-runtimes.py")
    try:
        bundled = runtimes.stage_unix_runtimes(PLATFORM, python_runtime_dir, node_runtime_dir, root / "host-runtime")
    except runtimes.RuntimeLockError as exc:
        raise LinuxPackageError(str(exc)) from exc
    shutil.copytree(runtime_dir, root / "runtime")
    for directory in ("systemd", "bin", "THIRD_PARTY_LICENSES"):
        (root / directory).mkdir()
    for unit in UNITS:
        shutil.copy2(sources / unit, root / "systemd" / unit)
    shutil.copy2(sources / "uninstall.sh", root / "bin/uninstall.sh")
    shutil.copy2(REPO_ROOT / "controller/packaging/licenses/python-components.txt",
                 root / "THIRD_PARTY_LICENSES/Python-components.txt")
    (root / "linux-installer.json").write_text(json.dumps({
        "schema_version": 1, "product": "plasma", "role": "control-station",
        "platform": "linux", "architecture": "x86_64",
        "product_version": release["product_version"], "release_id": release_id,
        "service_manager": "systemd-user",
        "console": {"host": "127.0.0.1", "port": 18000}, "manager": {"host": "127.0.0.1", "port": 18180},
        "built_in_mock": {"ppus": 8, "sites": 64, "starts_by_itself": False},
        "runtime_ownership": "bundled", "minimum_glibc": MINIMUM_GLIBC, "bundled_runtimes": bundled,
        "source_release": {key: release.get(key) for key in ("artifact_sha256", "git_sha", "target", "contracts")},
        "signed": False, "pilot": True,
    }, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    files = sorted(path for path in root.rglob("*") if path.is_file() and not path.is_symlink())
    (root / "SHA256SUMS").write_text(
        "".join(f"{_sha256(path)}  {path.relative_to(root).as_posix()}\n" for path in files), encoding="utf-8")
    installer = (sources / "install.sh").read_text(encoding="utf-8")
    if installer.count("__PLASMA_RELEASE_ID__") != 1:
        raise LinuxPackageError("install.sh has no place for the release identity")
    (package_root / "install.sh").write_text(installer.replace("__PLASMA_RELEASE_ID__", release_id), encoding="utf-8")
    for script in (package_root / "install.sh", root / "bin/uninstall.sh"):
        script.chmod(0o755)


def build_package(*, release_artifact: Path, output_dir: Path, python_runtime_dir: Path, node_runtime_dir: Path) -> Path:
    releases = _load(REPO_ROOT / "scripts/product-release.py")
    runtime_tool = _load(REPO_ROOT / "controller/packaging/tools/control-station-runtime.py")
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="plasma-linux-package-") as temporary:
        verified = Path(temporary) / "verified"
        try:
            release = dict(releases.verify_release(release_artifact.resolve(), extract_to=verified,
                                                   expect_role=releases.ROLE_CONTROL_STATION,
                                                   expect_platform="linux", expect_architecture="x86_64"))
            runtime_dir = verified / "plasma-release/runtime"
            manifest = runtime_tool.validate_runtime(runtime_dir)
        except (OSError, ValueError) as exc:
            raise LinuxPackageError(f"Control Station release verification failed: {exc}") from exc
        if manifest.get("schema_version") != 2:
            raise LinuxPackageError("the Linux package requires wheel-based runtime schema v2")
        release_id = releases.release_id(str(release["product_version"]), str(release["git_sha"]))
        name = f"plasma-control-station-{release_id}-{PLATFORM}"
        package = output_dir / f"{name}.tar.gz"
        sidecar = output_dir / f"{name}.tar.gz.sha256"
        if package.exists() or sidecar.exists():
            raise LinuxPackageError(f"refusing to overwrite immutable package: {package}")
        root = Path(temporary) / name
        stage_package(runtime_dir=runtime_dir, package_root=root, release=release, release_id=release_id,
                      python_runtime_dir=python_runtime_dir, node_runtime_dir=node_runtime_dir)

        def as_root(member: tarfile.TarInfo) -> tarfile.TarInfo:
            member.uid = member.gid = 0
            member.uname = member.gname = "root"
            return member

        with tarfile.open(package, "w:gz") as archive:
            archive.add(root, arcname=name, filter=as_root)
    sidecar.write_text(f"{_sha256(package)}  {package.name}\n", encoding="utf-8")
    return package


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("--release-artifact", "--output-dir", "--python-runtime-dir", "--node-runtime-dir"):
        parser.add_argument(option, required=True, type=Path)
    try:
        print(build_package(**vars(parser.parse_args())))
    except (LinuxPackageError, OSError) as exc:
        print(f"linux-control-station-package: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
