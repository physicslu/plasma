"""Minimal PR-B Full-Copy control plane for Host-only release fixtures."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

PROTOCOL = "plasma.ppu.site-worker.v3"
REQUIRED = (
    "ppu-bootstrap-installer.py",
    "ppu-bootstrap-deployment.py",
    "ppu_site_worker.py",
    "ppu_site_worker_service.py",
    "ppu_site_engine.py",
    "ppu_site_adapter_abi5.py",
    "ppu_asset_set.py",
)


def write_control_plane(runtime_dir: Path, *, protocol: str = PROTOCOL,
                        worker_protocol: str | None = None,
                        driver_abi: dict | None = None,
                        extra: dict[str, bytes] | None = None) -> dict[str, str]:
    """Write ``runtime_dir/control-plane`` and return the Runtime declaration."""
    root = runtime_dir / "control-plane"
    root.mkdir(parents=True, exist_ok=True)
    contents = {name: f"# {name}\n".encode() for name in REQUIRED}
    contents["ppu_site_worker.py"] = (
        f'"""fixture"""\nPROTOCOL = "{worker_protocol or protocol}"\n'.encode())
    contents.update(extra or {})
    files = {}
    for name, payload in contents.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        files[name] = hashlib.sha256(payload).hexdigest()
    manifest = {
        "schema": "plasma.ppu.control-plane.v1",
        "site_worker_protocol": worker_protocol or protocol,
        "site_adapter": {"module": "ppu_site_adapter_abi5.py",
                         "driver_abi": driver_abi or {"plasma_swd": [5]}},
        "files": dict(sorted(files.items())),
    }
    (root / "control-plane-manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"path": "control-plane", "manifest": "control-plane-manifest.json",
            "site_worker_protocol": protocol}


_REAL: tuple | None = None


def _script(name: str, module: str):
    import importlib.util
    import sys
    root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(module, control_plane_or_script(name))
    loaded = importlib.util.module_from_spec(spec)
    sys.modules[module] = loaded
    spec.loader.exec_module(loaded)
    return loaded


def real_control_plane():
    """(installer core, runtime dir, runtime manifest) for the repo's real
    same-commit control plane, built once by the release builder."""
    global _REAL
    if _REAL is None:
        import tempfile
        root = Path(__file__).resolve().parents[3]
        core = _script("ppu-z2-installer.py", "ppu_control_plane_fixture_installer_core")
        runtime_tool = _script("ppu-runtime.py", "ppu_control_plane_fixture_runtime_tool")
        runtime = Path(tempfile.mkdtemp(prefix="plasma-full-copy-runtime-"))
        protocol = runtime_tool._build_control_plane(root, runtime / "control-plane")
        runtime_tool._build_root_code(root, runtime / "root-code")
        _REAL = (core, runtime, {"control_plane": {
            "path": "control-plane", "manifest": "control-plane-manifest.json",
            "site_worker_protocol": protocol}})
    return _REAL


def release_with_root_code(extract_to: Path) -> Path:
    """A verified-release root whose runtime/root-code is the repo's real
    Root code closure, as the release builder ships it (#1817 P1)."""
    import shutil
    _core, runtime, _manifest = real_control_plane()
    shutil.copytree(runtime / "root-code", Path(extract_to) / "runtime" / "root-code")
    return Path(extract_to)


def verify_real_control_plane(_verified=None):
    core, runtime, manifest = real_control_plane()
    return core.verify_control_plane_tree(runtime, manifest)


def installed_control_plane(base: Path, *, git_sha: str = "a" * 40,
                            identity_sha: str | None = None,
                            protocol: str = PROTOCOL) -> tuple[Path, Path]:
    """An installed Bootstrap tree bound to an Active Runtime release:
    returns (control_plane_dir, product_root)."""
    import shutil
    _core, runtime, _manifest = real_control_plane()
    control_plane = base / "bootstrap"
    shutil.copytree(runtime / "control-plane", control_plane)
    (control_plane / "control-plane.json").write_text(json.dumps({
        "schema": "plasma.ppu.control-plane-identity.v1",
        "release_git_sha": identity_sha or git_sha,
        "site_worker_protocol": protocol,
    }), encoding="utf-8")
    product = base / "product"
    (product / "current").mkdir(parents=True)
    (product / "current" / "release.json").write_text(
        json.dumps({"git_sha": git_sha}), encoding="utf-8")
    return control_plane, product


_STAGED_CONTROL_PLANE: Path | None = None


def staged_control_plane() -> Path:
    """Flat installed control-plane layout staged once per test process from ps/ (RAO M2-01)."""
    global _STAGED_CONTROL_PLANE
    if _STAGED_CONTROL_PLANE is None:
        import atexit
        import importlib.util
        import shutil
        import tempfile

        repo = Path(__file__).resolve().parents[3]
        spec = importlib.util.spec_from_file_location(
            "ppu_runtime_staged_control_plane", repo / "scripts/ppu-runtime.py")
        tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tool)
        work = Path(tempfile.mkdtemp(prefix="ppu-control-plane-"))
        atexit.register(shutil.rmtree, work, True)
        _STAGED_CONTROL_PLANE = tool.stage_control_plane(repo, work / "control-plane")
        # The protected Root code tree beside it, as on a device
        # (/opt/plasma/bootstrap -> /opt/plasma/privileged/fpga-root).
        tool._build_root_code(repo, work / "privileged" / "fpga-root")
    return _STAGED_CONTROL_PLANE


def control_plane_or_script(name: str) -> Path:
    """Installed control-plane file (flat staged copy) or, for Host tools, scripts/<name>."""
    staged = staged_control_plane() / name
    if staged.is_file():
        return staged
    repo = Path(__file__).resolve().parents[3]
    if (repo / "scripts" / name).is_file():
        return repo / "scripts" / name
    found = sorted((repo / "ps").rglob(name))
    assert len(found) == 1, f"expected exactly one PS source for {name}: {found}"
    return found[0]
