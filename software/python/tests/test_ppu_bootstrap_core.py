from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from .ppu_owner_authorization_fixture import admit_body
from .ppu_control_plane_fixture import control_plane_or_script, staged_control_plane
from . import ppu_operation_state

ROOT = Path(__file__).resolve().parents[3]


def _load(name: str, file_name: str):
    path = control_plane_or_script(file_name)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bootstrap = _load("ppu_bootstrap_core", "ppu-bootstrap.py")
service = _load("ppu_bootstrap_service_core", "ppu-bootstrap-service.py")
installer = _load("ppu_bootstrap_installer_core", "ppu-bootstrap-installer.py")


def _machine_id(tmp_path: Path) -> Path:
    path = tmp_path / "machine-id"
    path.write_text("0123456789abcdef0123456789abcdef\n", encoding="utf-8")
    return path


def test_factory_bootstrap_is_independent_when_runtime_is_absent(tmp_path: Path):
    paths = bootstrap.BootstrapPaths(
        product_root=tmp_path / "opt" / "plasma",
        state_root=tmp_path / "state",
        machine_id_path=_machine_id(tmp_path),
    )
    status = bootstrap.status_document(paths)
    assert status["bootstrap"]["state"] == "bootstrap_ready"
    assert status["runtime"]["state"] == "runtime_absent"
    assert status["capabilities"]["fpga_update"] is False
    assert status["identity"]["device_id"].startswith("ppu-device-")


def test_runtime_inspection_accepts_only_canonical_managed_release(tmp_path: Path):
    product = tmp_path / "opt" / "plasma"
    release_id = "0.3.2-" + "a" * 12
    release = product / "releases" / release_id
    release.mkdir(parents=True)
    (release / "release.json").write_text(json.dumps({
        "role": "ppu", "target": "linux-armv7l", "product_version": "0.3.2", "git_sha": "a" * 40,
    }), encoding="utf-8")
    product.mkdir(parents=True, exist_ok=True)
    (product / "current").symlink_to(release)
    paths = bootstrap.BootstrapPaths(product, tmp_path / "state", _machine_id(tmp_path))
    runtime = bootstrap.inspect_runtime(paths)
    assert runtime.state == "runtime_active"
    assert runtime.release_id == release_id


def test_p2a1_control_token_migrates_once_to_controller_generation_1(tmp_path: Path):
    controller = service._controller_module()
    state = tmp_path / "state"
    state.mkdir()
    legacy = state / "control-token"
    legacy.write_text("x" * 40 + "\n", encoding="utf-8")
    legacy.chmod(0o644)
    store = controller.ControllerStore(state)
    with pytest.raises(controller.ControllerError) as broad:
        store.migrate_legacy_token()
    assert broad.value.code == "CONTROLLER_STATE_INVALID" and legacy.exists()
    legacy.chmod(0o600)
    assert store.migrate_legacy_token() is True
    record = store.controller()
    assert (record["generation"], record["mode"], record["credential"]) == (1, "NORMAL", "x" * 40)
    assert not legacy.exists() and store.ledger()["high_water"] == 1
    assert store.path("controller").stat().st_mode & 0o777 == 0o600
    # A leftover legacy file after a crash never overrides the committed record.
    legacy.write_text("y" * 40 + "\n", encoding="utf-8")
    legacy.chmod(0o600)
    assert store.migrate_legacy_token() is False
    assert store.controller()["credential"] == "x" * 40 and not legacy.exists()


def test_chunked_upload_commits_only_after_full_sha256_match(tmp_path: Path):
    paths = service.ServicePaths(
        product_root=tmp_path / "product",
        state_root=tmp_path / "state",
        machine_id_path=_machine_id(tmp_path),
        bootstrap_script=staged_control_plane() / "ppu-bootstrap.py",
        kit_tool=staged_control_plane() / "ppu-bootstrap-kit.py",
    )
    payload = b"plasma-z2-kit"
    digest = hashlib.sha256(payload).hexdigest()
    created = service.create_upload(paths, size=len(payload), sha256=digest)
    upload_id = created["upload_id"]
    import base64
    service.append_chunk(
        paths,
        upload_id,
        offset=0,
        data_base64=base64.b64encode(payload).decode("ascii"),
        sha256=digest,
    )
    committed = service.commit_upload(paths, upload_id)
    assert committed["state"] == "committed"
    artifact = Path(committed["artifact"])
    assert artifact.read_bytes() == payload
    assert artifact.stat().st_mode & 0o777 == 0o400


def test_exact_replay_of_last_chunk_is_idempotent_and_anything_else_is_refused(tmp_path: Path):
    """OWN-5: a resend after a lost response returns the same receipt, no write."""
    paths = service.ServicePaths(product_root=tmp_path / "product", state_root=tmp_path / "state")
    first, second = b"plasma-", b"z2-kit"
    payload = first + second
    upload_id = service.create_upload(
        paths, size=len(payload), sha256=hashlib.sha256(payload).hexdigest())["upload_id"]
    partial = paths.uploads_root / f"{upload_id}.part"
    meta_path = paths.uploads_root / f"{upload_id}.json"

    def chunk(offset: int, data: bytes) -> dict:
        return service.append_chunk(paths, upload_id, offset=offset,
                                    data_base64=base64.b64encode(data).decode("ascii"),
                                    sha256=hashlib.sha256(data).hexdigest())

    accepted = chunk(0, first)
    assert (accepted["received_bytes"], accepted["last_chunk_offset"]) == (len(first), 0)
    assert accepted["last_chunk_sha256"] == hashlib.sha256(first).hexdigest()
    before = (partial.read_bytes(), meta_path.read_bytes(), partial.stat().st_mtime_ns)
    assert chunk(0, first) == {**accepted, "replayed": True}  # exact replay
    assert (partial.read_bytes(), meta_path.read_bytes(), partial.stat().st_mtime_ns) == before
    for offset, data in ((0, b"PLASMA-"), (0, first[:-1]), (1, first[1:]), (len(first) + 1, second)):
        with pytest.raises(service.BootstrapServiceError, match="chunk offset must equal"):
            chunk(offset, data)
    with pytest.raises(service.BootstrapServiceError, match="chunk offset must equal"):
        service.append_chunk(paths, upload_id, offset=0, data_base64=base64.b64encode(first).decode(),
                             sha256=hashlib.sha256(b"other").hexdigest())
    assert (partial.read_bytes(), meta_path.read_bytes()) == before[:2]
    assert chunk(len(first), second)["received_bytes"] == len(payload)  # next offset still works
    assert chunk(len(first), second)["received_bytes"] == len(payload)  # and replays
    with pytest.raises(service.BootstrapServiceError, match="chunk offset must equal"):
        chunk(0, first)  # only the LAST accepted chunk is replayable
    assert service.commit_upload(paths, upload_id)["state"] == "committed"
    assert Path(service._upload_paths(paths, upload_id).committed).read_bytes() == payload
    with pytest.raises(service.BootstrapServiceError, match="not accepting chunks"):
        chunk(len(first), second)  # never after commit


def test_interrupted_bootstrap_api_transaction_fails_closed(tmp_path: Path):
    paths = service.ServicePaths(state_root=tmp_path / "state")
    paths.state_root.mkdir(parents=True)
    record = {
        "schema_version": 1,
        "transaction_id": "tx",
        "state": "running",
        "upload_id": "a" * 32,
        "started_at_epoch_s": 1.0,
        "updated_at_epoch_s": 2.0,
        "error_code": None,
        "error": None,
        "result": None,
    }
    paths.deployment_record.write_text(json.dumps(record), encoding="utf-8")
    paths.deployment_record.chmod(0o600)
    recovered = service._recover_interrupted_api_deployment(paths)
    assert recovered["state"] == "recovery_required"
    assert recovered["error_code"] == "interrupted_service_restart"


def test_factory_installer_requires_complete_bootstrap_bundle(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "ppu-bootstrap.py").write_text("pass\n", encoding="utf-8")
    with pytest.raises(installer.BootstrapInstallError, match="missing required script"):
        installer.install_bootstrap(
            source_root=source,
            host="192.168.2.99",
            port=18081,
            python_executable="/usr/bin/python3",
            paths=installer.InstallPaths(tmp_path / "install", tmp_path / "state", tmp_path / "unit"),
        )



def _installed_factory_service(tmp_path: Path):
    """Exercise the installed factory copy, not the repository source service."""
    install_root = tmp_path / "factory" / "opt" / "plasma" / "bootstrap"
    state_root = tmp_path / "factory" / "var" / "lib" / "plasma-bootstrap"
    unit = tmp_path / "factory" / "etc" / "systemd" / "system" / "plasma-bootstrap.service"
    result = installer.install_bootstrap(
        source_root=staged_control_plane(), host="127.0.0.1", port=18081,
        python_executable=sys.executable,
        paths=installer.InstallPaths(install_root, state_root, unit),
        enable_now=False,
    )
    assert result["result"] == "PASS" and result["enabled_now"] is False
    assert result["runtime_installed"] is False and result["fpga_update"] is False
    assert unit.is_file()
    assert state_root.stat().st_mode & 0o777 == 0o700
    for filename in installer.REQUIRED_SCRIPTS:
        destination = install_root / filename
        assert destination.is_file(), filename
        assert destination.read_bytes() == (control_plane_or_script(filename)).read_bytes()
    assert "ppu_unified_deployment.py" in installer.REQUIRED_SCRIPTS
    assert not (tmp_path / "factory" / "opt" / "plasma" / "current").exists()
    assert not (tmp_path / "factory" / "etc" / "plasma" / "ppu-package-target.json").exists()

    spec = importlib.util.spec_from_file_location(
        "ppu_factory_install_service", install_root / "ppu-bootstrap-service.py"
    )
    assert spec is not None and spec.loader is not None
    installed_service = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = installed_service
    spec.loader.exec_module(installed_service)
    return installed_service, state_root, install_root


def test_factory_installs_exact_opf_runtime_sources(tmp_path: Path):
    _service, _state, install_root = _installed_factory_service(tmp_path)
    # Bootstrap's smoke test runs under Python 3.10/3.12 without Runtime
    # dependencies. The Plasma Runtime itself requires Python >=3.11 and
    # PyYAML; import/behavior coverage belongs to Python PS source tests.
    # Check exact installed source bytes here, independent of host Python.
    for filename in (
        "ppu_site_adapter_iic.py",
        "ppu_site_adapter_native.py",
        "ppu_site_adapter_spi.py",
        "ppu_site_evidence.py",
        "ppu_opf_reference_openocd.py",
        "ppu_opf_site_session.py",
        "ppu_provider_contract.py",
        "ppu_provider_options.py",
    ):
        source = control_plane_or_script(filename)
        installed = install_root / filename
        assert installed.is_file()
        assert not installed.is_symlink()
        assert hashlib.sha256(installed.read_bytes()).digest() == (
            hashlib.sha256(source.read_bytes()).digest()
        )


def test_factory_installs_iic_native_sources_without_activation(tmp_path: Path):
    _service, _state, install_root = _installed_factory_service(tmp_path)
    for relative in ("z2/plasma_iic_site_admission.py", "z2/plasma_swd_site_admission.py",
                     "z2/plasma_spi_site_admission.py",
                     "software/native/pin_router/plasma_pin_router.c",
                     "software/native/pin_router/plasma_pin_router.h"):
        source = ROOT / relative if relative.startswith("software/") else control_plane_or_script(relative)
        installed = install_root / relative
        assert installed.read_bytes() == source.read_bytes()
        assert not installed.is_symlink()
        assert installed.stat().st_mode & 0o777 == 0o644
    assert not list(install_root.rglob("*.so"))


def _factory_python_upload(installed_service, paths, tmp_path: Path):
    from .test_ppu_generic_package_host_only_gate1 import TARGET

    file_data = b"# inert factory admission fixture\n"
    file_name = "payload/packages/wordport/python/wordport.py"
    manifest = {
        "schema": "plasma.ppu.bundle.v3",
        "name": "factory-smoke", "version": "1.0",
        "source_commit": "a" * 40, "target": TARGET,
        "purpose": "factory-smoke",
        "packages": [{
            "id": "wordport", "kind": "python", "version": "1.0",
            "requires": [],
            "files": [{
                "path": file_name, "size": len(file_data),
                "sha256": hashlib.sha256(file_data).hexdigest(),
                "executable": False,
            }],
        }],
    }
    archive = tmp_path / "factory-smoke.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr(file_name, file_data)
    payload = archive.read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    created = installed_service.create_upload(paths, size=len(payload), sha256=digest)
    uid = created["upload_id"]
    installed_service.append_chunk(
        paths, uid, offset=0,
        data_base64=base64.b64encode(payload).decode("ascii"),
        sha256=digest,
    )
    assert installed_service.commit_upload(paths, uid)["state"] == "committed"
    return uid, digest


def test_factory_installed_service_can_admit_package_without_installing(tmp_path: Path):
    from .test_ppu_generic_package_host_only_gate1 import TARGET

    installed_service, state_root, install_root = _installed_factory_service(tmp_path)
    profile = tmp_path / "device-owned-profile.json"
    profile.write_text(json.dumps(TARGET), encoding="utf-8")
    profile.chmod(0o600)
    paths = installed_service.ServicePaths(
        state_root=state_root, product_root=tmp_path / "runtime-untouched",
        package_target_file=profile,
        machine_id_path=_machine_id(tmp_path),
        bootstrap_script=install_root / "ppu-bootstrap.py",
        kit_tool=install_root / "ppu-bootstrap-kit.py",
    )
    uid, digest = _factory_python_upload(installed_service, paths, tmp_path)
    ppu_operation_state.publish(paths)
    server = installed_service.BootstrapHTTPServer(
        ("127.0.0.1", 0), paths=paths, base_module=object(),
        deployment_runner=lambda *_: pytest.fail("runtime deployment must not execute"),
    )
    ppu_operation_state.idle(server)
    try:
        # Paired owner admits their own Bundle: no per-Bundle pre-approval.
        result = server.admit_package(admit_body(paths, "bundle", uid))
        assert result["state"] == "admitted"
        receipt = result["result"]
        assert receipt["result"] == "PASS"
        assert receipt["stage"] == "package_admission_only"
        assert receipt["install_qualified"] is False
        assert receipt["plan"]["archive_sha256"] == digest
        assert receipt["plan"]["execution_permitted"] is False
        assert receipt["plan"]["target"] == TARGET
        assert server.deployment_thread is None
        assert not paths.coordinator_journal.exists()
        assert not paths.product_root.exists()
    finally:
        server.server_close()


def test_factory_missing_verifier_rejected_before_any_install_changes(tmp_path: Path):
    source = tmp_path / "incomplete-bundle"
    source.mkdir()
    for filename in installer.REQUIRED_SCRIPTS:
        if filename != "ppu_unified_deployment.py":
            shutil.copyfile(control_plane_or_script(filename), source / filename)
    root = tmp_path / "existing-bootstrap"
    root.mkdir()
    old_service = root / "ppu-bootstrap-service.py"
    old_service.write_bytes(b"prior-installed-service\n")
    unit = tmp_path / "unit-not-written"
    state = tmp_path / "state-not-written"
    with pytest.raises(installer.BootstrapInstallError,
                       match="missing required script: ppu_unified_deployment.py"):
        installer.install_bootstrap(
            source_root=source, host="127.0.0.1", port=18081,
            python_executable=sys.executable,
            paths=installer.InstallPaths(root, state, unit),
        )
    assert old_service.read_bytes() == b"prior-installed-service\n"
    assert not unit.exists() and not state.exists()


def test_factory_admission_without_device_owned_target_is_denied(tmp_path: Path):
    installed_service, state_root, _ = _installed_factory_service(tmp_path)
    paths = installed_service.ServicePaths(
        state_root=state_root, product_root=tmp_path / "runtime-untouched",
        package_target_file=tmp_path / "never-provisioned-target.json",
        machine_id_path=_machine_id(tmp_path),
    )
    uid, _ = _factory_python_upload(installed_service, paths, tmp_path)
    ppu_operation_state.publish(paths)
    server = installed_service.BootstrapHTTPServer(
        ("127.0.0.1", 0), paths=paths, base_module=object(),
        deployment_runner=lambda *_: pytest.fail("runtime deployment must not execute"),
    )
    ppu_operation_state.idle(server)
    try:
        with pytest.raises(installed_service.BootstrapServiceError,
                           match="PACKAGE_TARGET_PROFILE_UNAVAILABLE"):
            server.admit_package(admit_body(paths, "bundle", uid))
        assert not paths.deployment_record.exists()
        assert not paths.coordinator_journal.exists()
        assert not paths.product_root.exists()
    finally:
        server.server_close()


# --------------------------------------------- DEP-B B03 Factory Image / First Boot


def _factory_kit(base: Path, content=str.encode) -> tuple[Path, Path]:
    import tarfile
    name = "plasma-z2-ps-kit-0.2.1-aaaaaaaaaaaa"
    base.mkdir(parents=True, exist_ok=True)
    root = base / "kit-src" / name
    (root / "scripts").mkdir(parents=True)
    (root / "artifacts").mkdir()
    for script in ("plasmactl", "plasmactl-z2-ps", "ppu-bootstrap-deployment.py", "ppu-z2-installer.py",
                   "z2-python-runtime.py", "openocd-runtime.py", "ppu_runtime_local_readiness.py"):
        (root / "scripts" / script).write_text(f"# {script}\n")
    cli = root / "utilities/plasmactl/src/plasma_cli"
    cli.mkdir(parents=True)
    (cli / "main.py").write_text("# cli\n")
    for artifact in ("plasma-ppu-0.2.1-aaaaaaaaaaaa-linux-armv7l.tar.gz",
                     "plasma-python-3.12.13-linux-armv7l.tar.gz",
                     "plasma-openocd-0.12.0-aaaaaaaaaaaa-linux-armv7l.tar.gz"):
        (root / "artifacts" / artifact).write_bytes(content(artifact))
        (root / "artifacts" / (artifact + ".sha256")).write_text(
            f"{hashlib.sha256(content(artifact)).hexdigest()}  {artifact}\n")
    sums = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(root).as_posix()}"
            for p in sorted(root.rglob("*")) if p.is_file()]
    (root / "SHA256SUMS").write_text("\n".join(sums) + "\n")
    kit = base / f"{name}.tar.gz"
    import gzip
    # Fixed gzip header time: identical inputs give identical Kit bytes.
    with gzip.GzipFile(kit, "wb", mtime=0) as packed, \
            tarfile.open(fileobj=packed, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for path in [root, *sorted(root.rglob("*"))]:
            info = tar.gettarinfo(str(path), arcname=str(Path(name) / path.relative_to(root)))
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            if path.is_file():
                with path.open("rb") as stream:
                    tar.addfile(info, stream)
            else:
                tar.addfile(info)
    sidecar = base / f"{kit.name}.sha256"
    sidecar.write_text(f"{hashlib.sha256(kit.read_bytes()).hexdigest()}  {kit.name}\n")
    return kit, sidecar


@pytest.fixture(autouse=False)
def host_root_chain(monkeypatch):
    """Host-only: factory images no longer provision a separate Root tree
    (#1817 P1), so no privileged verifier runs during the image build."""
    yield


def _build_image(tmp_path: Path, name: str = "image"):
    image = tmp_path / name
    (image / "etc").mkdir(parents=True)
    (image / "etc/machine-id").write_text("0123456789abcdef0123456789abcdef\n")  # golden device's
    kit, sidecar = _factory_kit(tmp_path / f"{name}-inputs")
    result = installer.build_factory_image(
        image_root=image, source_root=staged_control_plane(), kit=kit, kit_sidecar=sidecar,
        host="192.168.2.99", _test_uid=__import__("os").getuid())
    return image, result


def test_factory_image_is_reproducible_sealed_and_carries_no_device_state(tmp_path: Path, host_root_chain):
    image, result = _build_image(tmp_path)
    assert (result["result"], result["evidence"], result["boot_acceptance"]) == (
        "PASS", "IMAGE_CONTENT_VERIFIED", "NOT_RUN")
    # The image never inherits a machine identity: systemd makes one on first boot.
    assert (image / "etc/machine-id").read_bytes() == b""
    for forbidden in ("var/lib/plasma-bootstrap", "opt/plasma/current", "opt/plasma/releases",
                      "etc/plasma/ppu.yaml", "boot/plasma-enroll.json"):
        assert not (image / forbidden).exists()
    assert not list(image.rglob("controller*.json")) and not list(image.rglob("*token*"))
    target = json.loads((image / "etc/plasma/ppu-package-target.json").read_text())
    assert target == {"board": "pynq-z2", "fpga_part": "xc7z020clg400-1", "platform": "linux-armv7"}
    # #1817 P1: no Root code in the image. The first Runtime deploy's
    # Coordinator installs /opt/plasma/privileged/fpga-root; the Bootstrap
    # tree never carries a copy and there is no second Root entry.
    assert not (image / "opt/plasma/privileged").exists()
    assert not (image / "usr/local/libexec/plasma/z2-path2-root-entry").exists()
    assert not (image / "opt/plasma/bootstrap/.plasma-privileged-code.json").exists()
    assert not (image / "opt/plasma/bootstrap/pl").exists()
    assert not any((image / "var/lib/plasma-privileged").iterdir())
    wants = image / "etc/systemd/system/multi-user.target.wants"
    assert [p.name for p in wants.iterdir()] == ["plasma-factory-first-boot.service"]
    unit = (image / "etc/systemd/system/plasma-factory-first-boot.service").read_text()
    assert "Type=oneshot" in unit and "--first-boot" in unit
    assert "ConditionPathExists=!/var/lib/plasma-bootstrap/factory-first-boot.json" in unit
    assert str(tmp_path) not in "".join(p.read_text() for p in (image / "etc/systemd/system").glob("*.service"))
    record = json.loads((image / "opt/plasma/factory/factory-image.json").read_text())
    assert record["kit_release_id"] == "0.2.1-aaaaaaaaaaaa" and record["credentials"].startswith("none")
    # Same inputs -> byte-identical image content.
    _again, second = _build_image(tmp_path, "image-2")
    assert second["content"] == result["content"]
    assert installer.verify_factory_image(image)["result"] == "PASS"


@pytest.mark.parametrize("state", ["var/lib/plasma-bootstrap/controller/controller.json",
                                   "opt/plasma/current", "etc/ssh/ssh_host_ed25519_key",
                                   "boot/plasma-enroll.json", "var/lib/plasma-privileged/fpga-deployment-state.json"])
def test_factory_image_refuses_another_devices_state_without_deleting_it(tmp_path: Path, host_root_chain, state: str):
    image = tmp_path / "image"
    path = image / state
    path.parent.mkdir(parents=True)
    path.write_text("owned by another device\n")
    kit, sidecar = _factory_kit(tmp_path)
    with pytest.raises(installer.BootstrapInstallError, match="FACTORY_IMAGE_DEVICE_STATE_PRESENT"):
        installer.build_factory_image(image_root=image, source_root=staged_control_plane(), kit=kit,
                                      kit_sidecar=sidecar, host="192.168.2.99",
                                      _test_uid=__import__("os").getuid())
    assert path.read_text() == "owned by another device\n"
    assert not (image / "opt/plasma/bootstrap").exists()


def test_factory_image_refuses_an_unverified_kit(tmp_path: Path, host_root_chain):
    image = tmp_path / "image"
    image.mkdir()
    kit, sidecar = _factory_kit(tmp_path)
    sidecar.write_text(f"{'0' * 64}  {kit.name}\n")
    with pytest.raises(installer.BootstrapInstallError, match="FACTORY_IMAGE_KIT_UNVERIFIED"):
        installer.build_factory_image(image_root=image, source_root=staged_control_plane(), kit=kit,
                                      kit_sidecar=sidecar, host="192.168.2.99",
                                      _test_uid=__import__("os").getuid())
    assert not any(image.iterdir())


def test_factory_image_is_built_from_the_kit_retrieved_from_a_release_archive(tmp_path: Path, host_root_chain):
    """DEP-B B08 host-only: SWPC Release Archive -> retrieval -> sealed image.
    A temp archive root stands in for /storage/projects/plasma/deploy/."""
    spec = importlib.util.spec_from_file_location("product_release_depb", ROOT / "scripts/product-release.py")
    release = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = release
    spec.loader.exec_module(release)
    kit, _sidecar = _factory_kit(tmp_path / "ci")
    archive_root = tmp_path / "swpc-archive"
    archive_root.mkdir()
    receipt = release.archive_artifacts(
        root=archive_root, category="releases", release_id="0.2.1-aaaaaaaaaaaa", target="pynq-z2",
        members=[("runtime", kit, "sidecar")], source_commit="a" * 40)
    # Same layout as z2-ps-release.yml swpc-release-archive. Retrieval uses
    # only the immutable set manifest and the archived sidecar.
    manifest = json.loads(Path(receipt["manifest"]).read_text())
    member = manifest["artifacts"][0]
    archived = archive_root / "releases/0.2.1-aaaaaaaaaaaa/pynq-z2" / member["path"]
    assert hashlib.sha256(archived.read_bytes()).hexdigest() == member["sha256"]
    image = tmp_path / "image"
    (image / "etc").mkdir(parents=True)
    (image / "etc/machine-id").write_text("0123456789abcdef0123456789abcdef\n")
    result = installer.build_factory_image(
        image_root=image, source_root=staged_control_plane(), kit=archived,
        kit_sidecar=Path(f"{archived}.sha256"), host="192.168.2.99", _test_uid=__import__("os").getuid())
    assert (result["result"], result["boot_acceptance"]) == ("PASS", "NOT_RUN")
    staged = json.loads((image / "opt/plasma/factory/factory-image.json").read_text())
    assert staged["kit_sha256"] == member["sha256"]
    assert installer.verify_factory_image(image)["result"] == "PASS"


SWPC_RELEASES = Path("/storage/projects/plasma/deploy/releases")
APPROVED_FPGA = {"z2-swd-opp-v1-cd216fca3509": ("1.0.0-cd216fca3509",
                 "071985a37632809ae675425074b8c3ad72e255f9d2380c66b2f64695612618c4"),
                 "plasma-multi-v3-pynq-z2-4s-m15-b7b35543600d": ("1.0.0-b7b35543600d",
                 "a87e40a02c5261730f45ef6192906382453c65d5cdddfcfa3f28d37c35618e53")}


def _image_with_library(tmp_path: Path, name: str, bundles):
    image = tmp_path / name
    (image / "etc").mkdir(parents=True)
    (image / "etc/machine-id").write_text("0123456789abcdef0123456789abcdef\n")
    kit, sidecar = _factory_kit(tmp_path / f"{name}-inputs")
    return image, installer.build_factory_image(
        image_root=image, source_root=staged_control_plane(), kit=kit, kit_sidecar=sidecar,
        host="192.168.2.99", fpga_bundles=tuple(bundles), _test_uid=__import__("os").getuid())


@pytest.mark.skipif(not SWPC_RELEASES.is_dir(), reason="SWPC Release Archive is not on this host")
def test_factory_image_carries_the_approved_default_fpga_library_from_the_archive(tmp_path: Path, host_root_chain):
    bundles = [next((SWPC_RELEASES / release / "pynq-z2/fpga" / sha).glob("*.zip"))
               for release, sha in APPROVED_FPGA.values()]
    image, result = _image_with_library(tmp_path, "image", bundles)
    library = {e["image_id"]: e for e in result["factory"]["fpga_library"]}
    assert {i: e["asset_set_sha256"] for i, e in library.items()} == {
        i: sha for i, (_r, sha) in APPROVED_FPGA.items()}
    assert library["z2-swd-opp-v1-cd216fca3509"]["programming"]["sites"] == [1, 2]
    assert library["plasma-multi-v3-pynq-z2-4s-m15-b7b35543600d"]["programming"] is None
    for _release, sha in APPROVED_FPGA.values():
        assert (image / "opt/plasma/assets/staged" / sha / "b3-install.json").is_file()
    # Installed only: no Active Set, no load, no device state.
    assert not (image / "opt/plasma/assets/active.json").exists()
    assert installer.verify_factory_image(image)["result"] == "PASS"
    _again, second = _image_with_library(tmp_path, "image-2", bundles)
    assert second["content"] == result["content"]
    # A tampered Library file breaks the seal.
    staged = image / "opt/plasma/assets/staged" / APPROVED_FPGA["z2-swd-opp-v1-cd216fca3509"][1]
    target = next(staged.rglob("*.bin"))
    target.chmod(0o644)
    target.write_bytes(b"tampered")
    with pytest.raises(installer.BootstrapInstallError, match="FACTORY_IMAGE_FPGA_LIBRARY_CHANGED"):
        installer.verify_factory_image(image)


def test_factory_image_refuses_an_fpga_bundle_that_is_not_an_approved_default(tmp_path: Path, host_root_chain):
    unapproved = tmp_path / "unapproved.zip"
    with zipfile.ZipFile(unapproved, "w") as archive:
        archive.writestr("manifest.json", "{}")
    with pytest.raises(installer.BootstrapInstallError, match="FACTORY_IMAGE_FPGA_IMAGE_NOT_APPROVED"):
        _image_with_library(tmp_path, "image", [unapproved])


def test_factory_image_seal_refuses_an_active_set_or_unlisted_staged_set(tmp_path: Path, host_root_chain):
    image, _result = _build_image(tmp_path)
    staged = image / "opt/plasma/assets/staged" / ("f" * 64)
    staged.mkdir(parents=True)
    with pytest.raises(installer.BootstrapInstallError, match="opt/plasma/assets"):
        installer.verify_factory_image(image)
    staged.rmdir()
    (image / "opt/plasma/assets/active.json").write_text("{}")
    with pytest.raises(installer.BootstrapInstallError, match="opt/plasma/assets"):
        installer.verify_factory_image(image)


def _first_boot_device(tmp_path: Path, machine_id: str):
    """Model of a booted clone: image content mapped onto a device root."""
    image, _result = _build_image(tmp_path)
    (image / "etc/machine-id").chmod(0o644)
    (image / "etc/machine-id").write_text(machine_id)
    paths = installer.InstallPaths(image / "opt/plasma/bootstrap", image / "var/lib/plasma-bootstrap",
                                   image / "etc/systemd/system/plasma-bootstrap.service")
    return image, paths


def _run_first_boot(image, paths, calls, *, fail=None):
    def runner(argv, **_kwargs):
        calls.append(list(argv))
        code = 1 if fail and fail in " ".join(argv) else 0
        return subprocess.CompletedProcess(argv, code, "")
    return installer.first_boot(machine_id_path=image / "etc/machine-id", paths=paths,
                                factory_dir=image / "opt/plasma/factory", product_root=image / "opt/plasma",
                                python_executable="/usr/bin/python3", runner=runner)


def test_first_boot_derives_this_devices_identity_and_installs_without_a_controller(tmp_path: Path, host_root_chain):
    image, paths = _first_boot_device(tmp_path, "11111111111111111111111111111111\n")
    calls: list[list[str]] = []
    outcome = _run_first_boot(image, paths, calls)
    assert outcome["result"] == "PASS" and outcome["controller_required"] is False
    assert outcome["credentials_provisioned"] is False
    assert outcome["device_id"] == bootstrap._machine_device_id(image / "etc/machine-id")
    assert calls[0] == ["ssh-keygen", "-A"]
    assert ["systemctl", "enable", "--now", "plasma-bootstrap.service"] in calls
    deploy = calls[-1]
    assert deploy[2] == "deploy" and deploy[deploy.index("--gateway-host") + 1] == "192.168.2.99"
    assert deploy[deploy.index("--ppu-id") + 1] == outcome["device_id"]
    assert paths.state_root.stat().st_mode & 0o777 == 0o700
    # Once recorded, first boot never runs again (no blind re-install).
    again: list[list[str]] = []
    assert _run_first_boot(image, paths, again) == outcome and again == []


def test_two_clones_get_independent_identities(tmp_path: Path, host_root_chain):
    ids = []
    for index, machine in enumerate(("2" * 32, "3" * 32)):
        image, paths = _first_boot_device(tmp_path / f"clone-{index}", machine + "\n")
        ids.append(_run_first_boot(image, paths, [])["device_id"])
    assert ids[0] != ids[1]


def test_first_boot_refuses_an_uninitialized_identity(tmp_path: Path, host_root_chain):
    image, paths = _first_boot_device(tmp_path, "")
    calls: list[list[str]] = []
    with pytest.raises(installer.BootstrapInstallError, match="FIRST_BOOT_IDENTITY_NOT_INITIALIZED"):
        _run_first_boot(image, paths, calls)
    assert calls == [] and not (paths.state_root / "factory-first-boot.json").exists()


def test_failed_first_boot_install_is_recorded_once_not_retried(tmp_path: Path, host_root_chain):
    image, paths = _first_boot_device(tmp_path, "4" * 32 + "\n")
    outcome = _run_first_boot(image, paths, [], fail="deploy")
    assert outcome["result"] == "FAIL" and outcome["steps"]["runtime_install"] == 1
    later: list[list[str]] = []
    assert _run_first_boot(image, paths, later)["result"] == "FAIL" and later == []
