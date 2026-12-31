#!/usr/bin/env python3
"""Fetch the Python and Node.js that a product brings along, by hash.

release/product-runtimes.json fixes version, address and SHA-256. Any other
bytes stop the build. Policy: docs/deployment/runtime-policy.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

LOCK = Path(__file__).resolve().parents[3] / "release" / "product-runtimes.json"
RECORD = "plasma-runtime.json"
RUNTIMES = ("python", "node")


class RuntimeLockError(RuntimeError):
    pass


def load_lock() -> dict:
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    if lock.get("schema") != "plasma.product-runtimes.v1":
        raise RuntimeLockError("unsupported product runtime lock")
    return lock


def record(lock: dict, name: str, platform: str) -> dict:
    archive = lock[name]["archives"].get(platform)
    if archive is None:
        raise RuntimeLockError(f"no locked {name} for {platform}")
    return {"name": name, "version": lock[name]["version"], "platform": platform,
            "archive_sha256": archive["sha256"], "url": archive["url"]}


def verify_runtime(directory: Path, name: str, platform: str) -> dict:
    """Return the lock record of a fetched runtime, or refuse the directory."""
    expected = record(load_lock(), name, platform)
    try:
        actual = json.loads((directory / RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeLockError(f"{name} was not fetched by product-runtimes.py: {directory}") from exc
    if actual != expected:
        raise RuntimeLockError(f"{name} is not the locked runtime: {directory}")
    return expected


def stage_unix_runtimes(platform: str, python: Path, node: Path, target: Path) -> dict[str, dict]:
    """Copy what PLASMA runs of both locked runtimes; return their manifest entries."""
    # Only the locked archives may ship, not a runtime that the build host has.
    records = {name: verify_runtime(directory, name, platform) for name, directory in (("python", python), ("node", node))}
    library = python / "lib/python3.12"
    for required in (python / "bin/python3.12", library / "venv/__init__.py", library / "LICENSE.txt",
                     node / "bin/node", node / "LICENSE"):
        if not required.is_file():
            raise RuntimeLockError(f"bundled runtime file is missing: {required}")
    if not list((library / "ensurepip/_bundled").glob("pip-*.whl")):
        raise RuntimeLockError("bundled Python is missing its offline pip wheel")
    for name in RUNTIMES:
        (target / name / "bin").mkdir(parents=True)
    # The interpreter needs only libraries of the system. Left out: libpython,
    # Tcl/Tk, and the Linux modules with Berkeley DB (license) and ncurses.
    shutil.copy2(python / "bin/python3.12", target / "python/bin/python3.12")
    leave_out = ["site-packages", "__pycache__", "*.pyc", "tkinter", "idlelib", "turtledemo", "turtle.py", "_tkinter.*"]
    if platform.startswith("linux-"):
        leave_out += ["_dbm.*", "_curses.*", "_curses_panel.*", "readline.*"]
    shutil.copytree(library, target / "python/lib/python3.12", symlinks=True, ignore=shutil.ignore_patterns(*leave_out))
    (target / "python/lib/python3.12/site-packages").mkdir()
    shutil.copy2(node / "bin/node", target / "node/bin/node")
    shutil.copy2(node / "LICENSE", target / "node/LICENSE")
    for program in ("python/bin/python3.12", "node/bin/node"):
        (target / program).chmod(0o755)
    return {name: {"version": records[name]["version"], "executable": f"host-runtime/{name}/{program}",
                   "source": records[name]["url"], "archive_sha256": records[name]["archive_sha256"],
                   "license": f"host-runtime/{name}/{license_file}"}
            for name, program, license_file in (("python", "bin/python3.12", "lib/python3.12/LICENSE.txt"),
                                                ("node", "bin/node", "LICENSE"))}


def _archive_name(url: str) -> str:
    return unquote(urlsplit(url).path.rsplit("/", 1)[1])


def _verify(path: Path, expected: str) -> None:
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != expected:
        raise RuntimeLockError(f"SHA-256 mismatch: {path.name}: expected {expected}, got {actual}")


def _download(url: str, target: Path) -> None:
    if not url.startswith("https://"):
        raise RuntimeLockError(f"runtime address is not https: {url}")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=60) as response, target.open("wb") as stream:
                shutil.copyfileobj(response, stream)
            return
        except OSError:
            if attempt == 2:
                raise
            time.sleep(5)


def _node_member(name: str) -> str | None:
    """Only node itself is needed: npm is a build tool, not a product file."""
    inner = name.partition("/")[2]
    return inner if inner in ("node.exe", "bin/node", "LICENSE") else None


def _extract(archive: Path, name: str, output: Path) -> None:
    if archive.suffix == ".zip":
        if name != "node":
            raise RuntimeLockError(f"unexpected {name} archive: {archive.name}")
        with zipfile.ZipFile(archive) as bundle:
            for member in bundle.namelist():
                inner = _node_member(member)
                if inner:
                    (output / inner).parent.mkdir(parents=True, exist_ok=True)
                    (output / inner).write_bytes(bundle.read(member))
        return
    with tarfile.open(archive) as bundle:
        members = []
        for member in bundle.getmembers():
            top, _, inner = member.name.partition("/")
            if name == "node":
                inner = _node_member(member.name) or ""
            elif top != "python":
                raise RuntimeLockError(f"unexpected Python archive layout: {member.name}")
            if inner:
                if member.islnk():
                    member.linkname = member.linkname.partition("/")[2]
                members.append(member.replace(name=inner, deep=False))
        bundle.extractall(output, members=members, filter="data")


def fetch(platform: str, output: Path, archives: Path | None = None) -> None:
    lock = load_lock()
    records = [record(lock, name, platform) for name in RUNTIMES]
    output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="plasma-product-runtimes-") as temporary:
        for item in records:
            filename = _archive_name(item["url"])
            if archives is None:
                archive = Path(temporary) / filename
                _download(item["url"], archive)
            else:
                archive = archives / filename
            _verify(archive, item["archive_sha256"])
            target = output / item["name"]
            target.mkdir()
            _extract(archive, item["name"], target)
            # Written last: only a complete runtime has it.
            (target / RECORD).write_text(json.dumps(item, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print(f"{item['name']} {item['version']} {platform}: {item['archive_sha256']}")


def archive_all(output: Path) -> None:
    """Keep an own copy of every locked archive, for a build without its source."""
    lock = load_lock()
    output.mkdir(parents=True, exist_ok=False)
    lines = []
    for name in RUNTIMES:
        for item in lock[name]["archives"].values():
            path = output / _archive_name(item["url"])
            _download(item["url"], path)
            _verify(path, item["sha256"])
            lines.append(f"{item['sha256']}  {path.name}\n")
    (output / "SHA256SUMS").write_text("".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    fetcher = commands.add_parser("fetch", help="verify and unpack the runtimes of one platform")
    fetcher.add_argument("--platform", required=True)
    fetcher.add_argument("--output", type=Path, required=True)
    fetcher.add_argument("--archives", type=Path, help="use this copy instead of the network")
    archiver = commands.add_parser("archive", help="download all locked archives to an own copy")
    archiver.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "fetch":
            fetch(args.platform, args.output, args.archives)
        else:
            archive_all(args.output)
    except (RuntimeLockError, OSError) as exc:
        print(f"product-runtimes: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
