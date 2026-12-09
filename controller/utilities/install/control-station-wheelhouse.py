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
import subprocess
import sys
import tempfile
import time
import venv
import zipfile
from email.parser import BytesParser


SWAGGER_ASSET_WHEEL_SHA256 = "60c8399fd7d3e3b01510e14468709e3dea1a0e773ef920372d057392d736a1f9"


def _distribution_metadata(archive: zipfile.ZipFile, wheel: Path) -> tuple[str, object]:
    # Wheels may contain vendored distributions (notably setuptools).
    # Only a unique top-level distribution metadata file identifies the wheel.
    members = [name for name in archive.namelist()
               if re.fullmatch(r"[^/\\]+\.dist-info/METADATA", name)]
    if len(members) != 1:
        raise ValueError(f"invalid wheel metadata: {wheel.name}")
    member = members[0]
    metadata = BytesParser().parsebytes(archive.read(member))
    if not metadata.get("Name") or not metadata.get("Version"):
        raise ValueError(f"incomplete wheel metadata: {wheel.name}")
    return member, metadata


def lock_bytes(directory: Path, *, required: set[str] | None = None) -> bytes:
    records = {}
    for wheel in sorted(directory.glob("*.whl")):
        if not wheel.is_file() or wheel.is_symlink():
            raise ValueError(f"wheel must be a regular local file: {wheel.name}")
        with zipfile.ZipFile(wheel) as archive:
            _, metadata = _distribution_metadata(archive, wheel)
            if wheel.name.startswith("plasma_multichannel-"):
                leaked = set(archive.namelist()) & set(ENGINEERING_ONLY_MODULES)
                if leaked:
                    raise ValueError(f"engineering modules in product Wheel: {sorted(leaked)}")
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
    if required is None:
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
            member, metadata = _distribution_metadata(archive, wheel)
            name = re.sub(r"[-_.]+", "-", metadata["Name"]).lower()
            if name == "plasma-multichannel":
                continue
            dist_root = member.rsplit("/", 1)[0] + "/"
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


RUNTIME_INPUT_WHEELS = {"fastapi", "uvicorn", "pydantic-core", "fastapi-offline", "pyyaml"}


def _input_requirements(project: Path) -> dict:
    # The existing build backend remains authoritative. Do not introduce
    # a second list of application or runtime dependencies.
    import tomllib
    config = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
    build_system = config["build-system"]
    if build_system.get("build-backend") != "setuptools.build_meta" or build_system.get("backend-path"):
        raise ValueError("locked wheel build requires the canonical setuptools backend")
    runtime = [*config["project"]["dependencies"], *config["project"]["optional-dependencies"]["controller"]]
    backend = list(build_system["requires"])
    # Explicit wheel support also covers the older permitted setuptools versions.
    backend.append("wheel")
    return {"runtime": runtime, "backend": backend}


def _resolver_environment() -> dict:
    # Match the connected publisher's configured index but prevent
    # user-site/PYTHONPATH from silently altering the build interpreter.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
    env["PYTHONNOUSERSITE"] = "1"
    return env


def _resolved_manifest(project: Path, inputs: Path) -> dict:
    requirements = _input_requirements(project)
    groups = {"runtime": RUNTIME_INPUT_WHEELS, "backend": {"setuptools", "wheel"}}
    locks = {}
    for name, required in groups.items():
        folder = inputs / name
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError("missing resolved wheel inputs: " + name)
        lock = folder / "requirements.lock"
        expected = lock_bytes(folder, required=required)
        if lock.is_symlink() or not lock.is_file() or lock.read_bytes() != expected:
            raise ValueError("resolved input lock mismatch: " + name)
        if any(not p.is_file() or p.is_symlink() or (p.name != "requirements.lock" and p.suffix != ".whl")
               for p in folder.iterdir()):
            raise ValueError("unexpected resolved wheel input file")
        if b"plasma-multichannel==" in expected:
            raise ValueError("application distribution cannot enter dependency inputs")
        locks[name] = hashlib.sha256(expected).hexdigest()
    return {"schema": "plasma.controller.resolved-inputs.v1",
            "target": release_target(), "python_version": platform.python_version(),
            "python_implementation": sys.implementation.name,
            "pyproject_sha256": hashlib.sha256((project / "pyproject.toml").read_bytes()).hexdigest(),
            "requirements": requirements, "locks_sha256": locks}


def resolve_inputs(project: Path, inputs: Path) -> dict:
    """Connected dependency resolution, before any application wheel is built.

    This creates an immutable candidate input lock, not a claim that future
    package-index resolutions will pick the same dependency versions.
    """
    inputs.mkdir(parents=True, exist_ok=False)
    try:
        requirements = _input_requirements(project)
        for name, required in (("runtime", RUNTIME_INPUT_WHEELS), ("backend", {"setuptools", "wheel"})):
            folder = inputs / name
            folder.mkdir()
            subprocess.run([sys.executable, "-m", "pip", "--disable-pip-version-check",
                            "download", "--only-binary=:all:", "--dest", str(folder),
                            *requirements[name]], check=True, env=_resolver_environment())
            (folder / "requirements.lock").write_bytes(lock_bytes(folder, required=required))
        manifest = _resolved_manifest(project, inputs)
        (inputs / "resolved.json").write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        return manifest
    except BaseException:
        shutil.rmtree(inputs, ignore_errors=True)
        raise


def validate_resolved_inputs(project: Path, inputs: Path) -> dict:
    manifest_file = inputs / "resolved.json"
    if inputs.is_symlink() or manifest_file.is_symlink() or not manifest_file.is_file():
        raise ValueError("missing resolved input manifest")
    if {p.name for p in inputs.iterdir()} != {"runtime", "backend", "resolved.json"}:
        raise ValueError("unexpected resolved input layout")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    if manifest != _resolved_manifest(project, inputs):
        raise ValueError("resolved wheel input identity mismatch")
    return manifest


# Source-only qualification is consumed by the existing Catalog Publisher,
# never by the installed Controller. Keep shared product projection and data
# validation in the Wheel. Source/editable engineering installs are unchanged.
ENGINEERING_ONLY_MODULES = (
    "plasma_core/ic_support.py",
    "plasma_core/manufacturer_device_basic.py",
    "plasma_web/backend_candidate_registry.py",
    "plasma_web/backend_provenance.py",
    "plasma_web/backend_source_reference.py",
    "plasma_web/c5_host_loader_guard.py",
    "plasma_web/catalog_engineering_display.py",
    "plasma_web/catalog_engineering_repository.py",
    "plasma_web/family_ready.py",
    "plasma_web/h5_host_readback_guard.py",
    "plasma_web/microchip_phase1_admission_guard.py",
    "plasma_web/microchip_pic32mx_route_evidence.py",
    "plasma_web/microchip_saml1x_route_evidence.py",
    "plasma_web/microchip_upstream_openocd_evidence.py",
    "plasma_web/nxp_manufacturer_device_evidence.py",
    "plasma_web/nxp_mcxa_route_evidence.py",
    "plasma_web/nxp_s12xe_route_evidence.py",
    "plasma_web/nxp_s12g_route_evidence.py",
    "plasma_web/nxp_mpc5604b_route_evidence.py",
    "plasma_web/nxp_s12p_route_evidence.py",
    "plasma_web/nxp_s12xs_route_evidence.py",
    "plasma_web/nxp_k10_route_evidence.py",
    "plasma_web/nxp_mpc5602b_route_evidence.py",
    "plasma_web/nxp_mpc5603b_route_evidence.py",
    "plasma_web/nxp_mpc5746c_route_evidence.py",
    "plasma_web/nxp_mpc5748g_route_evidence.py",
    "plasma_web/nxp_mpc5607b_route_evidence.py",
    "plasma_web/nxp_mpc5605bk_route_evidence.py",
    "plasma_web/nxp_mpc5606bk_route_evidence.py",
    "plasma_web/nxp_mpc5602d_route_evidence.py",
    "plasma_web/nxp_mpc5604c_route_evidence.py",
    "plasma_web/nxp_mpc5747c_route_evidence.py",
    "plasma_web/openocd_provider_registry.py",
    "plasma_web/physical_compatibility.py",
    "plasma_web/route_evidence_admission.py",
    "plasma_web/catalog_promotion_framework.py",
    "plasma_web/nxp_kl25_qualification.py",
    "plasma_web/openocd_software_qualification.py",
    "plasma_web/programming_qualification.py",
    "plasma_web/stm32f0_qualification.py",
    "plasma_web/stm32f103_low_density_candidate.py",
    "plasma_web/stm32f2_qualification.py",
    "plasma_web/stm32f3_qualification.py",
    "plasma_web/stm32f4_qualification.py",
    "plasma_web/stm32f7_qualification.py",
    "plasma_web/stm32g0_qualification.py",
    "plasma_web/stm32g4_qualification.py",
)


def package_sources(project: Path) -> dict[str, Path]:
    """Resolve the existing setuptools package identities to checkout sources."""
    import tomllib
    project = project.resolve()
    config = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
    settings = config["tool"]["setuptools"]
    packages = settings["packages"]
    mapping = settings.get("package-dir", {})
    if (not isinstance(packages, list) or not all(isinstance(p, str) for p in packages)
            or len(packages) != len(set(packages))
            or not isinstance(mapping, dict) or not set(mapping) <= set(packages)):
        raise ValueError("unsupported setuptools package mapping")
    if mapping and (project.name != "python" or project.parent.name != "software"):
        raise ValueError("explicit package mapping requires repository software/python project")
    repo = project.parent.parent if mapping else project
    result = {}
    for package in packages:
        parts = package.split(".")
        if (len(parts) > 2 or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", part) for part in parts)
                or (len(parts) == 2 and (parts[0] not in packages or package not in mapping))):
            raise ValueError("unsupported package layout for product build")
        logical = Path(*parts)
        relative = mapping.get(package, logical.as_posix())
        if not isinstance(relative, str) or Path(relative).is_absolute():
            raise ValueError(f"invalid relative package source: {package}")
        candidate = project / relative
        resolved = candidate.resolve()
        namespace = any(name.startswith(package + ".") for name in packages)
        initializer = resolved / "__init__.py"
        split_parent = (package in {"plasma_core", "plasma_interfaces", "plasma_server"} and initializer.is_file()
                        and "__path__ = extend_path(__path__, __name__)" in initializer.read_text(encoding="utf-8"))
        if (not resolved.is_relative_to(repo) or resolved.parts[-len(parts):] != tuple(parts)
                or candidate.is_symlink() or not resolved.is_dir()
                or (namespace and initializer.exists() and not split_parent)
                or (not namespace and not (resolved / "__init__.py").is_file())):
            raise ValueError(f"invalid package source: {package}")
        if resolved != project / logical and (project / logical).exists():
            raise ValueError(f"duplicate package source: {package}")
        result[package] = resolved
    for package, directory in result.items():
        if any(directory.is_relative_to(other) or other.is_relative_to(directory)
               for name, other in result.items() if name != package):
            raise ValueError(f"overlapping package source: {package}")
        if "." in package:
            parent, child = package.split(".")
            if (directory.parent / "__init__.py").exists():
                raise ValueError(f"namespace portion must not contain __init__.py: {package}")
            if ((result[parent] / child).exists() or (result[parent] / (child + ".py")).exists()
                    or (directory.parent / (child + ".py")).exists()):
                raise ValueError(f"duplicate package source: {package}")
    return result


def package_source_roots(sources: dict[str, Path]) -> list[str]:
    return list(dict.fromkeys(str(path.parents[name.count(".")]) for name, path in sources.items()))


def stage_product_source(project: Path, source: Path) -> None:
    import tomllib
    manifest = project / "pyproject.toml"
    text = manifest.read_text(encoding="utf-8")
    config = tomllib.loads(text)
    sources = package_sources(project)
    source.mkdir()
    shutil.copyfile(project / config["project"]["readme"], source / config["project"]["readme"])
    # The existing staged wheel is flat and self-contained. Remove only the
    # explicit checkout layout table, then prove all other metadata is unchanged.
    if "package-dir" in config["tool"]["setuptools"]:
        del config["tool"]["setuptools"]["package-dir"]
        text, count = re.subn(
            r"(?ms)^\[tool\.setuptools\.package-dir\][ \t]*\n.*?(?=^\[|\Z)",
            "", text)
        if count != 1 or tomllib.loads(text) != config:
            raise ValueError("unsupported package-dir table in staged pyproject")
        (source / "pyproject.toml").write_text(text, encoding="utf-8")
    else:
        shutil.copyfile(manifest, source / "pyproject.toml")
    # Copy parent before its separately mapped child. copytree refuses an
    # existing destination, so no child can silently overwrite another source.
    for package, directory in sorted(sources.items(), key=lambda item: item[0].count(".")):
        shutil.copytree(directory, source.joinpath(*package.split(".")),
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
    for relative in ENGINEERING_ONLY_MODULES:
        (source / relative).unlink()


def build_locked(project: Path, directory: Path, inputs: Path) -> None:
    """Build the application wheel from verified, pre-resolved binary inputs."""
    project, inputs = project.resolve(), inputs.resolve()
    validate_resolved_inputs(project, inputs)
    directory.mkdir(parents=True, exist_ok=False)
    try:
        with tempfile.TemporaryDirectory(prefix="plasma-controller-wheel-builder-") as temporary:
            root = Path(temporary)
            env_root = root / "venv"
            venv.EnvBuilder(with_pip=True, system_site_packages=False).create(env_root)
            python = env_root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            backend = inputs / "backend"
            env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PIP_", "PYTHON"))}
            env["PIP_CONFIG_FILE"] = os.devnull
            env["PIP_NO_INDEX"] = "1"
            env["PYTHONNOUSERSITE"] = "1"
            subprocess.run([str(python), "-I", "-B", "-m", "pip", "--disable-pip-version-check",
                            "install", "--no-index", "--only-binary=:all:", "--require-hashes",
                            "--find-links", str(backend), "-r", str(backend / "requirements.lock")],
                           env=env, check=True)
            # Clean staging prevents stale build/egg-info from affecting output.
            source = root / "source"
            stage_product_source(project, source)
            subprocess.run([str(python), "-I", "-B", "-m", "pip", "--disable-pip-version-check",
                            "wheel", "--no-index", "--no-deps", "--no-build-isolation",
                            "--only-binary=:all:", "--wheel-dir", str(directory.resolve()), str(source)],
                           env=env, check=True)
        application = list(directory.glob("*.whl"))
        if len(application) != 1 or not application[0].name.startswith("plasma_multichannel-"):
            raise ValueError("locked build did not create exactly one application wheel")
        for wheel in (inputs / "runtime").glob("*.whl"):
            shutil.copyfile(wheel, directory / wheel.name)
        (directory / "requirements.lock").write_bytes(lock_bytes(directory))
        # Keep the existing final wheelhouse lock/installation contract.
        # A resolved input changed during building must not be published.
        validate_resolved_inputs(project, inputs)
        resolved = (inputs / "runtime" / "requirements.lock").read_text(encoding="ascii").splitlines()
        output = (directory / "requirements.lock").read_text(encoding="ascii").splitlines()
        if set(output) - set(resolved) != {line for line in output if line.startswith("plasma-multichannel==")}:
            raise ValueError("locked application build changed runtime dependencies")
        if not set(resolved) <= set(output):
            raise ValueError("locked application build omitted runtime dependency")
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def build(project: Path, directory: Path) -> None:
    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="plasma-controller-product-source-") as temporary:
        source = Path(temporary) / "source"
        stage_product_source(project.resolve(), source)
        subprocess.run([
            sys.executable, "-m", "pip", "--disable-pip-version-check", "wheel",
            "--only-binary=:all:", "--wheel-dir", str(directory),
            str(source) + "[controller]",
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



def verify_installed_http_docs(port: int) -> None:
    """Use the actual installed Uvicorn TCP transport, not ASGI TestClient."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        def get(path: str, expected_status: int = 200) -> tuple[dict[str, str], bytes]:
            connection.request("GET", path)
            response = connection.getresponse()
            headers = {key.lower(): value for key, value in response.getheaders()}
            body = response.read()
            if response.status != expected_status:
                raise RuntimeError(f"installed docs HTTP {response.status}: {path}")
            if "content-length" in headers and int(headers["content-length"]) != len(body):
                raise RuntimeError(f"installed docs HTTP framing mismatch: {path}")
            return headers, body

        headers, page = get("/docs")
        socket_identity = connection.sock
        if (not page or b"https://" in page or b"http://" in page
                or b'"validatorUrl": null' not in page
                or b'"supportedSubmitMethods": []' not in page
                or "connect-src 'self'" not in headers.get("content-security-policy", "")):
            raise RuntimeError("installed Swagger page is not local and read-only")
        headers, schema = get("/openapi.json")
        if socket_identity is None or connection.sock is not socket_identity:
            raise RuntimeError("installed Manager HTTP keep-alive was not preserved")
        paths = json.loads(schema).get("paths", {})
        if ("get" not in paths.get("/api/health/live", {})
                or "post" not in paths.get("/api/programming/batches", {})
                or "/{path}" in paths):
            raise RuntimeError("installed OpenAPI contract mismatch")
        for asset, media_type in (
            ("swagger-ui-bundle.js", "application/javascript"),
            ("swagger-ui.css", "text/css"),
            ("favicon.png", "image/png"),
        ):
            local_path = "/docs/assets/" + asset
            if local_path.encode("ascii") not in page:
                raise RuntimeError(f"Swagger page is missing local asset reference: {asset}")
            headers, body = get(local_path)
            if not body or not headers.get("content-type", "").startswith(media_type):
                raise RuntimeError(f"installed Swagger asset invalid: {asset}")
            print(f"Installed Swagger asset: {asset} sha256={hashlib.sha256(body).hexdigest()}", flush=True)
        get("/docs/assets/unknown.js", expected_status=404)
    finally:
        connection.close()
    print("Installed Uvicorn HTTP keep-alive and local read-only Swagger: PASS", flush=True)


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
        # The candidate interpreter must not see source-only modules, even via
        # an accidental editable installation or external PYTHONPATH.
        modules = [path[:-3].replace("/", ".") for path in ENGINEERING_ONLY_MODULES]
        probe = ("import importlib.util, sys; "
                 "leaks = [m for m in sys.argv[1:] if importlib.util.find_spec(m) is not None]; "
                 "assert not leaks, leaks")
        subprocess.run([str(python), "-I", "-B", "-c", probe, *modules],
                       cwd=root, env=env, check=True, timeout=30)
        command = ["-I", "-B", "-m", "plasma_manager.asgi"]
        if launcher is not None:
            launcher = launcher.resolve()
            database = root / "provisioned-catalog.sqlite3"
            env["PLASMA_CATALOG_SQLITE_DB"] = str(database)
            # First install seeds the trusted Product v5 artifact; never import
            # engineering sources into a product runtime.
            subprocess.run([str(python), "-I", "-B", str(launcher), "--seed-catalog",
                            str(database)], cwd=root, env=env, check=True, timeout=180)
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
                verify_installed_http_docs(port)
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
    staging = commands.add_parser("stage-source")
    staging.add_argument("--project", type=Path, required=True)
    staging.add_argument("--output", type=Path, required=True)
    builder = commands.add_parser("build")
    builder.add_argument("--project", type=Path, required=True)
    builder.add_argument("--wheelhouse", type=Path, required=True)
    builder.add_argument("--resolved-inputs", type=Path)
    resolver = commands.add_parser("resolve-inputs")
    resolver.add_argument("--project", type=Path, required=True)
    resolver.add_argument("--output", type=Path, required=True)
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
    if args.command == "stage-source":
        stage_product_source(args.project.resolve(), args.output.resolve())
    elif args.command == "build":
        if args.resolved_inputs is None:
            build(args.project, args.wheelhouse)
        else:
            build_locked(args.project, args.wheelhouse, args.resolved_inputs)
    elif args.command == "resolve-inputs":
        print(json.dumps(resolve_inputs(args.project, args.output), sort_keys=True))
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
