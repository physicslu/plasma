#!/usr/bin/env python3
"""Install the stable Plasma PPU Bootstrap factory/recovery layer.

This installer is intentionally separate from the Plasma Product Runtime.
It copies only the bootstrap control scripts, creates private bootstrap state,
and installs a systemd unit that launches the authenticated Bootstrap service.
It does not install a Plasma Runtime, provision a control token, load FPGA
content, or change Site/target power.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

REQUIRED_SCRIPTS = (
    "ppu-bootstrap.py",
    "ppu-bootstrap-installer.py",
    "ppu-bootstrap-service.py",
    "ppu-bootstrap-deployment.py",
    "ppu-bootstrap-kit.py",
    "ppu_unified_deployment.py",
    "ppu_owner_authorization.py",
    "ppu_bootstrap_request_auth.py",
    "ppu_local_enrollment.py",
    "ppu_controller.py",
    "ppu-enroll.py",
    "ppu_fpga_qualification.py",
    "ppu_asset_set.py",
    "ppu_asset_execution.py",
    "ppu_privileged_source.py",
    "ppu-privileged-source-install.py",
    # DPS-01 POST reuses the existing Runtime local readiness check beside
    # the Bootstrap (the same file the Kit tool runs).
    "ppu_runtime_local_readiness.py",
    # Stage C control plane (code only; units are rendered, not installed here).
    "ppu_package_launcher.py",
    "ppu_package_entry.py",
    "ppu_package_unit_helper.py",
    "ppu_package_units.py",
    "ppu_package_action.py",
    "ppu_site_worker.py",
    "ppu_site_worker_service.py",
    "ppu_site_engine.py",
    "ppu_site_adapter_abi5.py",
    "ppu_site_adapter_iic.py",
    "ppu_site_adapter_spi.py",
    "ppu_site_recovery.py",
    "ppu_opf_reference_openocd.py",
    "ppu_opf_site_session.py",
    "ppu_provider_contract.py",
    "ppu_provider_options.py",
)

# B2 static FPGA qualification reuses the ONE protected Root Image Manifest
# parser. It ships beside the Bootstrap as <install_root>/pl/hil; importing it
# has no FPGA, firmware or hardware side effect.
ROOT_PARSER_FILES = (
    "fpga_image_root.py",
    "fpga_image_guard.py",
    "fpga_image_admission.py",
)

# Generic Bundle v3 B3 capability ships inside the SAME Bootstrap layer.
# Root-owned development-mode policy is factory provisioned, not an HTTP grant.
B3_FILES = (
    "ppu-z2-installer.py",
    "ppu-bundle-install-policy.json",
)


# Immutable privileged Root source inputs shipped as source-only data.
PRIVILEGED_SOURCE_INPUTS = (
    "software/python/plasma_interfaces/__init__.py",
    "software/python/plasma_interfaces/linux_mmio.py",
    "z2/plasma-path2-root-entry",
    # Native IIC source closure only; this does not provision a live adapter.
    "z2/plasma_iic_site_admission.py",
    "z2/plasma_spi_site_admission.py",
    "z2/plasma_swd_site_admission.py",
    "software/native/pin_router/plasma_pin_router.c",
    "software/native/pin_router/plasma_pin_router.h",
)

# PR-B Full-Copy: once a PPU Runtime release has installed its same-commit
# control plane, this identity record binds the Bootstrap tree to that Runtime
# release. A separate factory install/refresh would silently break that binding.
CONTROL_PLANE_IDENTITY = "control-plane.json"


class BootstrapInstallError(RuntimeError):
    pass


# RAO M2-01: repository source roots of the control plane. The installed
# layout above stays flat (names relative to install_root never change); only
# the checkout location of each source differs. pl/ and software/ inputs are
# repository-relative. Each installed name must resolve to exactly one root.
CONTROL_PLANE_SOURCE_ROOTS = (
    "ps/bootstrap",
    "ps/runtime",
    "ps/root",
    "ps/providers",
    "ps/utilities/install",
)


# Control-plane sources that stay under scripts/ by RAO M2 decision:
# - M2-DR-04 Engine identity: release/plasma-openocd-engine.json packaging.admission
#   pins the SWD Site Admission path and Catalog qualification source locks pin that file;
#   the IIC/SPI Site Admissions import it as a sibling and stay beside it.
# - M2-DR-05 Host-shared libraries: Host tools in scripts/ import these by module name
#   (plasma_program and plasma_site2_admission_diagnose are Path 2 dispatcher tools,
#   ppu_deploy_api loads its siblings, the OPF bundle builders import the contract).
RETAINED_CONTROL_PLANE_SOURCES = {
    "z2/plasma_swd_site_admission.py": "scripts/z2/plasma_swd_site_admission.py",
    "z2/plasma_iic_site_admission.py": "scripts/z2/plasma_iic_site_admission.py",
    "z2/plasma_spi_site_admission.py": "scripts/z2/plasma_spi_site_admission.py",
    "ppu_asset_set.py": "scripts/ppu_asset_set.py",
    "ppu_bootstrap_request_auth.py": "scripts/ppu_bootstrap_request_auth.py",
    "ppu_owner_authorization.py": "scripts/ppu_owner_authorization.py",
    "ppu_provider_contract.py": "scripts/ppu_provider_contract.py",
    "ppu_provider_options.py": "scripts/ppu_provider_options.py",
    "ppu_site_engine.py": "scripts/ppu_site_engine.py",
    "ppu_unified_deployment.py": "scripts/ppu_unified_deployment.py",
}


def control_plane_source(repo_root: Path, relative: str) -> Path:
    """Repository source of one installed control-plane file (checkout only)."""
    if relative.startswith(("pl/", "software/")):
        return repo_root / relative
    if relative in RETAINED_CONTROL_PLANE_SOURCES:
        return repo_root / RETAINED_CONTROL_PLANE_SOURCES[relative]
    matches = [repo_root / root / relative for root in CONTROL_PLANE_SOURCE_ROOTS
               if (repo_root / root / relative).is_file()]
    if len(matches) != 1:
        raise BootstrapInstallError(
            f"control-plane source must resolve to exactly one PS root: {relative}")
    return matches[0]


def control_plane_files() -> tuple[str, ...]:
    """Every file the Bootstrap layer installs, relative to install_root.

    The PPU Runtime release ships exactly this set (same commit) and the
    deployment coordinator installs it with ``_copy_scripts``.
    """
    return (*REQUIRED_SCRIPTS, *B3_FILES,
            *(f"pl/hil/{name}" for name in ROOT_PARSER_FILES),
            *PRIVILEGED_SOURCE_INPUTS)


@dataclass(frozen=True)
class InstallPaths:
    install_root: Path = Path("/opt/plasma/bootstrap")
    state_root: Path = Path("/var/lib/plasma-bootstrap")
    systemd_unit: Path = Path("/etc/systemd/system/plasma-bootstrap.service")


def _load_base(path: Path):
    spec = importlib.util.spec_from_file_location("plasma_ppu_bootstrap_installer_base", path)
    if spec is None or spec.loader is None:
        raise BootstrapInstallError(f"cannot load Bootstrap base script: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _root_parser_source(source_root: Path) -> Path:
    """Factory bundle layout first (<scripts>/pl/hil), then a source checkout."""
    for base in (source_root, source_root.parent):
        folder = base / "pl" / "hil"
        if all((folder / name).is_file() for name in ROOT_PARSER_FILES):
            return folder
    raise BootstrapInstallError("factory bundle is missing the Root FPGA Image Manifest parser")


def _copy_root_parser(source_root: Path, install_root: Path) -> None:
    source = _root_parser_source(source_root)
    destination_root = install_root / "pl" / "hil"
    for folder in (install_root / "pl", destination_root):
        if folder.is_symlink():
            raise BootstrapInstallError("factory Bootstrap destination symlink denied")
        folder.mkdir(exist_ok=True)
        folder.chmod(0o755)
    for name in ROOT_PARSER_FILES:
        if (source / name).is_symlink() or source.is_symlink():
            raise BootstrapInstallError("factory Bootstrap source symlink denied")
        destination = destination_root / name
        temporary = destination.with_name(destination.name + ".new")
        if destination.is_symlink() or temporary.is_symlink():
            raise BootstrapInstallError("factory Bootstrap destination symlink denied")
        shutil.copyfile(source / name, temporary)
        temporary.chmod(0o644)
        os.replace(temporary, destination)


def _copy_privileged_source_inputs(source_root: Path, install_root: Path) -> None:
    """Ship immutable FPGA Source inputs; NOT a root-loader activation.

    Provisioning under /opt/plasma/privileged is an explicit step after an
    operator qualifies the Z2 runtime, Root Guard and recovery boundary.
    """
    for relative in PRIVILEGED_SOURCE_INPUTS:
        sources = [
            source_root / relative,
            source_root.parent / relative,
        ]
        src = next((item for item in sources if item.is_file() and
                    not item.is_symlink()), None)
        if src is None:
            raise BootstrapInstallError("factory privileged code source missing: " + relative)
        dst = install_root / relative
        for directory in reversed((dst.parent, *dst.parent.parents)):
            if directory == install_root.parent:
                break
            if directory.is_symlink():
                raise BootstrapInstallError("factory privileged destination symlink denied")
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".new")
        if dst.is_symlink() or tmp.is_symlink():
            raise BootstrapInstallError("factory privileged destination symlink denied")
        shutil.copyfile(src, tmp)
        tmp.chmod(0o644 if relative.endswith((".py", ".c", ".h")) else 0o755)
        os.replace(tmp, dst)


def _copy_scripts(source_root: Path, install_root: Path) -> None:
    source_root = source_root.resolve()
    # Reject an incomplete bundle before touching a previously installed service.
    for name in REQUIRED_SCRIPTS:
        if not (source_root / name).is_file():
            raise BootstrapInstallError(f"factory bundle is missing required script: {name}")
    _root_parser_source(source_root)
    install_root.mkdir(parents=True, exist_ok=True)
    install_root.chmod(0o755)
    # The factory grants only explicit B3 modes for owner-admitted Bundles;
    # hardware activation still requires separate FPGA-load authority.
    policy_present = (source_root / "ppu-bundle-install-policy.json").is_file()
    b3_present = list(B3_FILES) if policy_present else []
    if policy_present and not all((source_root / name).is_file() for name in B3_FILES):
        raise BootstrapInstallError("factory B3 source set is incomplete")
    if policy_present:
        try:
            policy = json.loads((source_root / "ppu-bundle-install-policy.json").read_text())
        except (OSError, ValueError) as exc:
            raise BootstrapInstallError("factory B3 policy unreadable") from exc
        if (type(policy) is not dict
                or set(policy) != {"schema", "mode", "modes", "actions"}
                or policy.get("schema") != "plasma.ppu.b3-install-policy.v2"
                or policy.get("mode") != "development"
                or policy.get("modes") != ["activate", "stage_only"]
                or policy.get("actions") != ["install", "verify"]):
            raise BootstrapInstallError("factory B3 policy invalid")
    for name in (*REQUIRED_SCRIPTS, *(B3_FILES if b3_present else ())):
        source = source_root / name
        if source.is_symlink():
            raise BootstrapInstallError("factory Bootstrap source symlink denied")
        destination = install_root / name
        if destination.is_symlink():
            raise BootstrapInstallError("factory Bootstrap destination symlink denied")
        temporary = destination.with_name(destination.name + ".new")
        if temporary.is_symlink():
            raise BootstrapInstallError("factory Bootstrap temp symlink denied")
        shutil.copyfile(source, temporary)
        if name.endswith("-policy.json"):
            mode = 0o600
        elif name.endswith(".json"):
            mode = 0o644  # trusted read-only contract data, not a secret
        else:
            mode = 0o755
        temporary.chmod(mode)
        os.replace(temporary, destination)
    _copy_root_parser(source_root, install_root)
    _copy_privileged_source_inputs(source_root, install_root)


ENROLL_BOOT_UNIT = "plasma-enroll-boot.service"


def render_enroll_boot_unit(*, python_executable: str, script_path: str, state_root: str,
                            boot_partition: str = "/boot") -> str:
    return "\n".join([
        "[Unit]",
        "Description=Plasma PPU local enrollment: consume SD boot-partition ticket (rescue)",
        "DefaultDependencies=yes",
        "Before=plasma-bootstrap.service",
        f"ConditionPathIsMountPoint={boot_partition}",
        "",
        "[Service]",
        "Type=oneshot",
        "User=root",
        "Group=root",
        "NoNewPrivileges=true",
        "PrivateTmp=true",
        "ProtectHome=true",
        (f"ExecStart={python_executable} {script_path} --state-root {state_root} "
         f"boot-consume --boot-partition {boot_partition}"),
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ])


def install_bootstrap(
    *,
    source_root: Path,
    host: str,
    port: int,
    python_executable: str,
    paths: InstallPaths,
    enable_now: bool = False,
    refresh_only: bool = False,
    factory_board: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, object]:
    if factory_board is not None and (refresh_only or factory_board != "pynq-z2"
            or paths != InstallPaths() or os.geteuid() != 0):
        raise BootstrapInstallError("FACTORY_BOARD_REQUIRES_FRESH_ROOT_FACTORY_INSTALL")
    if factory_board is not None and ((paths.install_root.parent / "current").exists()
            or (paths.install_root.parent / "current").is_symlink()):
        raise BootstrapInstallError("FACTORY_BOARD_RUNTIME_ALREADY_INSTALLED")
    identity = paths.install_root / CONTROL_PLANE_IDENTITY
    if identity.exists() or identity.is_symlink():
        # The Runtime release owns this tree now; update both together through
        # the Bootstrap deployment coordinator (Full-Copy), never separately.
        raise BootstrapInstallError("BOOTSTRAP_MANAGED_BY_FULL_COPY_DEPLOYMENT")
    if refresh_only:
        # One-board development B3 upgrade: update ONLY the existing factory
        # scripts, preserving systemd unit, enrollment, token and Runtime.
        if enable_now:
            raise BootstrapInstallError("B3_REFRESH_CANNOT_ENABLE_SERVICE")
        if not (paths.install_root.is_dir()
                and not paths.install_root.is_symlink()
                and (paths.install_root / "ppu-bootstrap-service.py").is_file()
                and paths.state_root.is_dir()
                and not paths.state_root.is_symlink()
                and not paths.systemd_unit.is_symlink()
                and paths.systemd_unit.is_file()):
            raise BootstrapInstallError("B3_REFRESH_REQUIRES_EXISTING_FACTORY")
        if (source_root / "ppu-bundle-install-policy.json").is_symlink() or not (
                source_root / "ppu-bundle-install-policy.json").is_file():
            raise BootstrapInstallError("B3_REFRESH_SOURCE_POLICY_REQUIRED")
        _copy_scripts(source_root, paths.install_root)
        return {
            "schema_version": 1,
            "result": "PASS",
            "operation": "refresh_only",
            "install_root": str(paths.install_root),
            "state_root": str(paths.state_root),
            "systemd_unit": str(paths.systemd_unit),
            "service": "plasma-bootstrap.service",
            "unit_changed": False,
            "service_restarted": False,
            "control_token_provisioned": False,
            "runtime_installed": False,
            "fpga_update": False,
        }
    _copy_scripts(source_root, paths.install_root)
    factory = None
    if factory_board is not None:
        # Reuse the protected source provisioner; never call the Root entry or
        # load an FPGA here. Factory preparation is a local root-only operation.
        provisioner = _load_base(paths.install_root / "ppu-privileged-source-install.py")
        try:
            factory = provisioner.provision_factory(factory_board)
        except (OSError, RuntimeError) as exc:
            raise BootstrapInstallError(f"factory Root provisioning failed: {exc}") from exc
    paths.state_root.mkdir(parents=True, exist_ok=True)
    paths.state_root.chmod(0o700)

    base = _load_base(paths.install_root / "ppu-bootstrap.py")
    service_script = paths.install_root / "ppu-bootstrap-service.py"
    unit = base.render_systemd_unit(
        python_executable=python_executable,
        script_path=str(service_script),
        host=host,
        port=port,
    )
    paths.systemd_unit.parent.mkdir(parents=True, exist_ok=True)
    temporary = paths.systemd_unit.with_name(paths.systemd_unit.name + ".new")
    temporary.write_text(unit, encoding="utf-8")
    temporary.chmod(0o644)
    os.replace(temporary, paths.systemd_unit)
    # LOM-P2A-2 SD rescue entry: consume a boot-partition ticket once per boot,
    # before the Bootstrap service can accept any mutation.
    enroll_unit = paths.systemd_unit.with_name(ENROLL_BOOT_UNIT)
    temporary = enroll_unit.with_name(enroll_unit.name + ".new")
    temporary.write_text(render_enroll_boot_unit(
        python_executable=python_executable,
        script_path=str(paths.install_root / "ppu-enroll.py"),
        state_root=str(paths.state_root),
    ), encoding="utf-8")
    temporary.chmod(0o644)
    os.replace(temporary, enroll_unit)

    if enable_now:
        for argv in (
            ["systemctl", "daemon-reload"],
            ["systemctl", "enable", ENROLL_BOOT_UNIT],
            ["systemctl", "enable", "--now", "plasma-bootstrap.service"],
        ):
            completed = runner(
                argv,
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            if completed.returncode != 0:
                tail = completed.stdout[-4000:] if completed.stdout else ""
                raise BootstrapInstallError(
                    f"Bootstrap systemd activation failed for {' '.join(argv)}: {tail}"
                )

    return {
        "schema_version": 1,
        "result": "PASS",
        "install_root": str(paths.install_root),
        "state_root": str(paths.state_root),
        "systemd_unit": str(paths.systemd_unit),
        "service": "plasma-bootstrap.service",
        "enabled_now": enable_now,
        "factory_root": factory,
        "control_token_provisioned": False,
        "runtime_installed": False,
        "fpga_update": False,
    }


# --- DEP-B B03: Factory Image content and First Boot (host-only build) --------------
#
# One cloneable image per board from the SAME Bootstrap file set, factory Root
# provisioner and verified PS Kit. The image carries no device identity,
# credential, transaction or customer state: each PPU derives its own identity
# at first boot (systemd generates /etc/machine-id) and installs its Runtime
# locally from the staged Kit without a Controller. Registration/pairing stay
# Local Owner Mode enrollment; nothing here loads FPGA or touches a DUT.

FACTORY_IMAGE_SCHEMA = "plasma.ppu.factory-image.v1"
FACTORY_DIR = Path("/opt/plasma/factory")
FIRST_BOOT_UNIT = "plasma-factory-first-boot.service"
FIRST_BOOT_MARKER = "factory-first-boot.json"
# Device-specific state another PPU (or a customer) produced. Its presence in a
# factory image is refused, never silently deleted.
FACTORY_IMAGE_FORBIDDEN = (
    "var/lib/plasma-bootstrap", "var/lib/plasma", "var/lib/plasma-site-worker",
    "var/lib/plasma-privileged", "opt/plasma/current", "opt/plasma/releases",
    "opt/plasma/install", "opt/plasma/assets", "opt/plasma/python",
    "opt/plasma/programming-engines", "etc/plasma/ppu.yaml", "etc/plasma/site-worker-engine.json",
    "etc/plasma/ppu-engineering-mode.json", "boot/plasma-enroll.json",
)


def _sha256_file(path: Path) -> str:
    import hashlib
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _device_state_in_image(image_root: Path, library: frozenset[str] = frozenset()) -> list[str]:
    """``library``: the approved default FPGA Library Set SHAs this image may carry
    under opt/plasma/assets/staged; nothing else there (no Active Set) is allowed."""
    def holds_state(path: Path) -> bool:
        # An empty directory (e.g. the factory Root's 0700 state dir) holds none.
        if path.is_symlink() or path.is_file():
            return True
        if path == image_root / "opt/plasma/assets" and path.is_dir():
            if {p.name for p in path.iterdir()} - {"staged"}:
                return True
            staged = path / "staged"
            return staged.is_symlink() or (staged.exists() and (not staged.is_dir() or any(
                p.is_symlink() or not p.is_dir() or p.name not in library for p in staged.iterdir())))
        return path.is_dir() and any(path.iterdir())

    found = [rel for rel in FACTORY_IMAGE_FORBIDDEN if holds_state(image_root / rel)]
    found += sorted(p.relative_to(image_root).as_posix()
                    for p in (image_root / "etc" / "ssh").glob("ssh_host_*"))
    dbus = image_root / "var/lib/dbus/machine-id"
    if dbus.is_file() and not dbus.is_symlink() and dbus.stat().st_size:
        found.append("var/lib/dbus/machine-id")
    return found


def _write_image_file(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".new")
    temporary.write_bytes(data)
    temporary.chmod(mode)
    os.replace(temporary, path)


def render_first_boot_unit(*, python_executable: str, script_path: str) -> str:
    return "\n".join([
        "[Unit]",
        "Description=Plasma PPU factory first boot (local identity + Runtime install)",
        "After=network-online.target systemd-machine-id-commit.service",
        "Wants=network-online.target",
        f"ConditionPathExists=!{InstallPaths().state_root / FIRST_BOOT_MARKER}",
        "",
        "[Service]",
        "Type=oneshot",
        "User=root",
        "Group=root",
        f"ExecStart={python_executable} {script_path} --first-boot",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ])


def build_factory_image(
    *, image_root: Path, source_root: Path, kit: Path, kit_sidecar: Path, host: str,
    board: str = "pynq-z2", port: int = 18081, python_executable: str = "/usr/bin/python3",
    fpga_bundles: tuple[Path, ...] = (), _test_uid: int | None = None,
) -> dict[str, object]:
    """Host-only: write the factory layer into an image staging root.

    Same inputs produce the same content manifest (no clock, host or random
    value enters the image). The Kit is fully verified with the existing kit
    verifier before it is staged for first boot.
    """
    # Image content is never group/other writable, whatever the build shell's umask.
    # Loading the image's own modules must not write __pycache__ into it.
    previous_umask, previous_bytecode = os.umask(0o022), sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        return _build_factory_image(image_root=image_root, source_root=source_root, kit=kit,
                                    kit_sidecar=kit_sidecar, host=host, board=board, port=port,
                                    python_executable=python_executable, fpga_bundles=fpga_bundles,
                                    _test_uid=_test_uid)
    finally:
        os.umask(previous_umask)
        sys.dont_write_bytecode = previous_bytecode


def _build_factory_image(
    *, image_root: Path, source_root: Path, kit: Path, kit_sidecar: Path, host: str,
    board: str, port: int, python_executable: str, fpga_bundles: tuple[Path, ...],
    _test_uid: int | None,
) -> dict[str, object]:
    if image_root.is_symlink() or not image_root.is_dir() or image_root.resolve() == Path("/"):
        raise BootstrapInstallError("FACTORY_IMAGE_ROOT_INVALID")
    present = _device_state_in_image(image_root)
    if present:
        raise BootstrapInstallError(f"FACTORY_IMAGE_DEVICE_STATE_PRESENT:{','.join(present)}")
    kit_tool = _load_base(source_root / "ppu-bootstrap-kit.py")
    import tempfile
    with tempfile.TemporaryDirectory(prefix="plasma-factory-kit-") as scratch:
        try:
            verified = kit_tool.verify_kit(kit, sidecar=kit_sidecar, extract_to=Path(scratch) / "kit")
        except Exception as exc:
            raise BootstrapInstallError(f"FACTORY_IMAGE_KIT_UNVERIFIED: {exc}") from exc
    device = InstallPaths()
    install_root = image_root / device.install_root.relative_to("/")
    _copy_scripts(source_root, install_root)
    provisioner = _load_base(install_root / "ppu-privileged-source-install.py")
    rooted = {name: image_root / Path(value).relative_to("/") for name, value in {
        "destination": "/opt/plasma/privileged/fpga-root", "state_dir": "/var/lib/plasma-privileged",
        "entry": "/usr/local/libexec/plasma/z2-path2-root-entry",
        "target": "/etc/plasma/ppu-package-target.json"}.items()}
    try:
        factory = provisioner.provision_factory(board, factory_root=install_root, _test_uid=_test_uid,
                                                **rooted)
    except (OSError, RuntimeError) as exc:
        raise BootstrapInstallError(f"factory Root provisioning failed: {exc}") from exc
    library = _stage_fpga_library(image_root, install_root, fpga_bundles)
    base = _load_base(install_root / "ppu-bootstrap.py")
    systemd = image_root / "etc/systemd/system"
    units = {
        "plasma-bootstrap.service": base.render_systemd_unit(
            python_executable=python_executable,
            script_path=str(device.install_root / "ppu-bootstrap-service.py"), host=host, port=port),
        ENROLL_BOOT_UNIT: render_enroll_boot_unit(
            python_executable=python_executable,
            script_path=str(device.install_root / "ppu-enroll.py"), state_root=str(device.state_root)),
        FIRST_BOOT_UNIT: render_first_boot_unit(
            python_executable=python_executable,
            script_path=str(device.install_root / "ppu-bootstrap-installer.py")),
    }
    for name, text in units.items():
        _write_image_file(systemd / name, text.encode(), 0o644)
    # Only the first-boot unit is enabled in the image; it enables Bootstrap
    # once this device has its own identity and state directory.
    wants = systemd / "multi-user.target.wants" / FIRST_BOOT_UNIT
    wants.parent.mkdir(parents=True, exist_ok=True)
    if wants.is_symlink() or wants.exists():
        wants.unlink()
    wants.symlink_to(Path("/etc/systemd/system") / FIRST_BOOT_UNIT)
    staged = image_root / FACTORY_DIR.relative_to("/")
    _write_image_file(staged / kit.name, kit.read_bytes(), 0o444)
    _write_image_file(staged / kit_sidecar.name, kit_sidecar.read_bytes(), 0o444)
    record = {
        "schema": FACTORY_IMAGE_SCHEMA, "board": board, "bootstrap_host": host, "bootstrap_port": port,
        "kit": kit.name, "kit_sidecar": kit_sidecar.name, "kit_sha256": verified.kit_sha256,
        "kit_release_id": verified.release_id, "first_boot_unit": FIRST_BOOT_UNIT,
        "identity": "generated on first boot (empty /etc/machine-id)",
        "credentials": "none (Local Owner Mode enrollment after first boot)",
        # Installed, not loaded and not Active: PL keeps the device's Golden image.
        "fpga_library": library,
    }
    _write_image_file(staged / "factory-image.json",
                      (json.dumps(record, indent=2, sort_keys=True) + "\n").encode(), 0o444)
    # Seal: systemd generates a new machine ID on this device's first boot.
    _write_image_file(image_root / "etc/machine-id", b"", 0o444)
    content = {p.relative_to(image_root).as_posix(): ("symlink:" + os.readlink(p) if p.is_symlink()
                                                      else _sha256_file(p))
               for p in sorted(image_root.rglob("*")) if p.is_symlink() or p.is_file()}
    if any(image_root.rglob("__pycache__")):
        raise BootstrapInstallError("FACTORY_IMAGE_BYTECODE_WRITTEN")
    verify_factory_image(image_root)
    return {"schema": FACTORY_IMAGE_SCHEMA, "result": "PASS", "evidence": "IMAGE_CONTENT_VERIFIED",
            "boot_acceptance": "NOT_RUN", "image_root": str(image_root), "factory": record,
            "factory_root": factory, "content": content}


def _stage_fpga_library(image_root: Path, install_root: Path,
                        bundles: tuple[Path, ...]) -> list[dict[str, object]]:
    """Stage owner-approved default FPGA Library Bundles into the image.

    Only Bundles pinned by the shipped catalog (ppu_asset_set.FPGA_LIBRARY) are
    accepted, through the existing B3 verifier/installer in ``stage_only``
    mode: never Active, never loaded. Inputs come from the SWPC Release Archive.
    """
    if not bundles:
        return []
    import tempfile
    assets = _load_base(install_root / "ppu_asset_set.py")
    deployment = _load_base(install_root / "ppu-bootstrap-deployment.py")
    pinned = {entry["asset_set_sha256"]: entry for entry in assets.FPGA_LIBRARY}
    target = json.loads((image_root / "etc/plasma/ppu-package-target.json").read_text(encoding="utf-8"))
    digests = []
    with tempfile.TemporaryDirectory(prefix="plasma-factory-fpga-") as scratch:
        work = Path(scratch)
        coordinator = deployment.DeploymentCoordinator(
            paths=deployment.DeploymentPaths(
                bootstrap_state_root=work / "state", product_root=image_root / "opt/plasma",
                config_root=work / "config", runtime_state_root=work / "runtime",
                log_root=work / "log", systemd_root=work / "systemd"),
            installer=deployment._load_installer(install_root / "ppu-z2-installer.py"),
            clock=lambda: 0.0)
        for bundle in bundles:
            digest = _sha256_file(bundle)
            if digest not in pinned:
                raise BootstrapInstallError(f"FACTORY_IMAGE_FPGA_IMAGE_NOT_APPROVED:{bundle.name}")
            try:
                coordinator.execute_bundle_v3_install(deployment.BundleV3InstallRequest(
                    archive=bundle, artifact_sha256=digest, target_profile=target,
                    api_transaction_id="0" * 32, mode="stage_only"))
            except Exception as exc:
                raise BootstrapInstallError(f"FACTORY_IMAGE_FPGA_IMAGE_UNVERIFIED:{exc}") from exc
            digests.append(digest)
    library = [entry for entry in assets.fpga_library(image_root / "opt/plasma")
               if entry["asset_set_sha256"] in digests]
    if sorted(e["asset_set_sha256"] for e in library) != sorted(set(digests)) or any(
            e["catalog"] is None for e in library):
        raise BootstrapInstallError("FACTORY_IMAGE_FPGA_LIBRARY_INCOMPLETE")
    return [{"asset_set_sha256": e["asset_set_sha256"], "image_id": e["image_id"],
             "bin_sha256": e["bin_sha256"], "programming": e["catalog"]["programming"]}
            for e in library]


def verify_factory_image(image_root: Path) -> dict[str, object]:
    """Seal check: no inherited identity, credential, transaction or state."""
    staged = image_root / FACTORY_DIR.relative_to("/")
    record = json.loads((staged / "factory-image.json").read_text(encoding="utf-8"))
    library = record.get("fpga_library") or []
    present = _device_state_in_image(image_root, frozenset(e["asset_set_sha256"] for e in library))
    if present:
        raise BootstrapInstallError(f"FACTORY_IMAGE_DEVICE_STATE_PRESENT:{','.join(present)}")
    if library:
        assets = _load_base(image_root / InstallPaths().install_root.relative_to("/") / "ppu_asset_set.py")
        found = {(e["asset_set_sha256"], e["image_id"], e["bin_sha256"])
                 for e in assets.fpga_library(image_root / "opt/plasma") if e["catalog"] is not None}
        if found != {(e["asset_set_sha256"], e["image_id"], e["bin_sha256"]) for e in library}:
            raise BootstrapInstallError("FACTORY_IMAGE_FPGA_LIBRARY_CHANGED")
    machine_id = image_root / "etc/machine-id"
    if machine_id.is_symlink() or not machine_id.is_file() or machine_id.read_bytes().strip():
        raise BootstrapInstallError("FACTORY_IMAGE_MACHINE_ID_NOT_SEALED")
    if record.get("schema") != FACTORY_IMAGE_SCHEMA or _sha256_file(staged / record["kit"]) != record["kit_sha256"]:
        raise BootstrapInstallError("FACTORY_IMAGE_KIT_CHANGED")
    if not (image_root / "etc/systemd/system/multi-user.target.wants" / FIRST_BOOT_UNIT).is_symlink():
        raise BootstrapInstallError("FACTORY_IMAGE_FIRST_BOOT_NOT_ENABLED")
    return {"result": "PASS", "kit_sha256": record["kit_sha256"]}


def first_boot(
    *, machine_id_path: Path = Path("/etc/machine-id"), paths: InstallPaths = InstallPaths(),
    factory_dir: Path = FACTORY_DIR, product_root: Path = Path("/opt/plasma"),
    python_executable: str = sys.executable,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, object]:
    """Device-local, once: own identity, enrolment-ready Bootstrap, Runtime.

    Needs no Controller. Records its outcome and is never retried
    automatically: a failed Runtime install is then resolved by the normal
    Register/Update path, which honours the Coordinator journal.
    """
    marker = paths.state_root / FIRST_BOOT_MARKER
    if marker.exists() or marker.is_symlink():
        return json.loads(marker.read_text(encoding="utf-8"))
    base = _load_base(paths.install_root / "ppu-bootstrap.py")
    try:
        device_id = base._machine_device_id(machine_id_path)
    except Exception as exc:
        raise BootstrapInstallError(f"FIRST_BOOT_IDENTITY_NOT_INITIALIZED: {exc}") from exc
    record = json.loads((factory_dir / "factory-image.json").read_text(encoding="utf-8"))
    kit = factory_dir / record["kit"]
    if _sha256_file(kit) != record["kit_sha256"]:
        raise BootstrapInstallError("FIRST_BOOT_KIT_CHANGED")
    paths.state_root.mkdir(parents=True, exist_ok=True)
    paths.state_root.chmod(0o700)

    def run(argv: list[str]) -> int:
        return runner(argv, check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                      text=True).returncode

    steps: dict[str, int] = {}
    # A cloned image carries no host keys; regenerate this device's own.
    steps["ssh_host_keys"] = run(["ssh-keygen", "-A"])
    for name, argv in (
        ("daemon_reload", ["systemctl", "daemon-reload"]),
        ("enable_enrollment", ["systemctl", "enable", ENROLL_BOOT_UNIT]),
        ("enable_bootstrap", ["systemctl", "enable", "--now", "plasma-bootstrap.service"]),
        ("runtime_install", [python_executable, str(paths.install_root / "ppu-bootstrap-kit.py"), "deploy",
                             str(kit), "--sidecar", str(factory_dir / record["kit_sidecar"]),
                             "--gateway-host", record["bootstrap_host"],
                             "--ppu-id", device_id, "--facility-id", "unassigned",
                             "--display-name", device_id, "--product-root", str(product_root)]),
    ):
        steps[name] = run(argv)
        if steps[name] != 0:
            break
    outcome = {"schema": FACTORY_IMAGE_SCHEMA + "#first-boot", "device_id": device_id,
               "result": "PASS" if all(code == 0 for code in steps.values()) else "FAIL",
               "steps": steps, "kit_release_id": record["kit_release_id"],
               "controller_required": False, "credentials_provisioned": False}
    temporary = marker.with_name(marker.name + ".new")
    temporary.write_text(json.dumps(outcome, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.chmod(0o600)
    os.replace(temporary, marker)
    return outcome


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Install Plasma PPU Bootstrap factory layer")
    parser.add_argument("--source-root", type=Path, help="Bootstrap bundle scripts (not for --first-boot)")
    parser.add_argument("--host", help="Bootstrap bind address (required except --first-boot)")
    parser.add_argument("--port", type=int, default=18081)
    parser.add_argument("--python", dest="python_executable", default="/usr/bin/python3")
    parser.add_argument("--install-root", type=Path, default=Path("/opt/plasma/bootstrap"))
    parser.add_argument("--state-root", type=Path, default=Path("/var/lib/plasma-bootstrap"))
    parser.add_argument(
        "--systemd-unit",
        type=Path,
        default=Path("/etc/systemd/system/plasma-bootstrap.service"),
    )
    parser.add_argument("--factory-board", choices=("pynq-z2",),
                        help="Local root-only fresh factory Root and target provisioning")
    parser.add_argument("--enable-now", action="store_true")
    parser.add_argument("--refresh-only", action="store_true",
                        help="Refresh B3 scripts only; preserve existing factory unit/token/state")
    image = parser.add_argument_group("factory image (host-only build; DEP-B B03)")
    image.add_argument("--image-root", type=Path, help="Write the factory layer into this image staging root")
    image.add_argument("--kit", type=Path, help="Verified plasma-z2-ps-kit-*.tar.gz staged for first boot")
    image.add_argument("--kit-sidecar", type=Path)
    image.add_argument("--fpga-bundle", type=Path, action="append", default=[],
                       help="Owner-approved default FPGA Library Bundle v3 (from the SWPC Release Archive)")
    image.add_argument("--verify-image", type=Path, help="Check an image staging root is sealed")
    parser.add_argument("--first-boot", action="store_true",
                        help="Device-local first boot of a factory image (run by its oneshot unit)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.first_boot:
            result = first_boot()
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0 if result.get("result") == "PASS" else 1
        if args.verify_image is not None:
            result = verify_factory_image(args.verify_image)
        elif args.source_root is None:
            parser.error("--source-root is required")
        elif args.image_root is not None:
            if not (args.host and args.kit and args.kit_sidecar and args.factory_board):
                parser.error("--image-root requires --host, --kit, --kit-sidecar and --factory-board")
            result = build_factory_image(
                image_root=args.image_root, source_root=args.source_root, kit=args.kit,
                kit_sidecar=args.kit_sidecar, host=args.host, board=args.factory_board,
                port=args.port, python_executable=args.python_executable,
                fpga_bundles=tuple(args.fpga_bundle))
        else:
            if not args.host:
                parser.error("--host is required")
            result = install_bootstrap(
            source_root=args.source_root,
            host=args.host,
            port=args.port,
            python_executable=args.python_executable,
            paths=InstallPaths(args.install_root, args.state_root, args.systemd_unit),
            enable_now=args.enable_now,
            refresh_only=args.refresh_only,
            factory_board=args.factory_board,
            )
    except BootstrapInstallError as exc:
        print(f"ppu-bootstrap-installer: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
