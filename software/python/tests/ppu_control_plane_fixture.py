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


def build_root_code(tool, repo: Path, destination: Path) -> None:
    """The release's Root code. Its bytecode needs the pinned Python 3.12; in
    the Python 3.10 test run, which never reads it, placeholders stand in."""
    import sys
    if sys.version_info[:2] != tool.BYTECODE_PYTHON:
        def placeholders(tree):
            for source in list(tree.rglob("*.py")):
                target = tree / tool._root_bytecode_path(source.relative_to(tree).as_posix())
                target.parent.mkdir(exist_ok=True)
                target.write_bytes(b"not for this Python: " + source.name.encode())
                target.chmod(0o644)
        tool._compile_root_code = placeholders
    tool._build_root_code(repo, destination)


def real_control_plane():
    """(installer core, runtime dir, runtime manifest) for the repo's real
    same-commit control plane, built once by the release builder."""
    global _REAL
    if _REAL is None:
        import os
        import tempfile
        root = Path(__file__).resolve().parents[3]
        core = _script("ppu-z2-installer.py", "ppu_control_plane_fixture_installer_core")
        runtime_tool = _script("ppu-runtime.py", "ppu_control_plane_fixture_runtime_tool")
        runtime = Path(tempfile.mkdtemp(prefix="plasma-full-copy-runtime-"))
        # A device tree is never group-writable, whatever the umask of the test host.
        umask = os.umask(0o022)
        try:
            protocol = runtime_tool._build_control_plane(root, runtime / "control-plane")
            build_root_code(runtime_tool, root, runtime / "root-code")
        finally:
            os.umask(umask)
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
        tree = work / "privileged" / "fpga-root"
        build_root_code(tool, repo, tree)
        pin_root_tree(tree)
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


def root_owned_view(monkeypatch, tree: Path) -> None:
    """Host confinement only: ``tree`` and its ancestors are seen (lstat) as
    root-owned and not group/other-writable, as a protected Root tree is on a
    PPU, so the real Root code verifier (expected_uid=0) runs unchanged.
    Nothing else's ownership is altered; contents, inode and times are real."""
    import os

    tree = Path(tree)
    chain = {str(p) for p in (tree, *tree.parents)}
    real = os.stat

    def stat(path, *args, follow_symlinks=True, **kwargs):
        st = real(path, *args, follow_symlinks=follow_symlinks, **kwargs)
        text = "" if isinstance(path, int) else os.fspath(path)
        if follow_symlinks or not (text in chain or text.startswith(str(tree) + "/")):
            return st
        values = list(st)
        values[0] = st.st_mode & ~0o022
        values[4] = 0
        return os.stat_result(values, {"st_mtime_ns": st.st_mtime_ns,
                                       "st_ctime_ns": st.st_ctime_ns})
    monkeypatch.setattr(os, "stat", stat)
    # Python < 3.12 pathlib binds os.lstat/os.stat through its accessor.
    # Resolve os.stat at call time so a test's own later patch still applies.
    monkeypatch.setattr(Path, "lstat", lambda self: os.stat(self, follow_symlinks=False))
    monkeypatch.setattr(Path, "stat", lambda self, *, follow_symlinks=True:
                        os.stat(self, follow_symlinks=follow_symlinks))


def pin_root_tree(tree: Path) -> None:
    """Pin ``tree`` as the Coordinator leaves it: directories 0755, files
    0644, root-private manifest written last by the verifier's own format."""
    import importlib.util
    import os
    tree = Path(tree)
    for path in (tree, *tree.rglob("*")):
        if path.name != ".plasma-privileged-code.json":
            path.chmod(0o755 if path.is_dir() else 0o644)
    spec = importlib.util.spec_from_file_location(
        "ppu_control_plane_fixture_root_verifier",
        Path(__file__).resolve().parents[3] / "ps/root/ppu_privileged_source.py")
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    manifest = tree / verifier.MANIFEST
    temporary = manifest.with_name(manifest.name + ".new")
    temporary.write_bytes(verifier.manifest_bytes(tree))
    temporary.chmod(0o600)
    os.replace(temporary, manifest)
