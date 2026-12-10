from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from .ppu_control_plane_fixture import staged_control_plane


ROOT = Path(__file__).resolve().parents[3]


def test_runtime_activation_helper_is_restart_server_only() -> None:
    source = (ROOT / "software/python/plasma_web/runtime_activation_helper.py").read_text(encoding="utf-8")
    assert '["systemctl", "restart", "plasma-server.service"]' in source
    assert 'required = {"operation", "expected_ppu_id", "quiesce_ttl_s"}' in source
    assert 'request.get("operation") != "restart_server"' in source
    assert "shell=True" not in source
    assert "service" not in 'required = {"operation", "expected_ppu_id", "quiesce_ttl_s"}'


def test_server_quiesce_and_execution_reservation_share_lock() -> None:
    source = (ROOT / "software/python/plasma_server/site_manager.py").read_text(encoding="utf-8")
    assert "with self._execution_lock:" in source
    assert "self._runtime_quiesce.active()" in source
    assert "def acquire_runtime_quiesce" in source
    assert "if self._execution_lease is not None" in source
    assert "PPU is quiesced for controlled runtime activation" in source


def test_gateway_activation_is_ppu_level_revision_bound_and_desired_write_guarded() -> None:
    gateway = (ROOT / "software/python/plasma_web/gateway_phase3.py").read_text(encoding="utf-8")
    controller = (ROOT / "software/python/plasma_web/runtime_activation.py").read_text(encoding="utf-8")
    site_configuration = (ROOT / "software/python/plasma_web/site_configuration.py").read_text(encoding="utf-8")
    assert 'SITE_RUNTIME_ACTIVATION_PATH = "/api/settings/sites/activation"' in gateway
    assert 'configuration["desired_runtime_revision"]' in gateway
    assert "activation_guard=site_configuration.runtime_activation_guard" in gateway
    assert "desired_runtime_revision" in controller
    assert "DESIRED_RUNTIME_REVISION_RE" in controller
    assert "with self.activation_guard():" in controller
    assert "RUNTIME_ACTIVATION_REVISION_CONFLICT" in controller
    assert "RUNTIME_ACTIVATION_IDENTITY_CONFLICT" in controller
    assert "def runtime_activation_guard" in site_configuration
    assert "Site desired configuration cannot change during runtime activation" in site_configuration


def test_manager_runtime_activation_relay_is_exact_allowlist_not_generic_proxy() -> None:
    source = (ROOT / "controller/manager/src/plasma_manager/server.py").read_text(encoding="utf-8")
    assert 'r"^/api/settings/sites/activation$"' in source
    assert 'r"^/api/settings/sites/.*$"' not in source
    assert "_managed_route_allowed" in source


def test_z2_installer_preserves_existing_desired_state_and_bounds_privilege() -> None:
    path = staged_control_plane() / "ppu-z2-installer.py"
    spec = importlib.util.spec_from_file_location("ppu_z2_p3", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    source = path.read_text(encoding="utf-8")
    assert 'if path == config_path and existing_config.existed:' in source
    assert "upgrade_preserves_existing_config" in source
    assert 'RUNTIME_ACTIVATION_SERVICE = "plasma-runtime-activation.service"' in source
    assert '"User=root"' in source
    assert '"Group=plasma"' in source
    assert '"RestrictAddressFamilies=AF_UNIX"' in source
    assert '"PartOf=plasma-web.service"' in source
    assert '"lifecycle_owner": "plasma-web.service"' in source
    assert '"scope": "restart-plasma-server-only"' in source
    assert 'systemctl("enable", "--now", RUNTIME_ACTIVATION_SERVICE)' not in source


def test_z2_verifier_accepts_p3_installer_evidence_and_checks_runtime_wiring() -> None:
    installer = (ROOT / "ps/utilities/install/ppu-z2-installer.py").read_text(encoding="utf-8")
    control = (ROOT / "utilities/plasmactl/backends/plasmactl-z2-ps").read_text(encoding="utf-8")

    assert 'site_state["runtime_apply_supported"] = True' in installer
    assert 'site_state["runtime_activation_socket"] = str(RUNTIME_ACTIVATION_SOCKET)' in installer
    assert 'site_state["server_control_socket"] = str(SERVER_CONTROL_SOCKET)' in installer
    assert '"lifecycle_owner": "plasma-web.service"' in installer
    assert '"scope": "restart-plasma-server-only"' in installer
    assert '"server_authoritative_quiesce": True' in installer
    assert '"quiesce_ttl_bounded": True' in installer

    assert "verify_p3_runtime_activation_contract" in control
    assert "install evidence must advertise bounded Site Desired Runtime activation" in control
    assert "site_desired_state.runtime_activation_socket" in control
    assert "site_desired_state.server_control_socket" in control
    assert "runtime_activation.lifecycle_owner" in control
    assert "runtime_activation.scope" in control
    assert "runtime_activation.server_authoritative_quiesce" in control
    assert "runtime_activation.quiesce_ttl_bounded" in control
    assert "plasma-runtime-activation.service is not active" in control
    assert "runtime activation helper socket must be mode 0660" in control
    assert "wait_runtime_readiness" in control
    assert "deadline = time.monotonic() + 30.0" in control
    assert "urllib.request.ProxyHandler({})" in control
    verify_start = control.index("verify_runtime() {")
    verify_body = control[verify_start:]
    assert "verify_runtime() {\n  require_root" in verify_body
    assert verify_body.index('readiness="$(wait_runtime_readiness "$base")"') < verify_body.index(
        "systemctl is-active --quiet plasma-server.service"
    )
    assert "Runtime apply is not claimed" not in control


def test_swpc_surrogate_reuses_p3_privilege_boundary_and_preserves_desired_state() -> None:
    installer = (ROOT / "scripts/swpc-z2like-ppu-install.sh").read_text(encoding="utf-8")
    control = (ROOT / "utilities/plasmactl/backends/plasmactl-swpc-z2like").read_text(encoding="utf-8")

    assert "preserving existing canonical Desired configuration" in installer
    assert "module.render_systemd_units(" in installer
    assert '"runtime_apply_supported": true' in installer
    assert '"upgrade_preserves_existing_config": true' in installer
    assert '"scope": "restart-plasma-server-only"' in installer
    assert "systemctl enable --now plasma-server.service plasma-web.service" in installer
    assert "systemctl enable --now plasma-runtime-activation.service" not in installer

    assert "verify_p3_activation_operational_contract" in control
    assert "plasma-runtime-activation.service is not active" in control
    assert "local Site Desired API is not operational" in control
    assert "Accept previously qualified surrogate evidence here" in control
    assert "verify_legacy_ingress_retired" in control
    assert "retired SWPC host ingress is still listening" in control


def test_release_workflows_ship_one_canonical_installer() -> None:
    z2 = (ROOT / ".github/workflows/z2-ps-release.yml").read_text(encoding="utf-8")
    ppu = (ROOT / ".github/workflows/ppu-release.yml").read_text(encoding="utf-8")
    for source in (z2, ppu):
        assert "ps/utilities/install/ppu-z2-installer.py" in source
        assert "cp scripts/ppu-z2-installer-core.py" not in source
        assert "python -m py_compile ps/utilities/install/ppu-z2-installer.py" in source
    assert 'cp ps/utilities/install/ppu-z2-installer.py "$root/scripts/ppu-z2-installer.py"' in z2
    assert 'test -f "$root/scripts/ppu-z2-installer.py"' in z2
    assert 'sha256sum "$(basename "$installer")"' in ppu
    assert "installer_core" not in ppu
    # #1433: retired installer-core must not return through any canonical
    # shipped, kit-verification or on-device Bootstrap execution path.
    assert not (ROOT / "scripts/ppu-z2-installer-core.py").exists()
    bootstrap_kit = (ROOT / "ps/bootstrap/ppu-bootstrap-kit.py").read_text(encoding="utf-8")
    bootstrap_service = (ROOT / "ps/bootstrap/ppu-bootstrap-service.py").read_text(encoding="utf-8")
    installer_source = (ROOT / "ps/utilities/install/ppu-z2-installer.py").read_text(encoding="utf-8")
    for source in (bootstrap_kit, bootstrap_service, installer_source):
        assert "ppu-z2-installer-core.py" not in source


# Evidence, dated development/handoff records and the normative AGENTS.md rule
# legitimately name the retired #1433 transition.
_RETIRED_LEGACY_CORE_HISTORY = ("docs/evidence/", "docs/development/", "AGENTS.md")
_RETIRED_LEGACY_CORE_TOKENS = ("ppu-z2-installer-core", "RETIRED_CONTROL_PLANE_FILES",
                               "LEGACY_INSTALLER_CORE", "783102b9e5521bbced4be4fb1f3f494bdcab299c")


def test_retired_legacy_installer_core_has_no_live_reference() -> None:
    """DSA-01 D07 anti-resurrection: the Kit no longer carries the pinned
    pre-#1433 core bytes and the Coordinator no longer retires them; no live
    source, workflow, test or current doc may bring them back."""
    import subprocess

    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True,
    ).stdout.decode().split("\0")
    this_file = Path(__file__).resolve().relative_to(ROOT).as_posix()
    offenders = []
    for relative in tracked:
        if not relative or relative == this_file or relative.startswith(_RETIRED_LEGACY_CORE_HISTORY):
            continue
        path = ROOT / relative
        if path.is_symlink() or not path.is_file():
            continue
        text = path.read_bytes().decode("utf-8", errors="ignore")
        for token in _RETIRED_LEGACY_CORE_TOKENS:
            if token in text:
                offenders.append(f"{relative}: {token}")
    assert offenders == []


def test_web_exposes_one_ppu_level_activation_action() -> None:
    component = (ROOT / "controller/web/app/engineering/ppu-runtime-activation.tsx").read_text(encoding="utf-8")
    route = (ROOT / "controller/web/app/api/manager/registry/[...path]/route.ts").read_text(encoding="utf-8")
    api = (ROOT / "controller/web/app/engineering/ppu-registry-api.ts").read_text(encoding="utf-8")
    assert "Activate Desired Configuration" in component
    assert "All-Site impact" in component
    assert "Server-authoritative admission gate" in component
    assert 'resource: "site-activation"' in route
    assert '"/api/settings/sites/activation"' in route
    assert "activateManagerPpuSiteDesired" in api


def test_p3_does_not_open_hardware_or_protocol_boundary() -> None:
    runtime = (ROOT / "scripts/ppu-runtime.py").read_text(encoding="utf-8")
    assert '"loads_fpga": False' in runtime
    assert '"accesses_pl": False' in runtime
    assert '"changes_target_power": False' in runtime
    assert '"programs_real_ic": False' in runtime
    assert "PROTOCOL_VERSION" not in (ROOT / "software/python/plasma_web/runtime_activation.py").read_text(encoding="utf-8")
