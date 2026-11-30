#!/usr/bin/env python3
"""Build and install a Controller-only locked wheelhouse candidate.

Build is connected; install uses local binary wheels only. The caller must
enforce OS-level network isolation for air-gapped acceptance.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import platform
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import venv
import zipfile
from email.parser import BytesParser


SWAGGER_ASSET_WHEEL_SHA256 = "60c8399fd7d3e3b01510e14468709e3dea1a0e773ef920372d057392d736a1f9"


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
        if name == "fastapi-offline" and digest != SWAGGER_ASSET_WHEEL_SHA256:
            raise ValueError("unapproved Swagger asset wheel digest")
        records[name] = f"{name}=={version} --hash=sha256:{digest}"
    required = {"plasma-multichannel", "fastapi", "uvicorn", "pydantic-core", "fastapi-offline"}
    if not required <= records.keys():
        raise ValueError(f"missing Controller wheels: {sorted(required - records.keys())}")
    return ("\n".join(records[name] for name in sorted(records)) + "\n").encode("ascii")


def wheel_license_inventory(directory: Path) -> tuple[dict, dict[str, bytes]]:
    """Retain distributed license texts verbatim and bind them to wheel identity.

    Metadata is an inventory, not a legal conclusion about bundled assets.
    """
    records, notices = {}, {}
    for wheel in sorted(directory.glob("*.whl")):
        with zipfile.ZipFile(wheel) as archive:
            members = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
            if len(members) != 1:
                raise ValueError(f"invalid wheel metadata: {wheel.name}")
            metadata = BytesParser().parsebytes(archive.read(members[0]))
            name = re.sub(r"[-_.]+", "-", metadata["Name"]).lower()
            if name == "plasma-multichannel":
                continue
            dist_root = members[0].rsplit("/", 1)[0] + "/"
            license_paths = []
            for member in sorted(archive.namelist()):
                if not member.startswith(dist_root) or member.endswith("/"):
                    continue
                relative = member[len(dist_root):]
                parts = relative.split("/")
                if any(part in ("", ".", "..") or "\\" in part or ":" in part for part in parts):
                    raise ValueError(f"unsafe wheel metadata path: {member}")
                if parts[0].lower() != "licenses" and not parts[-1].lower().startswith(("license", "copying", "notice")):
                    continue
                path = name + "/" + relative
                data = archive.read(member)
                if data:
                    notices[path] = data
                    license_paths.append({"path": path, "sha256": hashlib.sha256(data).hexdigest()})
            records[name] = {
                "version": metadata["Version"],
                "wheel": wheel.name,
                "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                "license_expression": metadata.get("License-Expression"),
                "license_metadata": metadata.get("License"),
                "license_files": license_paths,
            }
    return records, notices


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
    # EnvBuilder's implicit ensurepip uses -I and ignores PYTHON* variables.
    # Bootstrap explicitly from CPython's bundled pip wheel. The child pip
    # process inherits safe-path/no-user-site/no-bytecode without -I ignoring
    # those variables. All later pip operations retain isolated mode.
    venv.EnvBuilder(with_pip=False, system_site_packages=False).create(target)
    python = target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("PIP_", "PYTHON"))}
    env["PIP_CONFIG_FILE"] = os.devnull
    bootstrap_env = {**env, "PYTHONDONTWRITEBYTECODE": "1",
                     "PYTHONNOUSERSITE": "1", "PYTHONSAFEPATH": "1"}
    subprocess.run([
        str(python), "-B", "-s", "-P", "-m", "ensurepip",
        "--upgrade", "--default-pip",
    ], check=True, env=bootstrap_env)
    subprocess.run([
        str(python), "-I", "-B", "-m", "pip", "--disable-pip-version-check",
        "--no-cache-dir", "install", "--no-index", "--only-binary=:all:",
        "--find-links", str(directory), "--require-hashes", "-r", str(lock),
    ], check=True, env=env)
    subprocess.run([str(python), "-I", "-B", "-m", "pip", "check"], check=True, env=env)
    subprocess.run([
        str(python), "-I", "-B", "-c",
        "import fastapi, uvicorn, pydantic_core; "
        "from plasma_manager.asgi import create_app; "
        "from plasma_manager.bootstrap_server import BootstrapManagerRequest; "
        "assert create_app(BootstrapManagerRequest) is not None",
    ], check=True, env=env)



def verify_catalog_seed_boundary(python: Path, launcher: Path, database: Path,
                                 root: Path, env: dict[str, str]) -> None:
    """Exercise the installed product's clean-replacement policy on disposable copies."""
    def reject_seed(path: Path) -> None:
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        result = subprocess.run(
            [str(python), "-I", "-B", str(launcher), "--seed-catalog", str(path)],
            cwd=root, env=env, capture_output=True, text=True, errors="replace", timeout=180,
        )
        if (result.returncode == 0 or "target already exists" not in result.stderr
                or hashlib.sha256(path.read_bytes()).hexdigest() != before):
            raise RuntimeError(f"existing Catalog was not safely rejected: {path}: {result.stderr}")

    for version in (3, 4):
        legacy = root / f"legacy-v{version}.sqlite3"
        with sqlite3.connect(legacy) as conn:
            conn.execute(f"PRAGMA user_version={version}")
            conn.execute("CREATE TABLE local_fixture (value TEXT)")
            conn.execute("INSERT INTO local_fixture VALUES ('preserve-me')")
        reject_seed(legacy)
        before = hashlib.sha256(legacy.read_bytes()).hexdigest()
        result = subprocess.run(
            [str(python), "-I", "-B", "-c",
             "import sys; from pathlib import Path; "
             "from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository; "
             "CatalogSqliteShadowRepository(Path(sys.argv[1])).read_active()", str(legacy)],
            cwd=root, env={**env, "PLASMA_CATALOG_PRODUCT_ONLY": "1"},
            capture_output=True, text=True, errors="replace", timeout=60,
        )
        if (result.returncode == 0 or "clean replacement required" not in result.stderr
                or hashlib.sha256(legacy.read_bytes()).hexdigest() != before):
            raise RuntimeError(f"unsupported Catalog format did not fail closed: {result.stderr}")

    # Current-format local data is not disposable. Exercise real installed
    # repository methods on an independent copy, not the active smoke DB.
    current = root / "existing-product-v5.sqlite3"
    shutil.copyfile(database, current)
    profile_code = (
        "import hashlib,json,sys; from pathlib import Path; "
        "from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository; "
        "r=CatalogSqliteShadowRepository(Path(sys.argv[1])); "
        "assert r.is_product_database(); "
        "p={'profile_id':'local-smoke','official':False,'execution_authorized':False,'catalog_level':1}; "
        "r.put_local_profile('packaging-smoke','STMicroelectronics','STM32F103C8T6',p,actor='smoke'); "
        "r.create_programming_profile(exact_icpn='STM32F103C8T6',display_name='Local smoke',"
        "base_route_id='test',snapshot_json='{}',snapshot_sha256=hashlib.sha256(b'{}').hexdigest(),actor='smoke'); "
        "print(json.dumps({'revision':r.read_active().revision_sha256,"
        "'profiles':r.programming_profiles(),'overlay':r.get_local_profile('packaging-smoke',"
        "'STMicroelectronics','STM32F103C8T6')},sort_keys=True))"
    )
    read_code = (
        "import json,sys; from pathlib import Path; "
        "from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository; "
        "r=CatalogSqliteShadowRepository(Path(sys.argv[1])); "
        "print(json.dumps({'revision':r.read_active().revision_sha256,"
        "'profiles':r.programming_profiles(),'overlay':r.get_local_profile('packaging-smoke',"
        "'STMicroelectronics','STM32F103C8T6')},sort_keys=True))"
    )
    def run_repository(code: str) -> dict:
        result = subprocess.run(
            [str(python), "-I", "-B", "-c", code, str(current)], cwd=root,
            env={**env, "PLASMA_CATALOG_PRODUCT_ONLY": "1"}, check=True,
            capture_output=True, text=True, timeout=120,
        )
        return json.loads(result.stdout)

    expected = run_repository(profile_code)
    if not expected["profiles"] or not expected["overlay"]:
        raise RuntimeError("current-format local fixture was not created")
    reject_seed(current)
    if run_repository(read_code) != expected:
        raise RuntimeError("existing v5 Catalog/Profile/overlay changed")
    print("Catalog clean replacement boundary and current-format local data preservation: PASS", flush=True)


def smoke(target: Path, launcher: Path | None = None) -> None:
    """Exercise an installed candidate over loopback (no PPU or DUT)."""
    python = target.resolve() / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    with tempfile.TemporaryDirectory(prefix="plasma-asgi-smoke-") as temporary:
        root = Path(temporary)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        config = root / "manager.json"
        config.write_text(json.dumps({"manager": {
            "host": "127.0.0.1", "port": port,
            "registry_state_path": str(root / "registry.json"),
            "observation_db_path": str(root / "observations.sqlite3"),
        }, "ppus": []}), encoding="utf-8")
        env = {key: value for key, value in os.environ.items()
               if not key.upper().startswith("PLASMA_") and key.upper() not in {"PYTHONPATH", "PYTHONHOME"}}
        command = ["-I", "-B", "-m", "plasma_manager.asgi"]
        if launcher is not None:
            launcher = launcher.resolve()
            database = root / "provisioned-catalog.sqlite3"
            env["PLASMA_CATALOG_SQLITE_DB"] = str(database)
            # First install seeds the trusted Product v5 artifact; never import
            # engineering sources into a product runtime.
            subprocess.run([str(python), "-I", "-B", str(launcher), "--seed-catalog",
                            str(database)], cwd=root, env=env, check=True, timeout=180)
            verify_catalog_seed_boundary(python, launcher, database, root, env)
            command = ["-I", "-B", str(launcher)]
        log_path = root / "manager.log"
        with log_path.open("wb") as log:
            process = subprocess.Popen([
                str(python), *command, "--config", str(config),
            ], cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)
            def request(method: str, path: str, timeout: float = 2):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
                try:
                    conn.request(method, path)
                    response = conn.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    conn.close()

            try:
                deadline = time.monotonic() + 20
                while True:
                    if process.poll() is not None:
                        raise RuntimeError("Manager candidate exited before readiness")
                    try:
                        status, health = request("GET", "/api/health/live")
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise RuntimeError("Manager candidate readiness timed out")
                        time.sleep(0.1)
                        continue
                    if status != 200 or health.get("ok") is not True:
                        raise RuntimeError("Manager health contract failed")
                    break
                for path in ("/api/registry", "/api/fleet"):
                    status, payload = request("GET", path)
                    if status != 200 or payload.get("ok") is not True:
                        raise RuntimeError(f"Manager read contract failed: {path}")
                status, payload = request("POST", "/api/fleet")
                if status != 405 or payload.get("ok") is not False:
                    raise RuntimeError("Manager mutation denial contract failed")
                if launcher is not None:
                    status, payload = request("GET", "/api/devices/search?q=STM32F103C8T6&limit=1", timeout=60)
                    results = payload.get("results", [])
                    if status != 200 or not results or results[0].get("icpn") != "STM32F103C8T6":
                        raise RuntimeError("clean-extracted Manager Catalog contract failed")
                    print("Clean-extracted Manager launcher and Catalog smoke: PASS")
            except BaseException:
                print(log_path.read_text(encoding="utf-8", errors="replace"), file=sys.stderr)
                raise
            finally:
                if process.poll() is None and os.name == "nt":
                    # Windows venv python.exe can be a redirector. Terminating
                    # only that PID leaves its child holding the log open.
                    result = subprocess.run(
                        ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                        capture_output=True, text=True, timeout=20,
                    )
                    if result.returncode != 0:
                        raise RuntimeError(f"Manager process tree cleanup failed: {result.stdout} {result.stderr}")
                    process.wait(timeout=20)
                elif process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=20)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                        raise RuntimeError("Manager candidate did not shut down")
        if os.name != "nt" and "Finished server process" not in log_path.read_text(encoding="utf-8", errors="replace"):
            raise RuntimeError("Manager graceful shutdown evidence missing")
    print("Installed Manager ASGI loopback smoke: PASS")



def release_target() -> dict[str, str]:
    os_name = {"Linux": "linux", "Darwin": "macos", "Windows": "windows"}.get(platform.system())
    arch = {"amd64": "x86_64", "x64": "x86_64", "x86_64": "x86_64",
            "arm64": "arm64", "aarch64": "arm64"}.get(platform.machine().lower())
    if not os_name or not arch or (os_name == "windows" and arch != "x86_64"):
        raise ValueError("unsupported Controller installer host")
    if sys.implementation.name != "cpython":
        raise ValueError("Controller installer requires CPython")
    return {"platform": os_name, "architecture": arch, "python_abi": sys.implementation.cache_tag}


def release_wheelhouse(runtime: Path) -> tuple[Path, str]:
    runtime = runtime.resolve()
    manifest = json.loads((runtime / "control-station-runtime.json").read_text(encoding="utf-8"))
    manager = manifest["processes"]["manager"]
    if manifest.get("schema_version") != 2 or manifest.get("role") != "control-station":
        raise ValueError("expected wheel-based Control Station runtime schema v2")
    if manager.get("target") != release_target():
        raise ValueError("wheel runtime target does not match installer interpreter")
    if (manager.get("entrypoint"), manager.get("installer"), manager.get("wheelhouse")) != (
        "manager/run-manager.py", "manager/prepare-venv.py", "manager/wheelhouse"
    ):
        raise ValueError("invalid Manager runtime layout")
    if (runtime / "manager" / "manager.pyz").exists():
        raise ValueError("parallel Manager zipapp is not permitted")
    directory = runtime / "manager" / "wheelhouse"
    lock = directory / "requirements.lock"
    expected = lock_bytes(directory)
    digest = hashlib.sha256(expected).hexdigest()
    if (lock.is_symlink() or lock.read_bytes() != expected
            or manager.get("lock_sha256") != digest
            or manager.get("wheel_count") != len(list(directory.glob("*.whl")))):
        raise ValueError("wheel runtime manifest / lock identity mismatch")
    import ensurepip
    if not ensurepip.version():
        raise ValueError("offline ensurepip prerequisite unavailable")
    return directory, digest


def prepare_release(runtime: Path, target: Path) -> None:
    """Prepare a version-specific venv before the installer activates services.

    The caller must first verify the release artifact and own the target path.
    This command never changes active service pointers or mutable product data.
    """
    directory, digest = release_wheelhouse(runtime)
    if target.is_symlink():
        raise ValueError("venv path must not be a symlink")
    target = target.absolute()
    marker = target / ".plasma-wheel-lock"
    python = target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if target.exists():
        if not marker.is_file() or marker.is_symlink() or marker.read_text(encoding="ascii").strip() != digest:
            raise FileExistsError("existing version directory has no matching installation evidence")
        subprocess.run([str(python), "-I", "-B", "-m", "pip", "check"], check=True)
        subprocess.run([str(python), "-I", "-B", "-c",
                        "import sys, fastapi, uvicorn, pydantic_core; "
                        "assert sys.prefix != sys.base_prefix"], check=True)
        return
    install(directory, target)
    try:
        marker.write_text(digest + "\n", encoding="ascii")
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise


def remove_release_venv(runtime: Path) -> None:
    # Only installer-owned generated venv, never configuration or release payload.
    target = runtime.resolve().parent / "manager-venv"
    if target.is_symlink() or getattr(target, "is_junction", lambda: False)():
        raise ValueError("refusing to remove linked Manager environment")
    if target.exists():
        shutil.rmtree(target)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    builder = commands.add_parser("build")
    builder.add_argument("--project", type=Path, required=True)
    builder.add_argument("--wheelhouse", type=Path, required=True)
    installer = commands.add_parser("install")
    installer.add_argument("--wheelhouse", type=Path, required=True)
    installer.add_argument("--venv", type=Path, required=True)
    release_parser = commands.add_parser("prepare-release")
    release_parser.add_argument("--runtime", type=Path, required=True)
    release_parser.add_argument("--venv", type=Path, required=True)
    probe_parser = commands.add_parser("probe-release")
    probe_parser.add_argument("--runtime", type=Path, required=True)
    cleanup_parser = commands.add_parser("remove-release-venv")
    cleanup_parser.add_argument("--runtime", type=Path, required=True)
    smoke_parser = commands.add_parser("smoke")
    smoke_parser.add_argument("--venv", type=Path, required=True)
    smoke_parser.add_argument("--launcher", type=Path)
    args = parser.parse_args()
    if args.command == "build":
        build(args.project, args.wheelhouse)
    elif args.command == "install":
        install(args.wheelhouse, args.venv)
    elif args.command == "prepare-release":
        prepare_release(args.runtime, args.venv)
    elif args.command == "probe-release":
        release_wheelhouse(args.runtime)
    elif args.command == "remove-release-venv":
        remove_release_venv(args.runtime)
    else:
        smoke(args.venv, args.launcher)


if __name__ == "__main__":
    main()
