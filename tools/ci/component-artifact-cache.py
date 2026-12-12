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
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = "plasma.component-artifact.v1"
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
SHA40 = re.compile(r"[0-9a-f]{40}\Z")
MAX_BYTES = 128 * 1024 * 1024
PPU = "ppu-runtime"
CATALOG = "icpn-catalog"
CONTROLLER_INPUTS = "controller-wheel-inputs"
CONTROLLER_WHEELHOUSE = "controller-wheelhouse"
CONSOLE = "console-product"
TRUSTED_WORKFLOWS = {
    PPU: {".github/workflows/ppu-release.yml", ".github/workflows/z2-ps-release.yml"},
    CATALOG: {".github/workflows/python-icpn-sqlite.yml"},
    CONTROLLER_INPUTS: {".github/workflows/python-tests.yml"},
    CONTROLLER_WHEELHOUSE: {".github/workflows/python-tests.yml"},
    CONSOLE: {".github/workflows/control-station-runtime.yml"},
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
    installer = tool._load_script(repo / "ps/bootstrap/ppu-bootstrap-installer.py", "component_bootstrap_inventory")
    paths = ["scripts/ppu-runtime.py", "ps/bootstrap/ppu-bootstrap-installer.py",
             "ps/utilities/install/ppu-z2-installer.py", "software/python/pyproject.toml",
             "tools/ci/component-artifact-cache.py"]
    layout = {}
    for package, directory in tool.ppu_package_sources(repo).items():
        prefix = directory.relative_to(repo.resolve()).as_posix()
        logical = package.replace(".", "/")
        omitted = [name[len(logical)+1:] for name in tool.CATALOG_ONLY_MODULES if name.startswith(logical + "/")]
        records = tree_records(directory, excluded=omitted, ignore_python_cache=True)
        for name, record in records.items():
            if record.get("directory"):
                layout[prefix + "/" + name] = record
            else:
                paths.append(prefix + "/" + name)
    paths.extend(installer.control_plane_source(repo, name).relative_to(repo).as_posix()
                 for name in installer.control_plane_files())
    cc = shutil.which("arm-linux-gnueabihf-gcc")
    native_toolchain = None
    if cc:
        native_toolchain = {
            "compiler_sha256": file_digest(Path(cc).resolve()),
            "version": subprocess.check_output([cc, "--version"], text=True).strip(),
            "target": subprocess.check_output([cc, "-dumpmachine"], text=True).strip(),
            "packages": sorted(line for line in subprocess.check_output(
                ["dpkg-query", "-W", "-f=${Package}=${Version}\\n"],
                text=True).splitlines() if "arm-linux-gnueabihf" in line or "armhf-cross" in line),
        }
    version, license_text = tool._pyyaml_license()
    return {"schema": SCHEMA, "component": PPU, "target": "linux-armv7l",
            "files": committed_files(repo, paths), "directories": layout,
            "toolchain": {"python": sys.version, "implementation": sys.implementation.name,
                          "abi": sys.implementation.cache_tag, "os": platform.system(),
                          "machine": platform.machine(), "libc": platform.libc_ver(),
                          "zlib": zlib.ZLIB_RUNTIME_VERSION, "native_pin_router": native_toolchain},
            "dependencies": {"PyYAML": {"version": version,
                                         "files": tree_records(tool._yaml_package_dir(), ignore_python_cache=True),
                                         "license_sha256": digest(license_text.encode("utf-8"))}}}


# Entry modules executed by the Engineering Publisher (control-station-runtime
# _PUBLISH_CATALOG). Their import closure is the Python input of the artifact.
CATALOG_PUBLISHER_ENTRY_MODULES = (
    "catalog.catalog_engineering_repository",
    "catalog.qualification.programming_qualification",
    "plasma_web.catalog_sqlite_repository",
)


def catalog_import_closure(repo):
    """Static Python import closure of the Engineering Publisher.

    Every import statement counts, including function-level (lazy) imports,
    relative imports, parent package initializers and literal importlib
    names. Research sources resolve from the repository root (catalog/),
    Product sources from the setuptools package mapping. Product modules the
    Publisher never reaches do not invalidate the Catalog artifact.
    """
    import ast
    repo = repo.resolve()
    tool = load_script(repo / "controller/utilities/install/control-station-wheelhouse.py", "component_catalog_sources")
    roots = {name: path for name, path in tool.package_sources(repo / "software/python").items()}

    def module_file(name):
        parts = name.split(".")
        for size in range(len(parts), 0, -1):
            package = ".".join(parts[:size])
            if package in roots:
                base = roots[package].joinpath(*parts[size:])
                break
        else:
            base = repo.joinpath(*parts)
        for candidate in (base.with_suffix(".py"), base / "__init__.py"):
            if candidate.is_file() and candidate.resolve().is_relative_to(repo):
                return candidate
        return None

    seen, files, pending = set(), set(), list(CATALOG_PUBLISHER_ENTRY_MODULES)
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        parents = name.split(".")
        pending.extend(".".join(parents[:size]) for size in range(1, len(parents)))
        path = module_file(name)
        if path is None:
            continue
        files.add(path.relative_to(repo).as_posix())
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        tree = ast.parse(path.read_bytes(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                pending.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    anchor = package.split(".")[:len(package.split(".")) - node.level + 1]
                    base = ".".join(anchor + ([base] if base else []))
                pending.append(base)
                pending.extend(f"{base}.{alias.name}" for alias in node.names)
            elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
                  and re.fullmatch(r"(?:plasma_[a-z]+|catalog)(?:\.[A-Za-z_][A-Za-z0-9_]*)+", node.value)):
                pending.append(node.value)
    return sorted(files)


def catalog_inputs(repo):
    # The Publisher tool/export code, its actual Python import closure and
    # the committed data export it reads. Data stays the whole conservative
    # export; only Python inputs are bounded to the proven closure.
    import sqlite3
    publisher = load_script(repo / "controller/packaging/tools/control-station-runtime.py", "component_catalog_publisher")
    paths = ["controller/packaging/tools/control-station-runtime.py", "tools/ci/component-artifact-cache.py",
             "controller/utilities/install/control-station-wheelhouse.py", "software/python/pyproject.toml",
             *catalog_import_closure(repo)]
    with tempfile.TemporaryDirectory(prefix="component-catalog-inputs-") as temporary:
        exported = Path(temporary)
        publisher._export_canonical_catalog(repo, exported)
        data = tree_records(exported)
    # The Python publisher uses the actual current checkout and its installed
    # dependencies. Keep dependency evidence conservative (no network solve).
    ppu = load_script(repo / "scripts/ppu-runtime.py", "component_catalog_yaml")
    version, license_text = ppu._pyyaml_license()
    return {"schema": SCHEMA, "component": CATALOG, "target": "sqlite-product-v5",
            "files": committed_files(repo, paths), "exported_inputs": data,
            "toolchain": {"python": sys.version, "abi": sys.implementation.cache_tag,
                          "os": platform.system(), "machine": platform.machine(),
                          "sqlite": sqlite3.sqlite_version, "libc": platform.libc_ver()},
            "dependencies": {"PyYAML": {"version": version,
                                         "files": tree_records(ppu._yaml_package_dir(), ignore_python_cache=True),
                                         "license_sha256": digest(license_text.encode("utf-8"))}}}


def controller_inputs(repo, component, resolved=None):
    # The resolver is an explicit frozen-input policy, not a floating
    # "latest dependencies" guarantee. Expiry or recipe/target change
    # causes a connected resolve. Do not reuse across host or Python ABI.
    import importlib.metadata
    import sysconfig
    import tomllib
    project = repo / "software/python"
    tool = load_script(repo / "controller/utilities/install/control-station-wheelhouse.py", "component_wheelhouse_inputs")
    paths = ["controller/utilities/install/control-station-wheelhouse.py", "tools/ci/component-artifact-cache.py",
             "software/python/pyproject.toml"]
    target = tool.release_target()
    require(target["platform"] == "linux" and target["architecture"] == "x86_64",
            "Controller cache initially qualified only on Linux x86_64")
    # Bind effective pip resolver configuration without disclosing its
    # contents (an index configuration may contain credentials).
    config = subprocess.check_output([sys.executable, "-m", "pip", "config", "list"],
                                     env=tool._resolver_environment(), timeout=30)
    identity = {"schema": SCHEMA, "component": component, "target": target,
                "toolchain": {"python": sys.version, "abi": sys.implementation.cache_tag,
                              "platform": sysconfig.get_platform(), "libc": platform.libc_ver(),
                              "pip": importlib.metadata.version("pip")},
                "resolver_config_sha256": digest(config),
                "policy": "exact-binary-resolved-inputs-v1"}
    if component == CONTROLLER_WHEELHOUSE:
        require(resolved is not None, "wheelhouse requires verified resolved inputs")
        manifest = tool.validate_resolved_inputs(project, resolved)
        config = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
        paths.append("software/python/" + config["project"]["readme"])
        for directory in tool.package_sources(project).values():
            prefix = directory.relative_to(repo.resolve()).as_posix()
            paths.extend(prefix + "/" + name for name, record in
                         tree_records(directory, ignore_python_cache=True).items()
                         if not record.get("directory"))
        identity["resolved_inputs"] = manifest
    else:
        require(component == CONTROLLER_INPUTS and resolved is None, "invalid Controller input selection")
    identity["files"] = committed_files(repo, paths)
    return identity


def console_environment(home):
    # A dedicated cache profile cannot inherit arbitrary VITE_/PLASMA_,
    # npm, Worker secrets or host settings. Other product build callers
    # continue to use their existing environment.
    # npm rejects loading one config path at both user and global scope.
    # Use distinct empty files within the caller's private temporary HOME.
    user_config = home / "npm-user.config"
    global_config = home / "npm-global.config"
    for config in (user_config, global_config):
        with config.open("x", encoding="utf-8"):
            pass
    return {"PATH": os.environ["PATH"], "HOME": str(home), "CI": "true",
            "LANG": "C.UTF-8", "TZ": "UTC", "NPM_CONFIG_USERCONFIG": str(user_config),
            "NPM_CONFIG_GLOBALCONFIG": str(global_config),
            "PLASMA_COMPONENT_CACHE_BUILD": "1"}


def console_inputs(repo):
    require(platform.system() == "Linux" and platform.machine() == "x86_64",
            "Console cache initially qualified only on Linux x86_64")
    web = repo / "controller/web"
    require(not any(web.glob(".env*")), "local Web environment is not cache eligible")
    require(not git(repo, "ls-files", "--others", "--exclude-standard", "--", "controller/web", "controller/bff/src").strip(),
            "untracked Web source is not cache eligible")
    paths = git(repo, "ls-files", "-z", "--", "controller/web", "controller/bff/src").decode().strip("\0").split("\0")
    paths.extend(["release/product.json", "tools/ci/component-artifact-cache.py",
                  "controller/packaging/tools/control-station-runtime.py", ".github/workflows/control-station-runtime.yml"])
    with tempfile.TemporaryDirectory(prefix="console-input-env-") as temporary:
        env = console_environment(Path(temporary))
        node = json.loads(subprocess.check_output(
            ["node", "-p", "JSON.stringify(process.versions)"], env=env, timeout=30))
        npm = subprocess.check_output(["npm", "--version"], env=env, cwd=web, timeout=30).decode().strip()
    return {"schema": SCHEMA, "component": CONSOLE, "target": "linux-x86_64-product",
            "files": committed_files(repo, paths), "profile": "isolated-product-build-v1",
            "toolchain": {"node": node, "npm": npm, "libc": platform.libc_ver(),
                          "os_release_sha256": file_digest(Path("/etc/os-release"))}}


def build_console(repo, output):
    # Keep the only existing product build script; use a clean source export
    # to prevent generated or ignored source/config files entering the bundle.
    # A detached checkout is required because the existing Build SHA must
    # truthfully describe the actual build, not a later release commit.
    require(not output.exists() and not output.is_symlink(), "refusing to overwrite Console output")
    before = console_inputs(repo)
    with tempfile.TemporaryDirectory(prefix="component-console-build-") as temporary:
        root = Path(temporary)
        checkout = root / "checkout"
        home = root / "home"
        home.mkdir()
        subprocess.run(["git", "-C", str(repo), "clone", "--quiet", "--shared", "--no-checkout",
                        str(repo), str(checkout)], check=True)
        sha = git(repo, "rev-parse", "HEAD").decode().strip()
        subprocess.run(["git", "-C", str(checkout), "checkout", "--quiet", "--detach", sha], check=True)
        web = checkout / "controller/web"
        env = console_environment(home)
        subprocess.run(["npm", "ci"], cwd=web, env=env, check=True, timeout=900)
        subprocess.run(["npm", "run", "build:product"], cwd=web, env=env, check=True, timeout=900)
        payload = web / "dist/standalone"
        verify_component(payload, CONSOLE, repo, inputs=before, source_sha=sha)
        require(console_inputs(repo) == before, "Console build inputs changed during build")
        output.parent.mkdir(parents=True, exist_ok=True)
        # Publish only a completely validated directory.
        with tempfile.TemporaryDirectory(prefix=".console-payload-", dir=output.parent) as staging:
            candidate = Path(staging) / "payload"
            shutil.copytree(payload, candidate)
            candidate.rename(output)


def component_inputs(repo, component, resolved=None):
    if component == PPU:
        return ppu_inputs(repo)
    if component == CATALOG:
        return catalog_inputs(repo)
    if component == CONSOLE:
        return console_inputs(repo)
    return controller_inputs(repo, component, resolved)


def verify_component(payload, component, repo=ROOT, inputs=None, source_sha=None):
    if component == PPU:
        load_script(repo / "scripts/ppu-runtime.py", "component_restore_ppu").validate_runtime(payload)
    elif component == CATALOG:
        require(set(tree_records(payload)) == {"product.sqlite3", "product-revision.json"},
                "unexpected Catalog artifact members")
        metadata = json.loads((payload / "product-revision.json").read_bytes())
        require(set(metadata) == {"revision_sha256"} and
                type(metadata["revision_sha256"]) is str and SHA256.fullmatch(metadata["revision_sha256"]),
                "invalid Catalog revision identity")
        # Invoke the existing read-only product schema, integrity and revision
        # verifier. Never activate or replace an existing Manager database.
        tool = load_script(repo / "controller/utilities/install/control-station-wheelhouse.py", "component_catalog_verify_sources")
        roots = tool.package_source_roots(tool.package_sources(repo / "software/python"))
        subprocess.run([sys.executable, "-I", "-B", "-c",
                        "import json, sys; from pathlib import Path; sys.path[:0] = json.loads(sys.argv[1]); "
                        "from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository; "
                        "CatalogSqliteShadowRepository(Path(sys.argv[2])).read_product_snapshot(expected_revision=sys.argv[3])",
                        json.dumps(roots), str(payload / "product.sqlite3"),
                        metadata["revision_sha256"]], check=True)
    elif component == CONSOLE:
        tool = load_script(repo / "controller/packaging/tools/control-station-runtime.py", "component_console_verify")
        tool._validate_standalone_console(payload)
        provenance = json.loads((payload / "console-build-provenance.json").read_bytes())
        version = json.loads((repo / "release/product.json").read_bytes())["product_version"]
        sha = provenance.get("gitSha")
        require(set(provenance) == {"productVersion", "mode", "gitSha", "shortSha", "releaseId", "source", "dirty"}
                and isinstance(sha, str) and SHA40.fullmatch(sha)
                and provenance["mode"] == "build" and provenance["dirty"] is False
                and provenance["productVersion"] == version
                and provenance["shortSha"] == sha[:12]
                and provenance["releaseId"] == version + "-" + sha[:12]
                and provenance["source"] == "git-checkout",
                "invalid Console build provenance")
        if source_sha is not None:
            require(sha == source_sha, "Console build provenance differs from actual producer source")
    elif component in (CONTROLLER_INPUTS, CONTROLLER_WHEELHOUSE):
        tool = load_script(repo / "controller/utilities/install/control-station-wheelhouse.py", "component_wheelhouse_verify")
        if component == CONTROLLER_INPUTS:
            tool.validate_resolved_inputs(repo / "software/python", payload)
        else:
            records = tree_records(payload)
            require(all("/" not in name and not record.get("directory") and
                        (name == "requirements.lock" or name.endswith(".whl"))
                        for name, record in records.items()), "unexpected wheelhouse members")
            expected = tool.lock_bytes(payload)
            require((payload / "requirements.lock").read_bytes() == expected,
                    "wheelhouse lock mismatch")
            if inputs is not None:
                runtime_lock = b"\n".join(line for line in expected.splitlines()
                                          if not line.startswith(b"plasma-multichannel==")) + b"\n"
                require(digest(runtime_lock) == inputs["resolved_inputs"]["locks_sha256"]["runtime"],
                        "wheelhouse does not match resolved runtime lock")
    else:
        raise CacheError("component verifier not implemented")


def key_for(inputs):
    return digest(encoded(inputs))


def artifact_name(component, key):
    require(component in TRUSTED_WORKFLOWS and SHA256.fullmatch(key), "invalid component identity")
    return "plasma-component-v1-" + component + "-" + key


def seal(payload, destination, inputs, *, source_sha, repository, run_id, run_attempt):
    require(SHA40.fullmatch(source_sha) and re.fullmatch(r"[^/]+/[^/]+", repository)
            and type(run_id) is int and run_id > 0 and type(run_attempt) is int and run_attempt > 0,
            "invalid producer identity")
    verify_component(payload, inputs["component"], inputs=inputs, source_sha=source_sha)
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


def verify_receipt(receipt, inputs, *, source_sha, repository, run_id, run_attempt, producer_key=None):
    require(set(receipt) == {"schema", "component", "target", "build_inputs_sha256", "artifact_sha256",
                             "producer_source_sha", "repository", "producer_run_id", "producer_attempt"},
            "invalid receipt fields")
    expected = {"schema": SCHEMA, "component": inputs["component"], "target": inputs["target"],
                "build_inputs_sha256": producer_key or key_for(inputs), "producer_source_sha": source_sha,
                "repository": repository, "producer_run_id": run_id, "producer_attempt": run_attempt}
    require(all(receipt.get(k) == v for k, v in expected.items()), "component receipt identity mismatch")
    require(type(receipt.get("artifact_sha256")) is str and SHA256.fullmatch(receipt["artifact_sha256"]),
            "invalid component digest")


def unpack(sealed, output, inputs, *, source_sha, repository, run_id, run_attempt, producer_key=None):
    require(set(tree_records(sealed)) == {"payload.tar", "receipt.json"}, "invalid sealed component file set")
    receipt = json.loads((sealed / "receipt.json").read_bytes())
    verify_receipt(receipt, inputs, source_sha=source_sha, repository=repository,
                   run_id=run_id, run_attempt=run_attempt, producer_key=producer_key)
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
        verify_component(root, inputs["component"], inputs=inputs, source_sha=source_sha)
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
            type(run.get("run_attempt")) is int and run["run_attempt"] == 1)


PROMOTION_JOBS = {
    CATALOG: (".github/workflows/python-icpn-sqlite.yml", "icpn-sqlite",
              "Upload sealed PR Catalog candidate", "plasma-catalog-pr-candidate-attempt-1"),
    CONTROLLER_INPUTS: (".github/workflows/python-tests.yml", "test",
                        "Upload sealed PR Controller inputs candidate", "plasma-controller-wheel-inputs-pr-candidate-attempt-1"),
    CONTROLLER_WHEELHOUSE: (".github/workflows/python-tests.yml", "test",
                            "Upload sealed PR Controller wheelhouse candidate", "plasma-controller-wheelhouse-pr-candidate-attempt-1"),
    PPU: (".github/workflows/z2-ps-release.yml", "build-ppu-release",
          "Upload sealed PR PPU runtime candidate", "plasma-ppu-runtime-pr-candidate-attempt-1"),
}


def promoted_component_origin(promotion, receipt, run, repository):
    component = receipt["component"]
    require(component in PROMOTION_JOBS, "component promotion is ineligible")
    workflow, job, _, _ = PROMOTION_JOBS[component]
    # A completed trusted-main publisher is the trust root. Its immutable
    # envelope preserves the original candidate receipt, not a rewritten SHA.
    require(set(promotion) == {"schema", "repository", "publisher_source_sha",
                              "publisher_run_id", "publisher_attempt", "origin",
                              "candidate_artifact_id", "candidate_digest", "payload_sha256", "component"}
            and promotion["schema"] == "plasma.component-promotion.v1"
            and promotion["component"] == component
            and str(run.get("path", "")).split("@", 1)[0] == workflow
            and promotion["repository"] == repository
            and promotion["publisher_source_sha"] == run["head_sha"]
            and promotion["publisher_run_id"] == run["id"]
            and promotion["publisher_attempt"] == run["run_attempt"] == 1
            and promotion["payload_sha256"] == receipt["artifact_sha256"],
            "promotion publisher identity mismatch")
    origin = promotion["origin"]
    require(set(origin) == {"job", "job_id", "run_id", "artifact_id", "digest", "checkout",
                           "pr", "head", "base", "tree", "workflow"}
            and origin["job"] == job and origin["workflow"] == workflow
            and all(type(origin[key]) is int and origin[key] > 0
                    for key in ("job_id", "run_id", "artifact_id", "pr"))
            and all(isinstance(origin[key], str) and SHA40.fullmatch(origin[key])
                    for key in ("checkout", "head", "base", "tree"))
            and type(promotion["candidate_artifact_id"]) is int
            and promotion["candidate_artifact_id"] > 0
            and all(isinstance(x, str) and x.startswith("sha256:") and SHA256.fullmatch(x[7:])
                    for x in (origin["digest"], promotion["candidate_digest"]))
            and receipt["repository"] == repository
            and receipt["producer_source_sha"] == origin["checkout"]
            and receipt["producer_run_id"] == origin["run_id"]
            and receipt["producer_attempt"] == 1,
            "promotion origin identity mismatch")
    return {"source_sha": origin["checkout"], "run_id": origin["run_id"], "run_attempt": 1}


def download_sealed_zip(content, sealed, *, allow_promotion=False):
    with zipfile.ZipFile(io.BytesIO(content)) as stream:
        members = stream.infolist()
        names = {m.filename for m in members}
        expected = {"payload.tar", "receipt.json"}
        require(len(members) == len(names) and
                (names == expected or (allow_promotion and names == expected | {"promotion.json"})),
                "unexpected Actions artifact members")
        require(sum(m.file_size for m in members) <= MAX_BYTES, "expanded artifact exceeds bound")
        for member in members:
            require(not member.is_dir() and member.file_size <= MAX_BYTES and
                    not stat.S_ISLNK(member.external_attr >> 16), "unsafe Actions artifact member")
            (sealed / member.filename).write_bytes(stream.read(member))


def promote_component(repo, inputs, output, receipt_path, destination):
    component = inputs["component"]
    require(component in PROMOTION_JOBS and repo.resolve() == ROOT.resolve()
            and os.environ.get("GITHUB_RUN_ATTEMPT") == "1", "component promotion is ineligible")
    workflow, job, upload_step, artifact_name = PROMOTION_JOBS[component]
    proof = load_script(repo / "tools/ci/merged-validation-evidence.py", "merged_component_evidence")
    require(proof.workflow_path() == workflow, "wrong promotion publisher workflow")
    # Component promotion checks the exact component input key below. The
    # source-test skip is independent and compares the full validation environment.
    # Catalog promotion also skips pytest, so it still requires full equality.
    origin, = proof.check([job], component_only=component != CATALOG)
    repository = os.environ["GITHUB_REPOSITORY"]
    run_id = origin["run_id"]
    root = f"repos/{repository}/actions/runs/{run_id}"
    jobs = json.loads(gh(root + "/attempts/1/jobs?per_page=100"))
    require(jobs["total_count"] <= 100, "ambiguous candidate jobs")
    matched = [j for j in jobs["jobs"] if j["id"] == origin["job_id"]]
    require(len(matched) == 1 and any(s.get("name") == upload_step
                                      and s.get("conclusion") == "success"
                                      for s in matched[0].get("steps", [])),
            "candidate upload was not successful")
    listing = json.loads(gh(root + "/artifacts?per_page=100"))
    require(listing["total_count"] <= 100, "ambiguous candidate artifacts")
    found = [a for a in listing["artifacts"] if
             a.get("name") == artifact_name and not a.get("expired")]
    require(len(found) == 1, "no sealed PR component candidate")
    artifact = found[0]
    aid = artifact["id"]
    outer = artifact.get("digest")
    require((artifact.get("workflow_run") or {}).get("id") == run_id
            and (artifact.get("workflow_run") or {}).get("head_sha") == origin["head"],
            "candidate artifact run identity mismatch")
    require(type(aid) is int and aid > 0 and type(artifact.get("size_in_bytes")) is int
            and 0 < artifact["size_in_bytes"] <= MAX_BYTES
            and isinstance(outer, str) and outer.startswith("sha256:") and SHA256.fullmatch(outer[7:]),
            "invalid candidate artifact metadata")
    content = gh(f"repos/{repository}/actions/artifacts/{aid}/zip")
    require(len(content) <= MAX_BYTES and digest(content) == outer[7:], "candidate artifact digest mismatch")
    require(not destination.exists() and not output.exists() and not receipt_path.exists(),
            "promotion output already exists")
    with tempfile.TemporaryDirectory(prefix=".component-promotion-", dir=destination.parent) as temp:
        staging = Path(temp)
        sealed = staging / "sealed"
        sealed.mkdir()
        download_sealed_zip(content, sealed)
        # Same exact input/toolchain key, actual PR checkout, original bytes
        # and canonical product revision/integrity verification are mandatory.
        receipt = unpack(sealed, staging / "payload", inputs, source_sha=origin["checkout"],
                         repository=repository, run_id=run_id, run_attempt=1)
        current = git(repo, "rev-parse", "HEAD").decode().strip()
        promotion = {"schema": "plasma.component-promotion.v1", "component": component, "repository": repository,
                     "publisher_source_sha": current, "publisher_run_id": int(os.environ["GITHUB_RUN_ID"]),
                     "publisher_attempt": 1, "origin": origin, "candidate_artifact_id": aid,
                     "candidate_digest": outer, "payload_sha256": receipt["artifact_sha256"]}
        promoted_component_origin(promotion, receipt, {"head_sha": current, "path": workflow,
                                  "id": promotion["publisher_run_id"], "run_attempt": 1}, repository)
        (sealed / "promotion.json").write_bytes(encoded(promotion) + b"\n")
        (staging / "receipt.json").write_bytes(encoded({**receipt, "promotion": promotion}) + b"\n")
        moved = []
        try:
            for source, target in ((sealed, destination), (staging / "payload", output),
                                   (staging / "receipt.json", receipt_path)):
                source.rename(target)
                moved.append((source, target))
        except OSError:
            for source, target in reversed(moved):
                target.rename(source)
            raise
    return True


def restore(repo, inputs, output, receipt_path, repository, *, expected_main_sha=None):
    component = inputs["component"]
    require(re.fullmatch(r"[^/]+/[^/]+", repository), "invalid repository identity")
    prefix = f"repos/{repository}/actions"
    if expected_main_sha is None:
        name = artifact_name(component, key_for(inputs))
        listing = json.loads(gh("--method", "GET", prefix + "/artifacts",
                                "-f", "name=" + name, "-F", "per_page=100"))
        require(listing["total_count"] <= 100, "ambiguous component artifact inventory")
        eligible = [a for a in listing["artifacts"] if not a.get("expired") and a.get("name") == name]
    else:
        # Reading a published predecessor is not rebuilding it. Use the
        # exact accepted main producer and its authenticated artifact key,
        # not the consumer runner's Python/SQLite/libc build fingerprint.
        require(component == CATALOG and SHA40.fullmatch(expected_main_sha)
                and git(repo, "rev-parse", "HEAD").decode().strip() == expected_main_sha,
                "accepted Catalog base must equal the exact checkout SHA")
        workflow = next(iter(TRUSTED_WORKFLOWS[CATALOG])).rsplit("/", 1)[-1]
        runs = json.loads(gh("--method", "GET", prefix + f"/workflows/{workflow}/runs",
                             "-f", "head_sha=" + expected_main_sha, "-f", "branch=main", "-F", "per_page=100"))
        require(runs["total_count"] <= 100, "ambiguous accepted Catalog producer inventory")
        eligible = []
        for run in runs["workflow_runs"]:
            if not trusted_run(run, repository, CATALOG) or run["head_sha"] != expected_main_sha:
                continue
            listing = json.loads(gh(prefix + f"/runs/{run['id']}/artifacts?per_page=100"))
            require(listing["total_count"] <= 100, "ambiguous accepted Catalog artifact inventory")
            eligible.extend(a for a in listing["artifacts"] if not a.get("expired") and
                            re.fullmatch("plasma-component-v1-icpn-catalog-[0-9a-f]{64}", a.get("name", "")))
        require(len(eligible) <= 1, "more than one accepted artifact for exact Catalog predecessor")
        # A non-Catalog main commit need not publish a duplicate. The keyed
        # restore binds the full inputs and keeps the original main/digest
        # checks, without the exact-predecessor producer-key exception.
        if not eligible and restore(repo, inputs, output, receipt_path, repository):
            return True
    for item in eligible:
        run_id = (item.get("workflow_run") or {}).get("id")
        if type(run_id) is not int or run_id <= 0:
            continue
        run = json.loads(gh(f"repos/{repository}/actions/runs/{run_id}"))
        if (not trusted_run(run, repository, inputs["component"])
                or (expected_main_sha is not None and run["head_sha"] != expected_main_sha)):
            continue
        require(run["id"] == run_id and (item.get("workflow_run") or {}).get("head_sha") == run["head_sha"],
                "producer run identity mismatch")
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
            download_sealed_zip(content, sealed, allow_promotion=inputs["component"] in PROMOTION_JOBS)
            origin = dict(source_sha=run["head_sha"], run_id=run_id, run_attempt=run["run_attempt"])
            promotion = None
            if (sealed / "promotion.json").exists():
                promotion = json.loads((sealed / "promotion.json").read_bytes())
                origin = promoted_component_origin(promotion, json.loads((sealed / "receipt.json").read_bytes()),
                                                 run, repository)
                (sealed / "promotion.json").unlink()
            receipt = unpack(sealed, output, inputs, repository=repository,
                             producer_key=item["name"].rsplit("-", 1)[-1] if expected_main_sha else None, **origin)
        receipt_path.write_bytes(encoded({**receipt, "restored_artifact_id": artifact_id,
                                         **({"promotion": promotion} if promotion else {})}) + b"\n")
        return True
    if expected_main_sha is not None:
        print(f"Missing accepted Catalog artifact at {expected_main_sha}", file=sys.stderr)
    return False


def catalog_workflow_paths(event: str, workflow: Path) -> list[str]:
    section = workflow.read_text(encoding="utf-8").split(f"  {event}:\n", 1)[1]
    result, in_paths = [], False
    for line in section.splitlines():
        if line and not line.startswith("    "):
            break
        if line == "    paths:":
            in_paths = True
            continue
        if line.startswith("    ") and not line.startswith("      "):
            in_paths = False
        if in_paths and line.strip().startswith('- "'):
            result.append(line.strip().split('"', 2)[1])
    require(result, "missing Catalog CI path filters for " + event)
    return result


def catalog_path_routes(patterns: list[str], path: str) -> bool:
    selected = False
    for pattern in patterns:
        if fnmatchcase(path, pattern.lstrip("!")):
            selected = not pattern.startswith("!")
    return selected


def verify_catalog_publisher_inputs(repo, payload, report_path, inputs, checkout):
    """Check routed inputs from the already-run Publisher, never run it again."""
    report = json.loads(report_path.read_bytes())
    revision = json.loads((payload / "product-revision.json").read_bytes())["revision_sha256"]
    require(report.get("checkout_sha") == checkout
            and report.get("candidate_product_revision") == revision,
            "Publisher input trace checkout or Catalog revision mismatch")
    paths = report.get("publisher_inputs")
    require(isinstance(paths, list) and paths
            and all(isinstance(p, str) and p and not PurePosixPath(p).is_absolute()
                    and ".." not in PurePosixPath(p).parts and PurePosixPath(p).as_posix() == p
                    for p in paths)
            and len(paths) == len(set(paths))
            and "data/device-catalog/production/icpn-v1-manifest.json" in paths,
            "invalid Publisher input trace")
    closure = set(catalog_import_closure(repo))
    python = {path for path in paths if path.endswith(".py")}
    require(python <= closure, "unkeyed Publisher Python inputs: " + ", ".join(sorted(python - closure)))
    data = set(paths) - python
    require(data <= inputs["exported_inputs"].keys(),
            "Publisher inputs outside the committed export: " + ", ".join(sorted(data - inputs["exported_inputs"].keys())))
    workflow = repo / ".github/workflows/python-icpn-sqlite.yml"
    for event in ("push", "pull_request"):
        patterns = catalog_workflow_paths(event, workflow)
        unrouted = sorted(path for path in data | closure if not catalog_path_routes(patterns, path))
        require(not unrouted, "unrouted Publisher inputs for " + event + ": " + ", ".join(unrouted))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("inputs", "restore", "seal", "verify", "build-console", "promote-component"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--component", choices=list(TRUSTED_WORKFLOWS), required=True)
        cmd.add_argument("--repo", type=Path, default=ROOT)
        cmd.add_argument("--resolved-inputs", type=Path)
        if name != "inputs":
            cmd.add_argument("--payload", type=Path, required=True)
        if name in ("restore", "seal", "promote-component"):
            cmd.add_argument("--receipt", type=Path, required=True)
        if name in ("seal", "promote-component"):
            cmd.add_argument("--sealed", type=Path, required=True)
        if name == "restore":
            cmd.add_argument("--expected-main-sha")
        if name == "seal":
            cmd.add_argument("--publisher-input-trace", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "build-console":
            require(args.component == CONSOLE, "build-console requires Console component")
            build_console(args.repo.resolve(), args.payload)
            print("BUILT")
            return 0
        if args.command == "verify":
            verify_component(args.payload, args.component, args.repo.resolve())
            print("VERIFIED")
            return 0
        inputs = component_inputs(args.repo.resolve(), args.component, args.resolved_inputs)
        if args.command == "promote-component":
            try:
                promote_component(args.repo, inputs, args.payload, args.receipt, args.sealed)
            except (CacheError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError,
                    tarfile.TarError, zipfile.BadZipFile) as exc:
                print(f"Component promotion MISS: {exc}", file=sys.stderr)
                print("MISS")
            else:
                print("PROMOTED")
            return 0
        if args.command == "inputs":
            print(key_for(inputs))
        elif args.command == "restore":
            hit = restore(args.repo, inputs, args.payload, args.receipt, os.environ["GITHUB_REPOSITORY"],
                          expected_main_sha=args.expected_main_sha)
            print("HIT" if hit else "MISS")
        else:
            checkout = git(args.repo, "rev-parse", "HEAD").decode().strip()
            if args.component == CATALOG:
                require(args.publisher_input_trace is not None, "Catalog seal requires the actual Publisher input trace")
                verify_catalog_publisher_inputs(args.repo.resolve(), args.payload,
                                                args.publisher_input_trace, inputs, checkout)
            else:
                require(args.publisher_input_trace is None, "Publisher input trace available only for Catalog seal")
            receipt = seal(args.payload, args.sealed, inputs,
                           source_sha=checkout,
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
