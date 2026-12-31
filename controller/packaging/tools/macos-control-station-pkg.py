#!/usr/bin/env python3
"""Build an unsigned macOS .pkg from a verified Plasma Control Station release."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[3]
PRODUCT_ROOT_REL = Path("Library") / "Application Support" / "Plasma"
PACKAGE_ID = "com.plasma.control-station"
RELEASE_ROOT = "plasma-release"
MINIMUM_MACOS = "11.0"  # of the locked Node.js; the locked Python needs no newer one


class MacOSInstallerError(RuntimeError):
    pass


def _load_script(path: Path, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise MacOSInstallerError(f"cannot load packaging module: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _runtime_tool(repo_root: Path):
    return _load_script(
        repo_root / "controller" / "packaging" / "tools" / "control-station-runtime.py",
        "plasma_macos_control_station_runtime",
    )


def _release_tool(repo_root: Path):
    return _load_script(
        repo_root / "scripts" / "product-release.py",
        "plasma_macos_product_release",
    )


def _runtimes_tool():
    return _load_script(Path(__file__).with_name("product-runtimes.py"), "plasma_macos_product_runtimes")


def normalize_architecture(machine: str) -> str:
    normalized = machine.strip().lower()
    mapping = {
        "arm64": "arm64",
        "aarch64": "arm64",
        "x86_64": "x86_64",
        "amd64": "x86_64",
    }
    try:
        return mapping[normalized]
    except KeyError as exc:
        raise MacOSInstallerError(f"unsupported macOS architecture: {machine}") from exc


def package_identifier(source_git_sha: str) -> str:
    """Keep prior immutable releases owned by their own Installer receipts."""
    if len(source_git_sha) != 40 or any(c not in "0123456789abcdef" for c in source_git_sha):
        raise MacOSInstallerError("release source SHA is invalid")
    return f"{PACKAGE_ID}.r{source_git_sha}"


def verify_release_input(
    *,
    repo_root: Path,
    release_artifact: Path,
    extract_to: Path,
    architecture: str,
) -> tuple[dict[str, object], Path]:
    """Verify the canonical release contract before installer staging."""
    repo_root = repo_root.resolve()
    release_artifact = release_artifact.resolve()
    extract_to = extract_to.resolve()
    release_tool = _release_tool(repo_root)
    try:
        manifest = release_tool.verify_release(
            release_artifact,
            extract_to=extract_to,
            expect_role=release_tool.ROLE_CONTROL_STATION,
            expect_platform="macos",
            expect_architecture=architecture,
        )
    except (OSError, ValueError) as exc:
        raise MacOSInstallerError(f"Control Station release verification failed: {exc}") from exc

    release_root = extract_to / RELEASE_ROOT
    runtime_dir = release_root / "runtime"
    try:
        _runtime_tool(repo_root).validate_runtime(runtime_dir)
    except (OSError, ValueError) as exc:
        raise MacOSInstallerError(f"verified release contains an invalid Control Station runtime: {exc}") from exc
    return dict(manifest), release_root


def _stage_bundled_runtimes(
    *, release_root: Path, architecture: str, python_runtime_dir: Path, node_runtime_dir: Path,
) -> dict[str, dict]:
    """Ship the locked Python and Node.js, without the parts PLASMA does not run."""
    # Only the locked archives may ship, not a runtime that the build host has.
    tool = _runtimes_tool()
    try:
        records = {name: tool.verify_runtime(directory, name, f"macos-{architecture}")
                   for name, directory in (("python", python_runtime_dir), ("node", node_runtime_dir))}
    except tool.RuntimeLockError as exc:
        raise MacOSInstallerError(str(exc)) from exc
    library = python_runtime_dir / "lib" / "python3.12"
    for required in (python_runtime_dir / "bin/python3.12", library / "venv/__init__.py", library / "LICENSE.txt",
                     node_runtime_dir / "bin/node", node_runtime_dir / "LICENSE"):
        if not required.is_file():
            raise MacOSInstallerError(f"bundled runtime file is missing: {required}")
    if not list((library / "ensurepip/_bundled").glob("pip-*.whl")):
        raise MacOSInstallerError("bundled Python is missing its offline pip wheel")

    python_target = release_root / "host-runtime" / "python"
    node_target = release_root / "host-runtime" / "node"
    for target in (python_target, node_target):
        (target / "bin").mkdir(parents=True)
    # The interpreter links only to macOS itself; libpython and Tcl/Tk stay out.
    shutil.copy2(python_runtime_dir / "bin/python3.12", python_target / "bin/python3.12")
    shutil.copytree(library, python_target / "lib/python3.12", symlinks=True,
                    ignore=shutil.ignore_patterns("site-packages", "__pycache__", "*.pyc", "tkinter",
                                                  "idlelib", "turtledemo", "turtle.py", "_tkinter.*"))
    (python_target / "lib/python3.12/site-packages").mkdir()
    shutil.copy2(node_runtime_dir / "bin/node", node_target / "bin/node")
    shutil.copy2(node_runtime_dir / "LICENSE", node_target / "LICENSE")
    for program in (python_target / "bin/python3.12", node_target / "bin/node"):
        program.chmod(0o755)
    return records


def stage_payload(
    *,
    repo_root: Path,
    runtime_dir: Path,
    staging_root: Path,
    version: str,
    release_id: str,
    architecture: str,
    source_release: Mapping[str, object],
    python_runtime_dir: Path,
    node_runtime_dir: Path,
) -> Path:
    """Stage installer-owned files from an already verified release runtime."""
    repo_root = repo_root.resolve()
    runtime_dir = runtime_dir.resolve()
    staging_root = staging_root.resolve()
    if staging_root.exists():
        raise MacOSInstallerError(f"refusing to overwrite staging root: {staging_root}")

    release_root = staging_root / PRODUCT_ROOT_REL / "releases" / release_id
    runtime_target = release_root / "runtime"
    bin_target = release_root / "bin"
    launchd_target = release_root / "launchd"
    runtime_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(runtime_dir, runtime_target)
    runtimes = _stage_bundled_runtimes(
        release_root=release_root, architecture=architecture,
        python_runtime_dir=python_runtime_dir.resolve(), node_runtime_dir=node_runtime_dir.resolve(),
    )
    bin_target.mkdir()
    launchd_target.mkdir()

    for name in ("run-manager.sh", "run-console.sh", "run-mock.sh", "service-control.sh", "uninstall-pilot.sh"):
        source = repo_root / "controller" / "packaging" / "macos" / name
        if not source.is_file():
            raise MacOSInstallerError(f"missing macOS packaging file: {source}")
        target = bin_target / name
        shutil.copy2(source, target)
        target.chmod(0o755)

    for name in ("com.plasma.manager.plist", "com.plasma.console.plist", "com.plasma.mock.plist"):
        source = repo_root / "controller" / "packaging" / "macos" / name
        if not source.is_file():
            raise MacOSInstallerError(f"missing macOS packaging file: {source}")
        shutil.copy2(source, launchd_target / name)

    licenses = release_root / "THIRD_PARTY_LICENSES"
    licenses.mkdir()
    shutil.copy2(repo_root / "controller/packaging/licenses/python-components.txt", licenses / "Python-components.txt")

    source_summary = {
        "artifact_sha256": source_release.get("artifact_sha256"),
        "git_sha": source_release.get("git_sha"),
        "target": source_release.get("target"),
        "contracts": source_release.get("contracts"),
    }
    installer_manifest = {
        "schema_version": 1,
        "product": "plasma",
        "role": "control-station",
        "platform": "macos",
        "architecture": architecture,
        "product_version": version,
        "release_id": release_id,
        "package_identifier": package_identifier(str(source_release.get("git_sha", ""))),
        "runtime_root": f"/Library/Application Support/Plasma/releases/{release_id}/runtime",
        "activation_link": "/Library/Application Support/Plasma/current",
        "service_manager": "launchd-launchagent",
        "console": {"host": "127.0.0.1", "port": 18000},
        "manager": {"host": "127.0.0.1", "port": 18180},
        "built_in_mock": {"ppus": 1, "sites": 8, "starts_by_itself": False},
        "runtime_ownership": "bundled",
        "minimum_macos": MINIMUM_MACOS,
        "bundled_runtimes": {
            name: {
                "version": runtimes[name]["version"],
                "executable": f"host-runtime/{name}/{executable}",
                "source": runtimes[name]["url"],
                "archive_sha256": runtimes[name]["archive_sha256"],
                "license": f"host-runtime/{name}/{license_file}",
            }
            for name, executable, license_file in (
                ("python", "bin/python3.12", "lib/python3.12/LICENSE.txt"), ("node", "bin/node", "LICENSE"))
        },
        "source_release": source_summary,
        "signed": False,
        "notarized": False,
        "pilot": True,
    }
    (release_root / "macos-installer.json").write_text(
        json.dumps(installer_manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return release_root


def _stage_scripts(
    *,
    repo_root: Path,
    scripts_dir: Path,
    version: str,
    release_id: str,
) -> None:
    scripts_dir.mkdir(parents=True)
    template = (repo_root / "controller" / "packaging" / "macos" / "postinstall.sh").read_text(encoding="utf-8")
    if "__PLASMA_VERSION__" not in template or "__PLASMA_RELEASE_ID__" not in template:
        raise MacOSInstallerError("postinstall template is missing release identity placeholders")
    postinstall = scripts_dir / "postinstall"
    postinstall.write_text(
        template.replace("__PLASMA_VERSION__", version).replace("__PLASMA_RELEASE_ID__", release_id),
        encoding="utf-8",
    )
    postinstall.chmod(0o755)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_pkg(
    *,
    repo_root: Path,
    release_artifact: Path,
    output_dir: Path,
    python_runtime_dir: Path,
    node_runtime_dir: Path,
    pkgbuild: str = "pkgbuild",
    system: str | None = None,
    machine: str | None = None,
) -> Path:
    system = platform.system() if system is None else system
    if system != "Darwin":
        raise MacOSInstallerError(f"macOS .pkg build requires Darwin, got {system}")
    architecture = normalize_architecture(platform.machine() if machine is None else machine)
    repo_root = repo_root.resolve()
    release_artifact = release_artifact.resolve()
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="plasma-macos-pkg-") as temporary:
        work = Path(temporary)
        verified = work / "verified-release"
        manifest, canonical_release_root = verify_release_input(
            repo_root=repo_root,
            release_artifact=release_artifact,
            extract_to=verified,
            architecture=architecture,
        )
        runtime_manifest = _runtime_tool(repo_root).validate_runtime(canonical_release_root / "runtime")
        if runtime_manifest.get("schema_version") != 2:
            raise MacOSInstallerError("new macOS installers require wheel-based runtime schema v2")
        version = str(manifest["product_version"])
        source_git_sha = str(manifest["git_sha"])
        identity = _release_tool(repo_root).release_id(version, source_git_sha)
        package_path = output_dir / f"plasma-control-station-{identity}-macos-{architecture}.pkg"
        sidecar_path = package_path.with_suffix(package_path.suffix + ".sha256")
        if package_path.exists() or sidecar_path.exists():
            raise MacOSInstallerError(
                f"refusing to overwrite immutable installer output: {package_path} or {sidecar_path}"
            )

        root = work / "pkg-root"
        scripts = work / "pkg-scripts"
        stage_payload(
            repo_root=repo_root,
            runtime_dir=canonical_release_root / "runtime",
            staging_root=root,
            version=version,
            release_id=identity,
            architecture=architecture,
            source_release=manifest,
            python_runtime_dir=python_runtime_dir,
            node_runtime_dir=node_runtime_dir,
        )
        _stage_scripts(
            repo_root=repo_root,
            scripts_dir=scripts,
            version=version,
            release_id=identity,
        )
        command = [
            pkgbuild,
            "--root",
            str(root),
            "--scripts",
            str(scripts),
            "--identifier",
            package_identifier(source_git_sha),
            "--version",
            version,
            "--install-location",
            "/",
            str(package_path),
        ]
        try:
            subprocess.run(command, check=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise MacOSInstallerError(f"pkgbuild failed: {exc}") from exc

    if not package_path.is_file() or package_path.stat().st_size <= 0:
        raise MacOSInstallerError("pkgbuild did not create a non-empty package")
    digest = _sha256(package_path)
    sidecar_path.write_text(f"{digest}  {package_path.name}\n", encoding="utf-8")
    return package_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the Plasma macOS Control Station installer pilot from a verified Common Release Format artifact"
    )
    parser.add_argument("--release-artifact", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--python-runtime-dir", required=True, type=Path)
    parser.add_argument("--node-runtime-dir", required=True, type=Path)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)
    try:
        package_path = build_pkg(
            repo_root=args.repo_root,
            release_artifact=args.release_artifact,
            output_dir=args.output_dir,
            python_runtime_dir=args.python_runtime_dir,
            node_runtime_dir=args.node_runtime_dir,
        )
    except (MacOSInstallerError, OSError) as exc:
        print(f"macos-control-station-pkg: {exc}", file=sys.stderr)
        return 2
    print(package_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
