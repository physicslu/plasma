from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import tarfile
import types
import zipfile
from pathlib import Path

import pytest

from .ppu_control_plane_fixture import write_control_plane

from .ppu_control_plane_fixture import staged_control_plane

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = staged_control_plane() / "ppu-z2-installer.py"
spec = importlib.util.spec_from_file_location("ppu_z2_installer", SCRIPT)
assert spec is not None and spec.loader is not None
installer = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = installer
spec.loader.exec_module(installer)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def _fake_release(
    root: Path,
    *,
    hardware_boundary: dict[str, bool] | None = None,
    symlink_member: bool = False,
    legacy_catalog_data: bool = False,
    control_plane: bool = True,
) -> Path:
    bundle = root / "bundle" / "plasma-release"
    runtime = bundle / "runtime"
    app = runtime / "ppu" / "ppu.pyz"
    app.parent.mkdir(parents=True)

    with zipfile.ZipFile(app, "w") as archive:
        archive.writestr("__main__.py", "print('ok')\n")

    # OPF S5 / PR-C1: a current PPU runtime carries no Catalog / IC Support.
    runtime_manifest: dict[str, object] = {
        "schema_version": 1,
        "role": "ppu",
        "hardware_boundary": hardware_boundary
        if hardware_boundary is not None
        else dict(installer.EXPECTED_HARDWARE_BOUNDARY),
    }
    if control_plane:
        runtime_manifest["control_plane"] = write_control_plane(runtime)
    if legacy_catalog_data:
        # Pre-PR-C1 release layout: shipped Catalog data is tolerated, never required.
        catalog = runtime / "data" / "device-catalog" / "production" / "icpn-v1-manifest.json"
        catalog.parent.mkdir(parents=True)
        catalog.write_text('{"schema_version":1}\n', encoding="utf-8")
        (runtime / "data" / "ic-support" / "profiles").mkdir(parents=True)
        runtime_manifest["data"] = {
            "device_catalog_manifest": "data/device-catalog/production/icpn-v1-manifest.json",
            "ic_support_root": "data/ic-support",
        }
    (runtime / "ppu-runtime.json").write_text(
        json.dumps(runtime_manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    release_manifest = {
        "schema_version": 1,
        "product": "plasma",
        "product_version": "0.1.0",
        "git_sha": "a" * 40,
        "role": "ppu",
        "platform": "linux",
        "architecture": "armv7l",
        "target": "linux-armv7l",
        "build_timestamp": "2026-09-06T00:00:00Z",
        "archive_format": "tar.gz",
        "contracts": {"plasma_protocol": "3.3", "web_rest_api": "3"},
        "components": {"python": "0.3.2"},
        "layout": {"runtime": "runtime", "config_defaults": "config/defaults"},
    }
    (bundle / "release.json").write_text(
        json.dumps(release_manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    if symlink_member:
        (runtime / "bad-link").symlink_to("ppu/ppu.pyz")

    files = sorted(
        path for path in bundle.rglob("*") if path.is_file() and not path.is_symlink()
    )
    (bundle / "SHA256SUMS").write_text(
        "".join(
            f"{_sha256(path)}  {path.relative_to(bundle).as_posix()}\n" for path in files
        ),
        encoding="utf-8",
    )

    artifact = root / "plasma-ppu-0.1.0-linux-armv7l.tar.gz"
    with tarfile.open(artifact, "w:gz") as archive:
        archive.add(bundle, arcname="plasma-release", recursive=True)
    Path(str(artifact) + ".sha256").write_text(
        f"{_sha256(artifact)}  {artifact.name}\n",
        encoding="utf-8",
    )
    return artifact


def test_release_verifier_accepts_canonical_ps_only_bundle(tmp_path: Path) -> None:
    artifact = _fake_release(tmp_path)
    verified = installer.verify_release(
        artifact,
        extract_to=tmp_path / "verified",
    )
    assert verified.product_version == "0.1.0"
    assert verified.git_sha == "a" * 40
    assert verified.release_id == "0.1.0-aaaaaaaaaaaa"
    assert verified.runtime_manifest["hardware_boundary"] == installer.EXPECTED_HARDWARE_BOUNDARY


def test_release_verifier_requires_no_catalog_and_tolerates_legacy_catalog(tmp_path: Path) -> None:
    current = installer.verify_release(_fake_release(tmp_path / "current"),
                                       extract_to=tmp_path / "current-verified")
    assert "data" not in current.runtime_manifest
    assert not (tmp_path / "current-verified" / "plasma-release" / "runtime" / "data").exists()
    legacy = installer.verify_release(_fake_release(tmp_path / "legacy", legacy_catalog_data=True),
                                      extract_to=tmp_path / "legacy-verified")
    assert legacy.runtime_manifest["data"]["ic_support_root"] == "data/ic-support"


def test_release_verifier_rejects_tampered_archive_sidecar(tmp_path: Path) -> None:
    artifact = _fake_release(tmp_path)
    Path(str(artifact) + ".sha256").write_text(
        f"{'0' * 64}  {artifact.name}\n",
        encoding="utf-8",
    )
    with pytest.raises(installer.Z2InstallerError, match="does not match"):
        installer.verify_release(artifact, extract_to=tmp_path / "verified")


def test_release_verifier_rejects_non_regular_tar_member(tmp_path: Path) -> None:
    artifact = _fake_release(tmp_path, symlink_member=True)
    with pytest.raises(installer.Z2InstallerError, match="non-regular"):
        installer.verify_release(artifact, extract_to=tmp_path / "verified")


def test_release_verifier_rejects_open_hardware_boundary(tmp_path: Path) -> None:
    boundary = dict(installer.EXPECTED_HARDWARE_BOUNDARY)
    boundary["accesses_pl"] = True
    artifact = _fake_release(tmp_path, hardware_boundary=boundary)
    with pytest.raises(installer.Z2InstallerError, match="hardware boundary is not closed"):
        installer.verify_release(artifact, extract_to=tmp_path / "verified")


def test_isolated_python_must_be_plasma_owned_armv7_final_and_311_or_newer(tmp_path: Path) -> None:
    product_root = tmp_path / "opt" / "plasma"
    python_path = product_root / "python" / "3.11.9" / "bin" / "python3"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("placeholder\n", encoding="utf-8")
    python_path.chmod(0o755)

    runtime = installer.validate_plasma_python(
        python_path,
        product_root=product_root,
        probe=lambda path: {
            "version": [3, 11, 9],
            "releaselevel": "final",
            "machine": "armv7l",
            "executable": str(path),
        },
    )
    assert runtime.version == "3.11.9"
    assert runtime.architecture == "armv7l"
    assert runtime.releaselevel == "final"

    with pytest.raises(installer.Z2InstallerError, match="required 3.11"):
        installer.validate_plasma_python(
            python_path,
            product_root=product_root,
            probe=lambda path: {
                "version": [3, 10, 4],
                "releaselevel": "final",
                "machine": "armv7l",
                "executable": str(path),
            },
        )

    with pytest.raises(installer.Z2InstallerError, match="final release"):
        installer.validate_plasma_python(
            python_path,
            product_root=product_root,
            probe=lambda path: {
                "version": [3, 11, 0],
                "releaselevel": "candidate",
                "machine": "armv7l",
                "executable": str(path),
            },
        )

    outside = tmp_path / "usr" / "bin" / "python3"
    outside.parent.mkdir(parents=True)
    outside.write_text("placeholder\n", encoding="utf-8")
    outside.chmod(0o755)
    with pytest.raises(installer.Z2InstallerError, match="must live under"):
        installer.validate_plasma_python(
            outside,
            product_root=product_root,
            probe=lambda path: {
                "version": [3, 12, 0],
                "releaselevel": "final",
                "machine": "armv7l",
                "executable": str(path),
            },
        )


def test_systemd_units_bind_absolute_isolated_python_and_keep_ps_only_boundary(tmp_path: Path) -> None:
    paths = installer.InstallPaths(
        product_root=tmp_path / "opt" / "plasma",
        config_root=tmp_path / "etc" / "plasma",
        state_root=tmp_path / "var" / "lib" / "plasma",
        log_root=tmp_path / "var" / "log" / "plasma",
        systemd_root=tmp_path / "etc" / "systemd" / "system",
    )
    python_path = paths.product_root / "python" / "3.11.9" / "bin" / "python3"
    runtime = installer.PythonRuntime(python_path, "3.11.9", "armv7l")
    units = installer.render_systemd_units(
        paths=paths,
        python_runtime=runtime,
        gateway_host="192.168.2.99",
    )
    server = units["plasma-server.service"]
    gateway = units["plasma-web.service"]
    assert f"ExecStart={python_path}" in server
    assert f"ExecStart={python_path}" in gateway
    assert "/usr/bin/python3" not in server + gateway
    assert "--host 192.168.2.99 --port 18080" in gateway
    assert "--plasma-host 127.0.0.1 --plasma-port 9900" in gateway
    assert "NoNewPrivileges=true" in server
    assert "ProtectSystem=strict" in server
    # One capability for the one service that sets the clock (#1904).
    assert "User=plasma\n" in server
    assert "AmbientCapabilities=CAP_SYS_TIME\nCapabilityBoundingSet=CAP_SYS_TIME\n" in server
    assert "Capabilit" not in gateway

    config = installer.render_ppu_config(
        ppu_id="z2-dev-01",
        facility_id="lab",
        display_name="Plasma Z2 PS",
        state_root=paths.state_root,
        log_root=paths.log_root,
    )
    assert "sites: []" not in config
    assert "max_supported_sites: 8" in config
    # OPF S5 / PR-C1: no Catalog environment is configured for PPU services.
    for unit in (server, gateway):
        assert "PLASMA_IC_SUPPORT_ROOT" not in unit
        assert "PLASMA_DEVICE_CATALOG_MANIFEST" not in unit
        assert "device-catalog" not in unit and "ic-support" not in unit


def test_gateway_bind_is_explicit_and_not_wildcard() -> None:
    assert installer._validate_gateway_host("192.168.2.99") == "192.168.2.99"
    for value in ("0.0.0.0", "127.0.0.1", "not-an-address"):
        with pytest.raises(installer.Z2InstallerError):
            installer._validate_gateway_host(value)


def test_local_health_probe_is_explicitly_proxy_free() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    assert "ProxyHandler({})" in source
    assert "build_opener" in source


def test_failed_activation_restores_previous_release_config_and_units(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _fake_release(tmp_path)
    verified = installer.verify_release(artifact, extract_to=tmp_path / "verified")
    paths = installer.InstallPaths(
        product_root=tmp_path / "opt" / "plasma",
        config_root=tmp_path / "etc" / "plasma",
        state_root=tmp_path / "var" / "lib" / "plasma",
        log_root=tmp_path / "var" / "log" / "plasma",
        systemd_root=tmp_path / "etc" / "systemd" / "system",
    )
    previous = paths.releases_root / "0.0.9-previous"
    previous.mkdir(parents=True)
    paths.current.parent.mkdir(parents=True, exist_ok=True)
    paths.current.symlink_to(previous)

    old_config = "old-config\n"
    old_server = "old-server-unit\n"
    old_gateway = "old-gateway-unit\n"
    paths.config_root.mkdir(parents=True)
    paths.systemd_root.mkdir(parents=True)
    (paths.config_root / "ppu.yaml").write_text(old_config, encoding="utf-8")
    (paths.systemd_root / "plasma-server.service").write_text(old_server, encoding="utf-8")
    (paths.systemd_root / "plasma-web.service").write_text(old_gateway, encoding="utf-8")

    monkeypatch.setattr(installer, "_chown_tree", lambda *args: None)
    monkeypatch.setattr(installer.os, "chown", lambda *args: None)
    monkeypatch.setattr(
        installer.pwd,
        "getpwnam",
        lambda name: types.SimpleNamespace(pw_uid=1001, pw_gid=1001),
    )
    monkeypatch.setattr(
        installer.grp,
        "getgrnam",
        lambda name: types.SimpleNamespace(gr_gid=1001),
    )

    calls: list[tuple[str, ...]] = []

    def fake_systemctl(*args: str) -> None:
        calls.append(args)

    def failed_health(host: str) -> dict[str, object]:
        raise installer.Z2InstallerError("synthetic readiness failure")

    runtime = installer.PythonRuntime(
        paths.product_root / "python" / "3.11.9" / "bin" / "python3",
        "3.11.9",
        "armv7l",
    )
    with pytest.raises(installer.Z2InstallerError, match="previous configuration/release was restored"):
        installer.install_release(
            verified,
            python_runtime=runtime,
            gateway_host="192.168.2.99",
            paths=paths,
            ppu_id="z2-dev-01",
            facility_id="lab",
            display_name="Plasma Z2 PS",
            systemctl=fake_systemctl,
            health_check=failed_health,
            ensure_service_account=lambda: None,
        )

    assert paths.current.resolve() == previous.resolve()
    assert (paths.config_root / "ppu.yaml").read_text(encoding="utf-8") == old_config
    assert (paths.systemd_root / "plasma-server.service").read_text(encoding="utf-8") == old_server
    assert (paths.systemd_root / "plasma-web.service").read_text(encoding="utf-8") == old_gateway
    assert ("daemon-reload",) in calls
    assert ("restart", "plasma-server.service") in calls
    assert ("restart", "plasma-web.service") in calls


def test_first_install_failure_removes_candidate_managed_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _fake_release(tmp_path)
    verified = installer.verify_release(artifact, extract_to=tmp_path / "verified")
    paths = installer.InstallPaths(
        product_root=tmp_path / "opt" / "plasma",
        config_root=tmp_path / "etc" / "plasma",
        state_root=tmp_path / "var" / "lib" / "plasma",
        log_root=tmp_path / "var" / "log" / "plasma",
        systemd_root=tmp_path / "etc" / "systemd" / "system",
    )
    monkeypatch.setattr(installer, "_chown_tree", lambda *args: None)
    monkeypatch.setattr(installer.os, "chown", lambda *args: None)
    monkeypatch.setattr(
        installer.pwd,
        "getpwnam",
        lambda name: types.SimpleNamespace(pw_uid=1001, pw_gid=1001),
    )
    monkeypatch.setattr(
        installer.grp,
        "getgrnam",
        lambda name: types.SimpleNamespace(gr_gid=1001),
    )
    calls: list[tuple[str, ...]] = []

    with pytest.raises(installer.Z2InstallerError, match="restored"):
        installer.install_release(
            verified,
            python_runtime=installer.PythonRuntime(
                paths.product_root / "python" / "3.11.9" / "bin" / "python3",
                "3.11.9",
                "armv7l",
            ),
            gateway_host="192.168.2.99",
            paths=paths,
            ppu_id="z2-dev-01",
            facility_id="lab",
            display_name="Plasma Z2 PS",
            systemctl=lambda *args: calls.append(args),
            health_check=lambda host: (_ for _ in ()).throw(
                installer.Z2InstallerError("synthetic readiness failure")
            ),
            ensure_service_account=lambda: None,
        )

    assert not paths.current.exists() and not paths.current.is_symlink()
    assert not (paths.config_root / "ppu.yaml").exists()
    assert not (paths.systemd_root / "plasma-server.service").exists()
    assert not (paths.systemd_root / "plasma-web.service").exists()
    assert not (paths.systemd_root / "plasma-site-worker.service").exists()
    assert not (paths.systemd_root / "plasma-package-control.service").exists()
    assert not (paths.config_root / "ppu-package-actions.json").exists()
    assert ("disable", "--now", "plasma-web.service") in calls
    assert ("disable", "--now", "plasma-server.service") in calls


def test_bootstrap_source_does_not_import_project_or_python311_only_tomllib() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    assert "tomllib" not in source
    assert "plasma_" not in "\n".join(
        line for line in source.splitlines() if line.startswith("import ") or line.startswith("from ")
    )
    assert "--plasma-python" in source
    assert "release >= 3.11" in source
    assert "releaselevel" in source


@pytest.mark.parametrize("site_count", [1, 2, 4, 8])
def test_rendered_config_matches_declared_site_count(tmp_path: Path, site_count: int) -> None:
    # The Python 3.10 installer-only CI job runs without the Plasma package;
    # the full suite (Python >= 3.11) validates with the real config loader.
    try:
        from plasma_core.config import load_config
    except ImportError as exc:  # Python 3.10 bootstrap job: no Plasma package
        pytest.skip(f"Plasma config loader unavailable: {exc}")

    config_path = tmp_path / "ppu.yaml"
    config_path.write_text(
        installer.render_ppu_config(
            ppu_id="z2-dev-01",
            facility_id="lab",
            display_name="Plasma Z2 PS",
            state_root=tmp_path / "state",
            log_root=tmp_path / "log",
            site_count=site_count,
        ),
        encoding="utf-8",
    )
    config = load_config(config_path)
    config.validate()
    assert [site.id for site in config.sites] == list(range(1, site_count + 1))
    assert config.site_count == site_count
    assert config.server.max_supported_sites == installer.MAX_SUPPORTED_SITES
    assert config.server.max_concurrent_jobs == site_count
    assert all(site.enabled is False for site in config.sites)
    assert {site.interface for site in config.sites} == {"mock"}
    # No product default ICPN: the exact target is an explicit operator choice.
    assert {site.target for site in config.sites} == {None}
    assert "STM32" not in (tmp_path / "ppu.yaml").read_text()


def test_install_renders_complete_stage_c_on_fresh_and_repeat_install(tmp_path):
    paths = _install_paths(tmp_path)
    runtime = installer.PythonRuntime(path=Path("/opt/plasma/python/9.8.7/bin/python3"),
                                      version="9.8.7", architecture="armv7l")
    first = installer.render_stage_c_refresh(paths=paths, python_runtime=runtime)
    assert {p.name for p, _, _ in first} == {
        "plasma-site-worker.service", "plasma-package@.service",
        "plasma-package-control.service", "ppu-package-actions.json",
        "50-package-actions.conf", "plasma-package.conf"}
    for path, content, _ in first:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    assert first == installer.render_stage_c_refresh(paths=paths, python_runtime=runtime)
    for path, content, _ in first:
        if path.name.endswith(".service") or path.name.endswith(".json"):
            assert str(runtime.path) in content


def _install_paths(tmp_path: Path):
    return installer.InstallPaths(
        product_root=tmp_path / "opt" / "plasma",
        config_root=tmp_path / "etc" / "plasma",
        state_root=tmp_path / "var" / "lib" / "plasma",
        log_root=tmp_path / "var" / "log" / "plasma",
        systemd_root=tmp_path / "etc" / "systemd" / "system",
    )


def _run_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, paths,
                 site_count: int = installer.MAX_SUPPORTED_SITES, **kwargs) -> list[tuple[str, ...]]:
    artifact = tmp_path / "plasma-ppu-0.1.0-linux-armv7l.tar.gz"
    if not artifact.exists():
        artifact = _fake_release(tmp_path)
    verified = installer.verify_release(artifact, extract_to=tmp_path / f"verified-{len(list(tmp_path.glob('verified*')))}")
    monkeypatch.setattr(installer, "_chown_tree", lambda *args: None)
    monkeypatch.setattr(installer.os, "chown", lambda *args: None)
    monkeypatch.setattr(installer.pwd, "getpwnam", lambda name: types.SimpleNamespace(pw_uid=1001, pw_gid=1001))
    monkeypatch.setattr(installer.grp, "getgrnam", lambda name: types.SimpleNamespace(gr_gid=1001))
    calls: list[tuple[str, ...]] = []
    installer.install_release(
        verified,
        python_runtime=installer.PythonRuntime(
            paths.product_root / "python" / "3.12.13" / "bin" / "python3", "3.12.13", "armv7l"
        ),
        gateway_host="192.168.2.99",
        paths=paths,
        ppu_id="z2-dev-01",
        facility_id="lab",
        display_name="Plasma Z2 PS",
        site_count=site_count,
        systemctl=lambda *args: calls.append(args),
        health_check=lambda host: {"gateway": "alive", "execution": "ready"},
        ensure_service_account=lambda: None,
        **kwargs,
    )
    return calls


def test_upgrade_restarts_running_services_and_migrates_legacy_empty_sites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _install_paths(tmp_path)
    previous = paths.releases_root / "0.0.9-previous"
    previous.mkdir(parents=True)
    paths.current.symlink_to(previous)
    paths.config_root.mkdir(parents=True)
    legacy = installer.render_ppu_config(
        ppu_id="kept-id", facility_id="lab", display_name="Kept",
        state_root=paths.state_root, log_root=paths.log_root,
    ).replace(installer.render_default_sites(), "sites: []\n")
    assert "sites: []\n" in legacy
    (paths.config_root / "ppu.yaml").write_text(legacy, encoding="utf-8")

    calls = _run_install(tmp_path, monkeypatch, paths)

    # DPS-03 R3: an upgrade enables without --now, so the one restart starts the pair once;
    # DPS-04 P2: in one call without the implicit reload.
    enable = calls.index(("enable", "--no-reload", "plasma-server.service", "plasma-web.service"))
    assert calls[enable + 1] == ("restart", "plasma-server.service", "plasma-web.service")
    assert [call for call in calls if call[0] == "enable"] == [calls[enable]]
    migrated = (paths.config_root / "ppu.yaml").read_text(encoding="utf-8")
    assert "sites: []" not in migrated
    assert 'id: "kept-id"' in migrated  # identity preserved, not re-rendered
    evidence = json.loads((paths.install_root / "last-install.json").read_text(encoding="utf-8"))
    assert evidence["site_desired_state"]["empty_sites_migrated_to_defaults"] is True


def _config_loader():
    # The Python 3.10 installer-only CI job has no Plasma package; the byte
    # checks still run there and the full suite also parses the config.
    try:
        from plasma_core.config import load_config
    except ImportError:
        return None
    return load_config


def _operator_config(paths, max_concurrent_jobs: int) -> str:
    """An installed ppu.yaml after an operator raised the concurrency limit
    and the Gateway enabled two Sites (the WP-07 Z2 shape)."""
    rendered = installer.render_ppu_config(
        ppu_id="z2-hil", facility_id="lab", display_name="Z2 HIL",
        state_root=paths.state_root, log_root=paths.log_root,
    )
    assert rendered.count("  max_concurrent_jobs: 8\n") == 1
    return (rendered
            .replace("  max_concurrent_jobs: 8\n", f"  max_concurrent_jobs: {max_concurrent_jobs}\n")
            .replace('  - {id: 1, enabled: false, interface: "mock"}',
                     "  - {id: 1, enabled: true, interface: openocd, target: STM32F103C8T6}")
            .replace('  - {id: 2, enabled: false, interface: "mock"}',
                     "  - {id: 2, enabled: true, interface: openocd, target: STM32F103C8T6}"))


@pytest.mark.parametrize("max_concurrent_jobs", [1, 2, 4, 8])
def test_upgrade_preserves_the_operator_concurrency_limit_byte_for_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, max_concurrent_jobs: int
) -> None:
    # WP-07: an upgrade / reinstall (Bootstrap Full-Copy calls this same
    # install_release) must never reset max_concurrent_jobs to the fresh default.
    paths = _install_paths(tmp_path)
    previous = paths.releases_root / "0.0.9-previous"
    previous.mkdir(parents=True)
    paths.current.symlink_to(previous)
    paths.config_root.mkdir(parents=True)
    operator = _operator_config(paths, max_concurrent_jobs)
    (paths.config_root / "ppu.yaml").write_text(operator, encoding="utf-8")

    _run_install(tmp_path, monkeypatch, paths)

    assert (paths.config_root / "ppu.yaml").read_text(encoding="utf-8") == operator
    load_config = _config_loader()
    if load_config is not None:
        loaded = load_config(paths.config_root / "ppu.yaml")
        assert loaded.server.max_concurrent_jobs == max_concurrent_jobs
    evidence = json.loads((paths.install_root / "last-install.json").read_text(encoding="utf-8"))
    assert evidence["site_desired_state"]["empty_sites_migrated_to_defaults"] is False


def test_legacy_empty_sites_migration_keeps_the_concurrency_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _install_paths(tmp_path)
    previous = paths.releases_root / "0.0.9-previous"
    previous.mkdir(parents=True)
    paths.current.symlink_to(previous)
    paths.config_root.mkdir(parents=True)
    legacy = installer.render_ppu_config(
        ppu_id="kept-id", facility_id="lab", display_name="Kept",
        state_root=paths.state_root, log_root=paths.log_root,
    ).replace(installer.render_default_sites(), "sites: []\n").replace(
        "  max_concurrent_jobs: 8\n", "  max_concurrent_jobs: 2\n")
    (paths.config_root / "ppu.yaml").write_text(legacy, encoding="utf-8")

    _run_install(tmp_path, monkeypatch, paths)

    migrated = (paths.config_root / "ppu.yaml").read_text(encoding="utf-8")
    assert "sites: []" not in migrated
    assert migrated.count("max_concurrent_jobs") == 1
    assert "  max_concurrent_jobs: 2\n" in migrated


@pytest.mark.parametrize("site_count", [1, 2, 4, 8])
def test_fresh_install_writes_site_count_as_concurrency_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site_count: int
) -> None:
    # The canonical PPU YAML records its own topology. Disabled Sites are
    # not a reason to override its declared Job-concurrency ceiling.
    paths = _install_paths(tmp_path)
    _run_install(tmp_path, monkeypatch, paths, site_count=site_count)
    text = (paths.config_root / "ppu.yaml").read_text(encoding="utf-8")
    assert text.count("max_concurrent_jobs") == 1
    assert f"  max_concurrent_jobs: {site_count}\n" in text
    assert text.count("enabled: false") == site_count
    load_config = _config_loader()
    if load_config is not None:
        config = load_config(paths.config_root / "ppu.yaml")
        assert config.site_count == site_count
        assert config.server.max_concurrent_jobs == site_count
        assert not any(site.enabled for site in config.sites)


@pytest.mark.parametrize("site_count", [0, 9, True, 2.5, "2"])
def test_invalid_fresh_site_count_rejected_before_config_generation(tmp_path, site_count) -> None:
    with pytest.raises(installer.Z2InstallerError, match="site_count"):
        installer.render_ppu_config(
            ppu_id="z2-dev-01", facility_id="lab", display_name="Z2",
            state_root=tmp_path / "state", log_root=tmp_path / "log",
            site_count=site_count,
        )


def test_full_copy_activates_through_the_preserving_installer() -> None:
    # Bootstrap Full-Copy loads ppu-z2-installer.py and calls its
    # install_release without overriding the config writer, so the
    # preservation above is the only ppu.yaml path of a Runtime deployment.
    source = (ROOT / "ps/bootstrap/ppu-bootstrap-deployment.py").read_text(encoding="utf-8")
    assert 'with_name("ppu-z2-installer.py")' in source
    assert source.count("self.installer.install_release(") == 1
    assert "config_writer" not in source
    assert '"config": capture(self.paths.config_root' in source  # durable rollback only
    assert '"ppu.yaml"' in source
    assert "config_writer=" not in source
    assert "site_count=request.site_count" in source
    cli = (ROOT / "utilities" / "plasmactl" / "backends" / "plasmactl-z2-ps").read_text(encoding="utf-8")
    assert '--site-count "$site_count"' in cli
    assert '[[ "$site_count" =~ ^[1-8]$ ]]' in cli


def test_fresh_install_does_not_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _run_install(tmp_path, monkeypatch, _install_paths(tmp_path))
    assert ("enable", "--no-reload", "--now", "plasma-server.service", "plasma-web.service") in calls
    assert calls.index(("daemon-reload",)) < calls.index(
        ("enable", "--no-reload", "--now", "plasma-server.service", "plasma-web.service"))
    assert ("is-active", "--quiet", "plasma-site-worker.service") in calls
    assert ("is-active", "--quiet", "plasma-package-control.service") in calls
    assert not [call for call in calls if call[0] == "restart"]


def test_identical_unit_file_is_not_rewritten_and_a_change_is(tmp_path: Path) -> None:
    """DPS-04 P2: an identical rewrite would mark the unit NeedDaemonReload."""
    unit = tmp_path / "plasma-web.service"
    installer._write_unit_text(unit, "[Unit]\n")
    inode = unit.stat().st_ino
    installer._write_unit_text(unit, "[Unit]\n")
    assert unit.stat().st_ino == inode
    installer._write_unit_text(unit, "[Unit]\n", 0o640)
    assert unit.stat().st_ino != inode and (unit.stat().st_mode & 0o777) == 0o640
    inode = unit.stat().st_ino
    installer._write_unit_text(unit, "[Unit]\nDescription=changed\n", 0o640)
    assert unit.stat().st_ino != inode and unit.read_text() == "[Unit]\nDescription=changed\n"


@pytest.mark.parametrize(
    "content",
    [
        "sites:\n  - {id: 2, enabled: true, interface: openocd, target: STM32F103C8T6}\n",
        "sites: []\nsites: []\n",
        "  sites: []\n",
        "sites: [] # operator\n",
    ],
)
def test_empty_sites_migration_only_touches_the_exact_legacy_line(content: str) -> None:
    assert installer.migrate_empty_sites(content.encode()) is None


def test_empty_sites_migration_replaces_exact_legacy_line() -> None:
    migrated = installer.migrate_empty_sites(b"ppu:\n  id: a\n\nsites: []\n")
    assert migrated is not None
    assert migrated.startswith("ppu:\n  id: a\n\nsites:\n  - {id: 1, enabled: false")
    assert migrated.count("enabled: false") == 8


def test_admission_socket_repair_is_idempotent_and_rejects_non_socket(tmp_path, monkeypatch):
    import socket
    from types import SimpleNamespace
    path = tmp_path / "controller-admission.sock"
    assert installer._repair_admission_socket_dac(path, 1234) is False
    path.touch()
    with pytest.raises(installer.Z2InstallerError, match="trusted root-owned socket"):
        installer._repair_admission_socket_dac(path, 1234)
    path.unlink()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        path.chmod(0o600)
        original = Path.lstat
        def fake_lstat(p):
            actual = original(p)
            return SimpleNamespace(st_mode=actual.st_mode, st_uid=0, st_gid=1234)
        monkeypatch.setattr(Path, "lstat", fake_lstat)
        calls = []
        monkeypatch.setattr(installer.os, "chown", lambda *a, **kw: calls.append((a, kw)))
        assert installer._repair_admission_socket_dac(path, 1234) is True
        assert path.stat().st_mode & 0o777 == 0o660
        assert installer._repair_admission_socket_dac(path, 1234) is False
        assert len(calls) == 1


@pytest.mark.parametrize("state", ["VERIFIED", "UNAVAILABLE", "UNSUPPORTED", None])
def test_install_resource_readiness_distinguishes_missing_resolver_from_no_active_set(state):
    from types import SimpleNamespace
    from contextlib import nullcontext
    class Response:
        status = 200
        def read(self, limit=None):  # 32 open Receipts, as on a PPU after many faults (#1996)
            return json.dumps({"terminal_evidence": ["r" * 5600] * 32,
                               "ppu": {"active_resources": {"state": state}}}).encode()[:limit]
    def open_status(url, timeout):
        assert url == "http://192.168.2.99:18080/api/status"
        return nullcontext(Response())
    opener = SimpleNamespace(open=open_status)
    if state in ("VERIFIED", "UNAVAILABLE"):
        result = installer._resource_readiness("192.168.2.99", opener)
        assert result == {"resolver": "WIRED", "resources": state,
                          "programming_qualification": "NOT_RUN"}
    else:
        with pytest.raises(installer.Z2InstallerError, match="INSTALL_RESOURCE_RESOLVER_NOT_WIRED"):
            installer._resource_readiness("192.168.2.99", opener)


def test_reuse_requires_exact_verified_payload_not_only_source_sha(tmp_path: Path) -> None:
    first = installer.verify_release(_fake_release(tmp_path / "first"),
                                     extract_to=tmp_path / "first-x")
    target = tmp_path / "installed" / first.release_id
    target.parent.mkdir()
    installer._copy_release(first, target)
    sums = target / "SHA256SUMS"
    original = sums.read_bytes()
    original_inode = sums.stat().st_ino
    installer._copy_release(first, target)
    assert sums.read_bytes() == original
    assert sums.stat().st_ino == original_inode

    # Same version/SHA, self-consistent but different payload. Neither the
    # installed release nor its checksums may be rewritten by reuse.
    second = installer.verify_release(_fake_release(tmp_path / "second", legacy_catalog_data=True),
                                      extract_to=tmp_path / "second-x")
    assert second.release_id == first.release_id
    with pytest.raises(installer.Z2InstallerError, match="checksum manifest differs"):
        installer._copy_release(second, target)
    assert sums.read_bytes() == original
    assert sums.stat().st_ino == original_inode
    assert not (target / "runtime" / "data").exists()


def _installed(tmp_path: Path):
    verified = installer.verify_release(_fake_release(tmp_path / "source"),
                                        extract_to=tmp_path / "source-x")
    target = tmp_path / "installed" / verified.release_id
    target.parent.mkdir()
    assert installer._copy_release(verified, target) == {"action": "installed"}
    assert installer._copy_release(verified, target) == {"action": "reused"}
    return verified, target


def _damage(target: Path, kind: str, tmp_path: Path) -> None:
    app = target / "runtime" / "ppu" / "ppu.pyz"
    if kind == "corrupt":
        app.chmod(0o644)
        app.write_bytes(b"corrupt installed payload")
    elif kind == "missing":
        app.unlink()
    elif kind == "extra":
        (target / "runtime" / "planted.py").write_text("x", encoding="utf-8")
    elif kind == "symlink":
        external = tmp_path / "same-bytes.pyz"
        external.write_bytes(app.read_bytes())
        app.unlink()
        app.symlink_to(external)
    elif kind == "sums":
        (target / "SHA256SUMS").chmod(0o644)
        (target / "SHA256SUMS").write_text("garbage\n", encoding="utf-8")


@pytest.mark.parametrize("kind", ["corrupt", "missing", "extra", "symlink", "sums"])
def test_same_release_repair_rebuilds_damaged_tree_and_preserves_evidence(tmp_path: Path, kind) -> None:
    """DEP-B B06-04: Update repairs a damaged same-ID release from the verified
    input; the damaged tree is kept aside as evidence, never overwritten."""
    verified, target = _installed(tmp_path)
    _damage(target, kind, tmp_path)
    result = installer._copy_release(verified, target)
    assert result["action"] == "repaired"
    preserved = Path(result["preserved_damaged_tree"])
    assert preserved.parent == target.parent and preserved.name.startswith(target.name + ".damaged-")
    assert preserved.is_dir() and not target.with_name(target.name + ".staging").exists()
    installer._verify_internal_hashes(target)
    assert (target / "SHA256SUMS").read_bytes() == (verified.root / "SHA256SUMS").read_bytes()
    assert installer._copy_release(verified, target) == {"action": "reused"}


def test_same_release_repair_of_the_running_release_is_deferred_until_activation(tmp_path: Path) -> None:
    verified, target = _installed(tmp_path)
    _damage(target, "corrupt", tmp_path)
    before = sorted(p.name for p in target.parent.iterdir())
    result = installer._copy_release(verified, target, in_use=True)
    assert result["action"] == "repair_deferred" and "internal SHA-256 mismatch" in result["damage"]
    assert sorted(p.name for p in target.parent.iterdir()) == before
    assert (target / "runtime" / "ppu" / "ppu.pyz").read_bytes() == b"corrupt installed payload"


def test_repair_never_replaces_a_non_directory_release_target(tmp_path: Path) -> None:
    verified, target = _installed(tmp_path)
    moved = tmp_path / "elsewhere"
    target.rename(moved)
    target.symlink_to(moved, target_is_directory=True)
    with pytest.raises(installer.Z2InstallerError, match="not a regular directory"):
        installer._copy_release(verified, target)
    assert target.is_symlink()


def test_release_proof_reuse_is_bound_to_input_and_live_file_state(tmp_path, monkeypatch):
    verified = installer.verify_release(_fake_release(tmp_path), extract_to=tmp_path / "verified")
    target = tmp_path / "installed"
    installer._copy_release(verified, target)
    real = installer._verify_internal_hashes
    calls = []
    def verify(path):
        calls.append(path)
        return real(path)
    monkeypatch.setattr(installer, "_verify_internal_hashes", verify)
    proofs = {}
    assert installer._copy_release(verified, target, proofs=proofs)["action"] == "reused"
    assert installer._copy_release(verified, target, proofs=proofs)["action"] == "reused"
    assert calls == [target]
    payload = target / "runtime/ppu/ppu.pyz"
    payload.chmod(0o644)
    payload.write_bytes(b"corrupted")
    assert installer._copy_release(verified, target, proofs=proofs, in_use=True)["action"] == "repair_deferred"
    assert calls == [target, target]
    # A new transaction cannot inherit the old proof.
    assert installer._copy_release(verified, target, proofs={}, in_use=True)["action"] == "repair_deferred"
    assert calls == [target, target, target]


@pytest.mark.parametrize("change", [None, "engine", "control_plane", "invocation", "python", "unit", "unhealthy", "worker_unit"])
def test_same_release_selectively_restarts_only_dependent_services(tmp_path, monkeypatch, change):
    paths = _install_paths(tmp_path)
    ids = {u: "a" * 32 for u in (*installer.STAGE_C_SERVICES, "plasma-server.service",
           "plasma-web.service", installer.RUNTIME_ACTIVATION_SERVICE)}
    monkeypatch.setattr(installer, "_service_invocations", lambda units: dict(ids))
    _run_install(tmp_path, monkeypatch, paths)
    if change == "invocation":
        ids["plasma-site-worker.service"] = "b" * 32
    elif change == "unhealthy":
        ids.pop("plasma-web.service")
    elif change in {"unit", "worker_unit"}:
        unit = paths.systemd_root / ("plasma-web.service" if change == "unit" else "plasma-site-worker.service")
        unit.write_text(unit.read_text() + "# changed locally\n")
    calls = _run_install(tmp_path, monkeypatch, paths, activation_inputs={
        "control_plane_changed": change == "control_plane", "engine_changed": change == "engine",
        "python_action": "installed" if change == "python" else "reused"})
    restarts = [call[1:] for call in calls if call[0] == "restart"]
    if change is None:
        assert restarts == []
        assert not any(call[0] in {"enable", "daemon-reload"} for call in calls)
    elif change in {"engine", "invocation", "worker_unit"}:
        assert restarts == [("plasma-site-worker.service",)]
    elif change in {"unhealthy", "unit"}:
        assert restarts == [("plasma-web.service",)]
    else:
        assert restarts == [(u,) for u in installer.STAGE_C_SERVICES] + [
            ("plasma-server.service", "plasma-web.service")]
    evidence = json.loads((paths.install_root / "last-install.json").read_text())
    assert set(evidence["activation"]["restarted"]) == {u for call in restarts for u in call} | (
        {installer.RUNTIME_ACTIVATION_SERVICE} if change in {"control_plane", "python", "unit", "unhealthy"} else set())


def test_config_write_failure_is_rolled_back_with_units_and_previous_release(tmp_path, monkeypatch):
    paths = _install_paths(tmp_path)
    _run_install(tmp_path, monkeypatch, paths)
    config = paths.config_root / "ppu.yaml"
    originals = {p: p.read_bytes() for p in [config, *paths.systemd_root.glob("*.service")]}
    real = installer._write_text_atomic
    def failing(path, content, mode=0o644):
        if path == config:
            real(path, "partially written\n", mode)
            raise OSError("synthetic config writer failure")
        real(path, content, mode)
    monkeypatch.setattr(installer, "_write_text_atomic", failing)
    # Force a config write through the existing empty-Sites writer.
    config.write_text(config.read_text().replace(installer.render_default_sites(), "sites: []\n"))
    originals[config] = config.read_bytes()
    with pytest.raises(installer.Z2InstallerError, match="previous configuration/release was restored"):
        _run_install(tmp_path, monkeypatch, paths)
    assert all(p.read_bytes() == contents for p, contents in originals.items())


def test_fresh_activation_reports_started_services_instead_of_reuse(tmp_path, monkeypatch):
    paths = _install_paths(tmp_path)
    _run_install(tmp_path, monkeypatch, paths)
    evidence = json.loads((paths.install_root / "last-install.json").read_text())
    assert evidence["activation"]["reused"] == []
    assert evidence["activation"]["restarted"] == []
    assert set(evidence["activation"]["started"]) == {
        *installer.STAGE_C_SERVICES, "plasma-server.service", "plasma-web.service",
        installer.RUNTIME_ACTIVATION_SERVICE}


class _ColdStartGateway:
    """Fake Gateway on a fake clock: connection refused until ``ready_at_s``."""

    def __init__(self, ready_at_s: float) -> None:
        self.now = 0.0
        self.ready_at_s = ready_at_s

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def open(self, url: str, timeout: float):
        import io
        import urllib.error

        if self.now < self.ready_at_s:
            raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        payload = ({"ok": True, "gateway": "alive", "execution": "ready"} if url.endswith("/api/health/ready")
                   else {"ppu": {"active_resources": {"state": "VERIFIED"}}})
        response = io.BytesIO(json.dumps(payload).encode("utf-8"))
        response.status = 200
        return response


def _cold_start(monkeypatch: pytest.MonkeyPatch, ready_at_s: float) -> _ColdStartGateway:
    gateway = _ColdStartGateway(ready_at_s)
    monkeypatch.setattr(installer.time, "monotonic", gateway.monotonic)
    monkeypatch.setattr(installer.time, "sleep", gateway.sleep)
    monkeypatch.setattr(installer.urllib.request, "build_opener", lambda *handlers: gateway)
    return gateway


# DPS-02 D4: physical Z2 Gateway cold start after activation measured 26.2-36.2 s
# (ppu.pyz, no bytecode cache); the 30 s probe rolled back a healthy release.
@pytest.mark.parametrize("ready_at_s", [32.6, 36.2, 60.0])
def test_dps02_activation_readiness_waits_for_measured_z2_gateway_cold_start(
    monkeypatch: pytest.MonkeyPatch, ready_at_s: float,
) -> None:
    _cold_start(monkeypatch, ready_at_s)
    ready = installer._health_ready("192.168.2.99")
    assert ready["execution"] == "ready"
    assert ready["installation_resources"]["resolver"] == "WIRED"


def test_dps02_activation_readiness_stays_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = _cold_start(monkeypatch, ready_at_s=float("inf"))
    with pytest.raises(installer.Z2InstallerError, match="readiness deadline exceeded"):
        installer._health_ready("192.168.2.99")
    assert installer.GATEWAY_READINESS_DEADLINE_S <= gateway.now < installer.GATEWAY_READINESS_DEADLINE_S + 3
    # Well inside the Bootstrap BOOTING timeout, so a failed activation still ends in RECOVERY.
    assert installer.GATEWAY_READINESS_DEADLINE_S < 180.0


def test_dps02_kit_verify_readiness_uses_the_same_bound() -> None:
    backend = (ROOT / "utilities" / "plasmactl" / "backends" / "plasmactl-z2-ps").read_text(encoding="utf-8")
    assert f"deadline = time.monotonic() + {installer.GATEWAY_READINESS_DEADLINE_S}\n" in backend


@pytest.mark.parametrize("use", ["exe", "cwd", "maps", "unknown", None])
def test_p2_python_replacement_requires_all_consumers_to_exit(tmp_path, monkeypatch, use):
    import os
    from types import SimpleNamespace
    root = tmp_path / "product/python/3.12.13"
    root.mkdir(parents=True)
    proc = tmp_path / "proc"
    process = proc / "123"
    process.mkdir(parents=True)
    (process / "exe").symlink_to(root / "bin/python3" if use == "exe" else "/usr/bin/python3")
    (process / "cwd").symlink_to(root if use == "cwd" else tmp_path)
    (process / "maps").write_text(str(root / "lib/libpython.so") if use == "maps" else "")
    old_path, old_readlink = Path, os.readlink
    monkeypatch.setattr(installer, "Path", lambda value: proc if value == "/proc" else old_path(value))
    def readlink(value, *args, **kwargs):
        if use == "unknown" and old_path(value) == process / "exe":
            raise PermissionError("unobservable")
        return old_readlink(value, *args, **kwargs)
    monkeypatch.setattr(installer.os, "readlink", readlink)
    monkeypatch.setattr(installer.subprocess, "run", lambda *args, **kwargs:
        SimpleNamespace(returncode=0, stdout="plasma-package@job123.service loaded active running\n"))
    stopped = []
    monkeypatch.setattr(installer, "_systemctl", lambda *args: stopped.append(args))
    paths = SimpleNamespace(product_root=tmp_path / "product")
    if use:
        with pytest.raises(installer.Z2InstallerError, match="PYTHON_(TREE_IN_USE|CONSUMER_STATE_UNKNOWN)"):
            installer.stop_python_consumers(paths)
    else:
        installer.stop_python_consumers(paths)
    assert stopped[0][0:2] == ("stop", "plasma-package@job123.service")
    assert "plasma-bootstrap.service" not in stopped[0]


def test_p2_installer_has_no_standalone_activation_entry(monkeypatch):
    called = []
    monkeypatch.setattr(installer, "install_release", lambda *args, **kwargs: called.append(True))
    with pytest.raises(SystemExit) as error:
        installer.main(["install", "--release-artifact", "/untrusted"])
    assert error.value.code == 2 and called == []
