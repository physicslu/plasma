#!/usr/bin/env python3
"""Engineering-only immutable component artifact cache; never a product installer.

A cache is an acceleration hint, not a release or authority. A restored payload
must have an exact input identity, a trusted completed main run, a matching
artifact digest, and its canonical component verifier. No PR publishes a trusted
cache. Missing/expired candidates are misses; invalid trusted candidates fail.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
import zlib
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = "plasma.component-artifact.v1"
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
SHA40 = re.compile(r"[0-9a-f]{40}\Z")
MAX_BYTES = 128 * 1024 * 1024
PPU = "ppu-runtime"
TRUSTED_WORKFLOWS = {
    PPU: {".github/workflows/ppu-release.yml", ".github/workflows/z2-ps-release.yml"},
}


class CacheError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise CacheError(message)


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def digest(value):
    return hashlib.sha256(value).hexdigest()


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args])


def load_script(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    require(spec is not None and spec.loader is not None, "missing component packager")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def regular(path):
    require(not path.is_symlink() and path.is_file(), "unsafe or missing input: " + str(path))
    return {"sha256": file_digest(path), "mode": stat.S_IMODE(path.stat().st_mode)}


def tree_records(root, *, excluded=(), ignore_python_cache=False):
    require(root.is_dir() and not root.is_symlink(), "unsafe component directory")
    excluded = set(excluded)
    records = {}
    for directory, dirs, files in os.walk(root, followlinks=False):
        parent = Path(directory)
        if ignore_python_cache:
            dirs[:] = [name for name in dirs if name != "__pycache__"]
            files = [name for name in files if not name.endswith((".pyc", ".pyo"))]
        for name in sorted(dirs + files):
            item = parent / name
            rel = item.relative_to(root).as_posix()
            if rel in excluded:
                continue
            require(not item.is_symlink(), "symlink in component: " + rel)
            if item.is_dir():
                records[rel] = {"directory": True, "mode": stat.S_IMODE(item.stat().st_mode)}
            else:
                records[rel] = regular(item)
    return records


def committed_files(repo, paths):
    """Bind exact copied repository bytes to the checkout, not a mutable worktree."""
    result = {}
    for name in sorted(set(paths)):
        path = repo / name
        entry = regular(path)
        # A source file copied into a product must belong to the actual
        # checkout. Compare raw committed bytes (no clean/EOL filter).
        try:
            blob = git(repo, "show", "HEAD:" + name)
        except subprocess.CalledProcessError as exc:
            raise CacheError("untracked product input: " + name) from exc
        require(entry["sha256"] == digest(blob), "modified product input: " + name)
        result[name] = entry
    return result


def ppu_inputs(repo):
    tool = load_script(repo / "scripts/ppu-runtime.py", "component_ppu_packager")
    installer = tool._load_script(repo / "scripts/ppu-bootstrap-installer.py", "component_bootstrap_inventory")
    paths = ["scripts/ppu-runtime.py", "scripts/ppu-bootstrap-installer.py",
             "scripts/ppu-z2-installer.py", "software/python/pyproject.toml",
             "scripts/ci/component-artifact-cache.py"]
    layout = {}
    for package in tool.PPU_PACKAGES:
        prefix = "software/python/" + package
        omitted = [name[len(package)+1:] for name in tool.CATALOG_ONLY_MODULES if name.startswith(package + "/")]
        records = tree_records(repo / prefix, excluded=omitted, ignore_python_cache=True)
        for name, record in records.items():
            if record.get("directory"):
                layout[prefix + "/" + name] = record
            else:
                paths.append(prefix + "/" + name)
    paths.extend(name if name.startswith(("pl/", "software/")) else "scripts/" + name
                 for name in installer.control_plane_files())
    version, license_text = tool._pyyaml_license()
    return {"schema": SCHEMA, "component": PPU, "target": "linux-armv7l",
            "files": committed_files(repo, paths), "directories": layout,
            "toolchain": {"python": sys.version, "implementation": sys.implementation.name,
                          "abi": sys.implementation.cache_tag, "os": platform.system(),
                          "machine": platform.machine(), "libc": platform.libc_ver(),
                          "zlib": zlib.ZLIB_RUNTIME_VERSION},
            "dependencies": {"PyYAML": {"version": version,
                                         "files": tree_records(tool._yaml_package_dir(), ignore_python_cache=True),
                                         "license_sha256": digest(license_text.encode("utf-8"))}}}


def key_for(inputs):
    return digest(encoded(inputs))


def artifact_name(component, key):
    require(component in TRUSTED_WORKFLOWS and SHA256.fullmatch(key), "invalid component identity")
    return "plasma-component-v1-" + component + "-" + key


def seal(payload, destination, inputs, *, source_sha, repository, run_id, run_attempt):
    require(SHA40.fullmatch(source_sha) and re.fullmatch(r"[^/]+/[^/]+", repository)
            and type(run_id) is int and run_id > 0 and type(run_attempt) is int and run_attempt > 0,
            "invalid producer identity")
    records = tree_records(payload)
    require(records, "empty payload")
    destination.mkdir(parents=True, exist_ok=False)
    archive = destination / "payload.tar"
    with tarfile.open(archive, "w", format=tarfile.PAX_FORMAT) as stream:
        for name in sorted(records):
            stream.add(payload / name, arcname=name, recursive=False)
    require(archive.stat().st_size <= MAX_BYTES, "component payload exceeds bound")
    receipt = {"schema": SCHEMA, "component": inputs["component"], "target": inputs["target"],
               "build_inputs_sha256": key_for(inputs), "artifact_sha256": file_digest(archive),
               "producer_source_sha": source_sha, "repository": repository,
               "producer_run_id": run_id, "producer_attempt": run_attempt}
    (destination / "receipt.json").write_bytes(encoded(receipt) + b"\n")
    return receipt


def verify_receipt(receipt, inputs, *, source_sha, repository, run_id, run_attempt):
    require(set(receipt) == {"schema", "component", "target", "build_inputs_sha256", "artifact_sha256",
                             "producer_source_sha", "repository", "producer_run_id", "producer_attempt"},
            "invalid receipt fields")
    expected = {"schema": SCHEMA, "component": inputs["component"], "target": inputs["target"],
                "build_inputs_sha256": key_for(inputs), "producer_source_sha": source_sha,
                "repository": repository, "producer_run_id": run_id, "producer_attempt": run_attempt}
    require(all(receipt.get(k) == v for k, v in expected.items()), "component receipt identity mismatch")
    require(type(receipt.get("artifact_sha256")) is str and SHA256.fullmatch(receipt["artifact_sha256"]),
            "invalid component digest")


def unpack(sealed, output, inputs, *, source_sha, repository, run_id, run_attempt):
    require(set(tree_records(sealed)) == {"payload.tar", "receipt.json"}, "invalid sealed component file set")
    receipt = json.loads((sealed / "receipt.json").read_bytes())
    verify_receipt(receipt, inputs, source_sha=source_sha, repository=repository,
                   run_id=run_id, run_attempt=run_attempt)
    archive = sealed / "payload.tar"
    require(archive.stat().st_size <= MAX_BYTES and file_digest(archive) == receipt["artifact_sha256"],
            "component payload digest mismatch")
    require(not output.exists() and not output.is_symlink(), "refusing to overwrite component output")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".component-restore-", dir=output.parent) as temporary:
        root = Path(temporary) / "payload"
        root.mkdir()
        seen = set()
        directories = []
        with tarfile.open(archive, "r:") as stream:
            for member in stream:
                name = member.name
                path = PurePosixPath(name)
                require(name == path.as_posix() and not path.is_absolute() and
                        path.parts and all(part not in ("", ".", "..") for part in path.parts) and
                        "\\" not in name and name not in seen, "unsafe or duplicate component member")
                require(member.isdir() or member.isfile(), "non-regular component member")
                require(0 <= member.mode <= 0o777 and 0 <= member.size <= MAX_BYTES,
                        "unsafe component member mode or size")
                seen.add(name)
                target = root.joinpath(*path.parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    directories.append((target, member.mode))
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open("xb") as dest, stream.extractfile(member) as src:
                        shutil.copyfileobj(src, dest)
                    target.chmod(member.mode)
            require(seen, "empty component archive")
        for directory, mode in reversed(directories):
            directory.chmod(mode)
        # The canonical component validator is also run before the output
        # becomes visible to the existing release producer.
        if inputs["component"] == PPU:
            load_script(ROOT / "scripts/ppu-runtime.py", "component_restore_ppu").validate_runtime(root)
        else:
            raise CacheError("component restore validator not implemented")
        root.rename(output)
    return receipt


def gh(*args):
    return subprocess.check_output(["gh", "api", *args], timeout=180)


def trusted_run(run, repository, component):
    return (run.get("status") == "completed" and run.get("conclusion") == "success" and
            run.get("head_branch") == "main" and run.get("event") in ("push", "workflow_dispatch") and
            (run.get("head_repository") or {}).get("full_name") == repository and
            (run.get("repository") or {}).get("full_name") == repository and
            str(run.get("path", "")).split("@", 1)[0] in TRUSTED_WORKFLOWS[component] and
            isinstance(run.get("head_sha"), str) and SHA40.fullmatch(run["head_sha"]) and
            type(run.get("run_attempt")) is int and run["run_attempt"] > 0)


def restore(repo, inputs, output, receipt_path, repository):
    name = artifact_name(inputs["component"], key_for(inputs))
    require(re.fullmatch(r"[^/]+/[^/]+", repository), "invalid repository identity")
    listing = json.loads(gh("--method", "GET", f"repos/{repository}/actions/artifacts",
                            "-f", "name=" + name, "-F", "per_page=100"))
    require(listing["total_count"] <= 100, "ambiguous component artifact inventory")
    for item in listing["artifacts"]:
        if item.get("expired") or item.get("name") != name:
            continue
        run_id = (item.get("workflow_run") or {}).get("id")
        if type(run_id) is not int or run_id <= 0:
            continue
        run = json.loads(gh(f"repos/{repository}/actions/runs/{run_id}"))
        if not trusted_run(run, repository, inputs["component"]):
            continue
        require(run["id"] == run_id, "producer run identity mismatch")
        ancestry = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor",
                                   run["head_sha"], "HEAD"], check=False)
        require(ancestry.returncode == 0, "producer is not an ancestor of this checkout")
        artifact_id = item.get("id")
        require(type(artifact_id) is int and artifact_id > 0, "invalid component artifact ID")
        # GitHub's artifact metadata is the independent trust root, not a
        # sidecar downloaded from an unverified cache. No name-only restore.
        outer_digest = item.get("digest")
        require(isinstance(outer_digest, str) and outer_digest.startswith("sha256:") and
                SHA256.fullmatch(outer_digest[7:]), "missing trusted artifact digest")
        require(type(item.get("size_in_bytes")) is int and 0 < item["size_in_bytes"] <= MAX_BYTES,
                "component artifact size outside bound")
        content = gh(f"repos/{repository}/actions/artifacts/{artifact_id}/zip")
        require(len(content) <= MAX_BYTES and digest(content) == outer_digest[7:],
                "trusted Actions artifact digest mismatch")
        with tempfile.TemporaryDirectory(prefix="component-download-") as temporary:
            sealed = Path(temporary)
            with zipfile.ZipFile(io.BytesIO(content)) as stream:
                members = stream.infolist()
                require(len(members) == 2 and {m.filename for m in members} == {"payload.tar", "receipt.json"},
                        "unexpected Actions artifact members")
                for member in members:
                    require(not member.is_dir() and member.file_size <= MAX_BYTES and
                            not stat.S_ISLNK(member.external_attr >> 16), "unsafe Actions artifact member")
                    (sealed / member.filename).write_bytes(stream.read(member))
            receipt = unpack(sealed, output, inputs, source_sha=run["head_sha"],
                             repository=repository, run_id=run_id, run_attempt=run["run_attempt"])
        receipt_path.write_bytes(encoded({**receipt, "restored_artifact_id": artifact_id}) + b"\n")
        return True
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("inputs", "restore", "seal"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--component", choices=[PPU], required=True)
        cmd.add_argument("--repo", type=Path, default=ROOT)
        if name != "inputs":
            cmd.add_argument("--payload", type=Path, required=True)
            cmd.add_argument("--receipt", type=Path, required=True)
        if name == "seal":
            cmd.add_argument("--sealed", type=Path, required=True)
    args = parser.parse_args()
    try:
        inputs = ppu_inputs(args.repo.resolve())
        if args.command == "inputs":
            print(key_for(inputs))
        elif args.command == "restore":
            hit = restore(args.repo, inputs, args.payload, args.receipt, os.environ["GITHUB_REPOSITORY"])
            print("HIT" if hit else "MISS")
        else:
            receipt = seal(args.payload, args.sealed, inputs,
                           source_sha=git(args.repo, "rev-parse", "HEAD").decode().strip(),
                           repository=os.environ["GITHUB_REPOSITORY"],
                           run_id=int(os.environ["GITHUB_RUN_ID"]),
                           run_attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]))
            args.receipt.write_bytes(encoded(receipt) + b"\n")
            print("SEALED")
    except (CacheError, OSError, ValueError, KeyError, subprocess.SubprocessError, tarfile.TarError,
            zipfile.BadZipFile) as exc:
        print(f"component-artifact-cache: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
