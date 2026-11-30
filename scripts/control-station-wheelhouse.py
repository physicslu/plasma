#!/usr/bin/env python3
"""Build and install a Controller-only locked wheelhouse candidate.

Build is connected; install uses local binary wheels only. The caller must
enforce OS-level network isolation for air-gapped acceptance.
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import venv
import zipfile
from email.parser import BytesParser


def lock_bytes(directory: Path) -> bytes:
    records = {}
    for wheel in sorted(directory.glob("*.whl")):
        if not wheel.is_file() or wheel.is_symlink():
            raise ValueError(f"wheel must be a regular local file: {wheel.name}")
        with zipfile.ZipFile(wheel) as archive:
            members = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
            if len(members) != 1:
                raise ValueError(f"invalid wheel metadata: {wheel.name}")
            metadata = BytesParser().parsebytes(archive.read(members[0]))
        name = re.sub(r"[-_.]+", "-", metadata["Name"]).lower()
        version = metadata["Version"]
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            raise ValueError("invalid distribution name")
        if not re.fullmatch(r"[A-Za-z0-9.!+_-]+", version):
            raise ValueError("invalid version")
        if name in records:
            raise ValueError(f"multiple wheels for {name}")
        if any("@" in req for req in metadata.get_all("Requires-Dist", [])):
            raise ValueError(f"direct URL dependency is forbidden: {name}")
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        records[name] = f"{name}=={version} --hash=sha256:{digest}"
    required = {"plasma-multichannel", "fastapi", "uvicorn", "pydantic-core"}
    if not required <= records.keys():
        raise ValueError(f"missing Controller wheels: {sorted(required - records.keys())}")
    return ("\n".join(records[name] for name in sorted(records)) + "\n").encode("ascii")


def build(project: Path, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=False)
    subprocess.run([
        sys.executable, "-m", "pip", "--disable-pip-version-check", "wheel",
        "--only-binary=:all:", "--wheel-dir", str(directory),
        str(project.resolve()) + "[controller]",
    ], check=True)
    (directory / "requirements.lock").write_bytes(lock_bytes(directory))


def install(directory: Path, target: Path) -> None:
    directory = directory.resolve()
    lock = directory / "requirements.lock"
    if not lock.is_file() or lock.is_symlink():
        raise ValueError("wheelhouse lock must be a regular local file")
    if lock.read_bytes() != lock_bytes(directory):
        raise ValueError("wheelhouse lock does not match local wheel metadata and hashes")
    if target.exists():
        raise FileExistsError(target)
    target = target.resolve()
    # Install into the final version directory; do not move a venv after creation.
    try:
        _install_verified(directory, target, lock)
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise


def _install_verified(directory: Path, target: Path, lock: Path) -> None:
    venv.EnvBuilder(with_pip=True, system_site_packages=False).create(target)
    python = target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("PIP_") and key not in {"PYTHONPATH", "PYTHONHOME"}}
    env["PIP_CONFIG_FILE"] = os.devnull
    subprocess.run([
        str(python), "-I", "-m", "pip", "--disable-pip-version-check",
        "--no-cache-dir", "install", "--no-index", "--only-binary=:all:",
        "--find-links", str(directory), "--require-hashes", "-r", str(lock),
    ], check=True, env=env)
    subprocess.run([str(python), "-I", "-m", "pip", "check"], check=True, env=env)
    subprocess.run([
        str(python), "-I", "-c",
        "import fastapi, uvicorn, pydantic_core; "
        "from plasma_manager.asgi import create_app; "
        "from plasma_manager.bootstrap_server import BootstrapManagerRequest; "
        "assert create_app(BootstrapManagerRequest) is not None",
    ], check=True, env=env)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    builder = commands.add_parser("build")
    builder.add_argument("--project", type=Path, required=True)
    builder.add_argument("--wheelhouse", type=Path, required=True)
    installer = commands.add_parser("install")
    installer.add_argument("--wheelhouse", type=Path, required=True)
    installer.add_argument("--venv", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "build":
        build(args.project, args.wheelhouse)
    else:
        install(args.wheelhouse, args.venv)


if __name__ == "__main__":
    main()
