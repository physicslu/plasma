"""Host-only tests: one Bootstrap deployment endpoint, no SSH/Root/hardware."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from .ppu_control_plane_fixture import control_plane_or_script
from .ppu_owner_authorization_fixture import authorize, machine_id_file
from . import ppu_operation_state


def _runtime_request(paths, upload_id: str = "a" * 32) -> dict:
    """#1817 P1: a Runtime release also replaces the Root code closure, so it
    carries the paired owner's runtime.deploy operation over the exact bytes."""
    meta = bootstrap._upload_paths(paths, upload_id).meta
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text(json.dumps({"state": "committed", "sha256": "e" * 64}), encoding="utf-8")
    return {"upload_id": upload_id, "gateway_host": "127.0.0.1",
            "ppu_id": "ppu-01", "facility_id": "lab", "display_name": "PPU",
            "authorization": authorize(paths, "runtime.deploy", "e" * 64, upload_id)}

ROOT = Path(__file__).resolve().parents[3]


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename if "/" in filename else control_plane_or_script(filename))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bootstrap = _load("ppu_bootstrap_single_entry_gate1", "ppu-bootstrap-service.py")
coordinator = _load("ppu_bootstrap_single_coordinator_gate1", "ppu-bootstrap-deployment.py")
def test_console_ps_runtime_uses_existing_bootstrap_request_unchanged() -> None:
    request = {
        "upload_id": "a" * 32, "gateway_host": "127.0.0.1",
        "ppu_id": "ppu-01", "facility_id": "lab", "display_name": "PPU",
    }
    assert bootstrap._deployment_request(request) == request
    assert bootstrap._deployment_request({"kind": "ppu-runtime", **request}) == request


@pytest.mark.parametrize("kind,reason", [
    ("engineering-module", "ENGINEERING_INSTALL_NOT_QUALIFIED"),
    ("fpga-image", "FPGA_IMAGE_INSTALL_NOT_QUALIFIED"),
    ("root-shell", "UNKNOWN_DEPLOYMENT_KIND"),
])
def test_existing_api_rejects_unqualified_installers_before_mutation(kind: str, reason: str) -> None:
    with pytest.raises(bootstrap.BootstrapServiceError, match=reason):
        bootstrap._deployment_request({
            "kind": kind, "module": "wordport",
            "upload_id": "a" * 32,
        })


@pytest.mark.parametrize("module", ["wordport", "openocd-integration", "abtest"])
def test_planned_engineering_request_is_rejected_until_real_backend_is_qualified(
    module: str,
) -> None:
    with pytest.raises(bootstrap.BootstrapServiceError, match="ENGINEERING_INSTALL_NOT_QUALIFIED"):
        bootstrap._deployment_request({
            "kind": "engineering-module",
            "module": module,
            "upload_id": "a" * 32,
        })


def test_runtime_request_rejects_caller_selected_executable_and_provenance() -> None:
    for extra in (
        {"module": "abtest"},
        {"script": "run.py"},
        {"source_commit": "a" * 40},
        {"artifact_sha256": "f" * 64},
        {"api_transaction_id": "f" * 32},
    ):
        with pytest.raises(bootstrap.BootstrapServiceError, match="unsupported deployment fields"):
            bootstrap._deployment_request({
                "kind": "ppu-runtime", "upload_id": "a" * 32,
                "gateway_host": "127.0.0.1", "ppu_id": "ppu-01",
                "facility_id": "lab", "display_name": "PPU", **extra,
            })








def test_shared_transaction_artifacts_and_recovery_contract_preserved() -> None:
    paths = coordinator.DeploymentPaths()
    assert str(paths.lock).endswith("deployment.lock")
    assert str(paths.journal).endswith("deployment.json")
    assert bootstrap.COORDINATOR_SAFE_RESTART_STATES == coordinator.SAFE_RESTART_STATES
    assert "recovery_required" not in coordinator.SAFE_RESTART_STATES
    assert "runtime_active" in coordinator.SAFE_RESTART_STATES
    source = (ROOT / "ps/bootstrap/ppu-bootstrap-deployment.py").read_text()
    assert "fcntl.flock" in source and "LOCK_EX | fcntl.LOCK_NB" in source
    assert 'self.installer.verify_release(' in source
    assert 'self.installer.install_release(' in source
    assert '"rolled_back"' in source and '"recovery_required"' in source


def test_factory_recovery_path_remains_independent() -> None:
    factory = (ROOT / "ps/bootstrap/ppu-bootstrap-installer.py").read_text()
    root = (ROOT / "ps" / "root" / "z2" / "plasma-path2-root-entry").read_text()
    assert "plasma-bootstrap.service" in factory
    assert "download|test|restore" in root


def _coordinator_record(paths, state: str) -> Path:
    paths.state_root.mkdir(parents=True, exist_ok=True)
    record = paths.coordinator_journal
    record.write_text(json.dumps({
        "schema_version": 1, "transaction_id": "coord-tx-01",
        "sequence": 3, "state": state,
    }), encoding="utf-8")
    record.chmod(0o600)
    return record


@pytest.mark.parametrize("state", sorted(bootstrap.COORDINATOR_SAFE_RESTART_STATES))
def test_bootstrap_api_preflight_accepts_only_safe_coordinator_journal(tmp_path: Path, state: str) -> None:
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path))
    bootstrap._admit_coordinator_journal(paths)  # First install has no journal.
    _coordinator_record(paths, state)
    bootstrap._admit_coordinator_journal(paths)


@pytest.mark.parametrize("state", [
    "received", "verifying", "staging", "activating", "recovery_required", "unexpected",
])
def test_bootstrap_api_preflight_rejects_active_or_unsafe_coordinator_state(
    tmp_path: Path, state: str,
) -> None:
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path))
    record = _coordinator_record(paths, state)
    original = record.read_bytes()
    with pytest.raises(bootstrap.BootstrapServiceError, match="active, unknown or requires recovery"):
        bootstrap._admit_coordinator_journal(paths)
    assert record.read_bytes() == original  # Never rewrite the Coordinator journal.


def test_bootstrap_api_preflight_rejects_corrupt_or_untrusted_journal(tmp_path: Path) -> None:
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path))
    journal = _coordinator_record(paths, "runtime_active")
    journal.chmod(0o644)
    with pytest.raises(bootstrap.BootstrapServiceError, match="private regular file"):
        bootstrap._admit_coordinator_journal(paths)
    journal.chmod(0o600)
    journal.write_text("not json", encoding="utf-8")
    with pytest.raises(bootstrap.BootstrapServiceError, match="unreadable"):
        bootstrap._admit_coordinator_journal(paths)
    journal.write_text(" " * (bootstrap.MAX_COORDINATOR_JOURNAL_BYTES + 1), encoding="utf-8")
    with pytest.raises(bootstrap.BootstrapServiceError, match="oversized"):
        bootstrap._admit_coordinator_journal(paths)
    # A character-limited read can admit a journal exceeding the byte budget.
    multibyte_journal = {
        "schema_version": 1, "transaction_id": "x", "sequence": 1,
        "state": "runtime_active", "padding": "é" * (bootstrap.MAX_COORDINATOR_JOURNAL_BYTES // 2),
    }
    encoded = json.dumps(multibyte_journal, ensure_ascii=False).encode("utf-8")
    assert len(encoded) > bootstrap.MAX_COORDINATOR_JOURNAL_BYTES
    journal.write_bytes(encoded)
    with pytest.raises(bootstrap.BootstrapServiceError, match="oversized"):
        bootstrap._admit_coordinator_journal(paths)
    journal.write_text(json.dumps({"schema_version": 1, "transaction_id": "x", "sequence": 0,
                                   "state": "runtime_active"}), encoding="utf-8")
    with pytest.raises(bootstrap.BootstrapServiceError, match="identity is invalid"):
        bootstrap._admit_coordinator_journal(paths)
    journal.write_text(json.dumps({"schema_version": 1, "transaction_id": "x", "sequence": 1,
                                   "state": []}), encoding="utf-8")
    with pytest.raises(bootstrap.BootstrapServiceError, match="active, unknown or requires recovery"):
        bootstrap._admit_coordinator_journal(paths)
    journal.unlink()
    journal.symlink_to(tmp_path / "not-owned-journal")
    with pytest.raises(bootstrap.BootstrapServiceError, match="unavailable"):
        bootstrap._admit_coordinator_journal(paths)


def test_bootstrap_api_rejects_coordinator_recovery_before_queueing(tmp_path: Path) -> None:
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path))
    _coordinator_record(paths, "recovery_required")
    server = object.__new__(bootstrap.BootstrapHTTPServer)
    server.bootstrap_paths = paths
    ppu_operation_state.idle(server)
    server.deployment_thread = None
    server.mutation_lock = threading.RLock()
    request = _runtime_request(paths)
    with pytest.raises(bootstrap.BootstrapServiceError, match="requires recovery"):
        server.start_deployment(request)
    assert not paths.deployment_record.exists()  # No queued API transaction was created.


def _active_runtime_journal(paths, *, state="runtime_active", kind="ppu-runtime",
                            release_id="0.4.0-abcdef123456", tx="new-coord-tx",
                            api_id="f" * 32) -> Path:
    path = _coordinator_record(paths, state)
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(transaction_id=tx, kind=kind, release_id=release_id,
                api_transaction_id=api_id)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_host_only_api_coordinator_transaction_reconciliation(tmp_path: Path) -> None:
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path))
    _active_runtime_journal(paths)
    api_id = "f" * 32
    binding = bootstrap._reconcile_runtime_result(
        paths, api_transaction_id=api_id,
        previous_coordinator_id="old-coord-tx",
        runner_result={"result": "PASS", "kit_release_id": "0.4.0-abcdef123456"},
    )
    assert binding == {
        "api_transaction_id": api_id,
        "coordinator_transaction_id": "new-coord-tx",
        "coordinator_release_id": "0.4.0-abcdef123456",
        "coordinator_state": "runtime_active",
    }
    # The helper is read-only; the real worker separately persists the result.
    assert not paths.deployment_record.exists()


@pytest.mark.parametrize("override", [
    {"state": "recovery_required"},
    {"state": "activating"},
    {"kind": "engineering-module"},
    {"release_id": "wrong-release"},
    {"tx": "old-coord-tx"},
    {"api_id": "e" * 32},
    {"api_id": None},
])
def test_host_only_reconciliation_rejects_mismatched_journal(tmp_path: Path, override: dict) -> None:
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path))
    journal = _active_runtime_journal(paths, **override)
    before = journal.read_bytes()
    with pytest.raises(bootstrap.BootstrapServiceError, match="not reconciled"):
        bootstrap._reconcile_runtime_result(
            paths, api_transaction_id="f" * 32,
            previous_coordinator_id="old-coord-tx",
            runner_result={"result": "PASS", "kit_release_id": "0.4.0-abcdef123456"},
        )
    assert journal.read_bytes() == before


def test_host_only_reconciliation_rejects_missing_or_untrusted_evidence(tmp_path: Path) -> None:
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path))
    good_result = {"result": "PASS", "kit_release_id": "0.4.0-abcdef123456"}
    with pytest.raises(bootstrap.BootstrapServiceError, match="receipt is missing"):
        bootstrap._reconcile_runtime_result(
            paths, api_transaction_id="f" * 32,
            previous_coordinator_id=None, runner_result=good_result,
        )
    journal = _active_runtime_journal(paths)
    for api_id, result, message in [
        ("not-a-transaction", good_result, "transaction identity"),
        ("f" * 32, {"result": "FAIL", "kit_release_id": "0.4.0-abcdef123456"}, "prove success"),
        ("f" * 32, {"result": "PASS"}, "release identity"),
    ]:
        with pytest.raises(bootstrap.BootstrapServiceError, match=message):
            bootstrap._reconcile_runtime_result(
                paths, api_transaction_id=api_id,
                previous_coordinator_id=None, runner_result=result,
            )
    journal.chmod(0o644)
    with pytest.raises(bootstrap.BootstrapServiceError, match="private regular file"):
        bootstrap._reconcile_runtime_result(
            paths, api_transaction_id="f" * 32,
            previous_coordinator_id=None, runner_result=good_result,
        )


def _host_only_server(paths, runner):
    server = object.__new__(bootstrap.BootstrapHTTPServer)
    server.bootstrap_paths = paths
    ppu_operation_state.idle(server)
    server.deployment_thread = None
    server.mutation_lock = threading.RLock()
    server.deployment_runner = runner
    return server


def _submit_host_only_runtime(server, paths):
    response = server.start_deployment(_runtime_request(paths))
    assert response["owner_authorization"]["action"] == "runtime.deploy"
    assert server.deployment_thread is not None
    server.deployment_thread.join(timeout=5)
    assert not server.deployment_thread.is_alive()
    return response, bootstrap._deployment_api_record(paths)


def test_api_worker_persists_exact_coordinator_receipt(tmp_path: Path) -> None:
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path))
    handoff = []

    def runner(paths, upload_id, request):
        handoff.append(dict(request))
        assert upload_id == "a" * 32
        _active_runtime_journal(paths, api_id=request["api_transaction_id"])
        return {"result": "PASS", "kit_release_id": "0.4.0-abcdef123456"}

    server = _host_only_server(paths, runner)
    initial, completed = _submit_host_only_runtime(server, paths)
    assert initial["transaction_id"] == handoff[0]["api_transaction_id"]
    assert completed["state"] == "succeeded"
    assert completed["result"]["coordinator_receipt"] == {
        "api_transaction_id": initial["transaction_id"],
        "coordinator_transaction_id": "new-coord-tx",
        "coordinator_release_id": "0.4.0-abcdef123456",
        "coordinator_state": "runtime_active",
    }


def test_bootstrap_runner_passes_internal_api_id_to_verified_kit(tmp_path: Path, monkeypatch) -> None:
    kit_tool = tmp_path / "ppu-bootstrap-kit.py"
    kit_tool.write_text("# inert fixture", encoding="utf-8")
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path), kit_tool=kit_tool)
    upload = bootstrap._upload_paths(paths, "a" * 32)
    upload.meta.parent.mkdir(parents=True, exist_ok=True)
    upload.meta.write_text('{"state":"committed"}', encoding="utf-8")
    upload.committed.write_bytes(b"fixture")
    upload.sidecar.write_text("fixture", encoding="utf-8")
    commands = []

    def fake_run(argv, **kwargs):
        commands.append(list(argv))
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"result": "PASS", "kit_release_id": "v1"}),
        )

    monkeypatch.setattr(bootstrap.subprocess, "run", fake_run)
    request = {"api_transaction_id": "f" * 32, "gateway_host": "127.0.0.1",
               "ppu_id": "ppu-01", "facility_id": "lab", "display_name": "PPU"}
    assert bootstrap.run_deployment_subprocess(paths, "a" * 32, request)["result"] == "PASS"
    assert commands[0][commands[0].index("--api-transaction-id") + 1] == "f" * 32
    with pytest.raises(bootstrap.BootstrapServiceError, match="internal Bootstrap API transaction"):
        bootstrap.run_deployment_subprocess(paths, "a" * 32, {**request, "api_transaction_id": None})
    assert len(commands) == 1


@pytest.mark.parametrize("failure", ["missing", "wrong-api", "wrong-release", "stale-id", "exception"])
def test_api_worker_requires_recovery_on_unreconciled_result(tmp_path: Path, failure: str) -> None:
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path))
    if failure == "stale-id":
        _active_runtime_journal(paths, api_id=None)

    def runner(paths, upload_id, request):
        if failure == "exception":
            raise RuntimeError("engine exited after possible activation")
        if failure != "missing":
            _active_runtime_journal(
                paths,
                api_id=("e" * 32 if failure == "wrong-api" else request["api_transaction_id"]),
                release_id=("different-release" if failure == "wrong-release" else "0.4.0-abcdef123456"),
            )
        return {"result": "PASS", "kit_release_id": "0.4.0-abcdef123456"}

    server = _host_only_server(paths, runner)
    _, completed = _submit_host_only_runtime(server, paths)
    assert completed["state"] == "recovery_required"
    assert completed["error_code"] == "coordinator_result_unreconciled"
    assert completed["result"] is None
    # DPS-01: the unresolved outcome put the PPU in RECOVERY ...
    assert ppu_operation_state.state(paths) == "RECOVERY"
    with pytest.raises(bootstrap.BootstrapServiceError, match="OPERATION_STATE_RECOVERY"):
        server.start_deployment(_runtime_request(paths))
    # ... and the durable record still fences a normal deployment by itself.
    ppu_operation_state.publish(paths)
    with pytest.raises(bootstrap.BootstrapServiceError, match="requires explicit recovery"):
        server.start_deployment(_runtime_request(paths))


# --- verified pre-install refusal and installed-Bootstrap (#1722) kit compat ---

kit_tool = _load("ppu_bootstrap_kit_preinstall_gate1", "ppu-bootstrap-kit.py")
recovery = _load("ppu_bootstrap_preinstall_recovery_gate1", "tools/diagnostics/target/ppu-bootstrap-preinstall-recovery.py")
# The Bootstrap presumed installed on the Z2 before the DSA-01 transition (#1722).
INSTALLED_BOOTSTRAP_COMMIT = "bf7f6c57ff6e6c47820698b78483b864d4446b1f"


def _product_current(paths, target="releases/0.2.1-old"):
    current = paths.product_root / "current"
    current.parent.mkdir(parents=True, exist_ok=True)
    current.symlink_to(target)
    return current


@pytest.mark.parametrize("mutate", [None, "journal", "current"])
def test_api_worker_classifies_only_a_proven_preinstall_refusal_as_failed(tmp_path: Path, mutate):
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path), product_root=tmp_path / "opt")
    _coordinator_record(paths, "runtime_active")
    _product_current(paths)

    def runner(paths, upload_id, request):
        if mutate == "journal":  # claim of refusal, but the Coordinator moved
            _active_runtime_journal(paths, api_id=request["api_transaction_id"])
        if mutate == "current":
            (paths.product_root / "current").unlink()
            _product_current(paths, "releases/0.2.1-new")
        raise bootstrap.DeploymentNotExecuted("deployment kit refused before install: missing tooling")

    _, record = _submit_host_only_runtime(_host_only_server(paths, runner), paths)
    if mutate is None:
        assert (record["state"], record["error_code"]) == ("failed", "kit_preinstall_refused")
    else:
        assert (record["state"], record["error_code"]) == (
            "recovery_required", "coordinator_result_unreconciled")


def test_api_worker_keeps_any_other_engine_failure_recovery_required(tmp_path: Path):
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path), product_root=tmp_path / "opt")
    _coordinator_record(paths, "runtime_active")
    _product_current(paths)

    def runner(*_):
        raise bootstrap.BootstrapServiceError("deployment engine failed with exit 2: install broke")

    _, record = _submit_host_only_runtime(_host_only_server(paths, runner), paths)
    assert record["state"] == "recovery_required"


@pytest.mark.parametrize("journal_state,code,bound,expected", [
    ("verify_failed", "release_staging_refused", True, "failed"),
    ("rolled_back", "activation_failed_rolled_back", True, "failed"),
    ("verify_failed", "runtime_quiesce_denied", False, "recovery_required"),
    ("recovery_required", "deployment_failed", True, "recovery_required"),
    ("activating", None, True, "recovery_required"),
])
def test_api_worker_takes_terminal_failure_only_from_the_bound_coordinator_journal(
        tmp_path: Path, journal_state, code, bound, expected):
    """DEP-B B07-03: a refused or rolled-back Runtime update is a terminal
    failure, not an unknown outcome, only when the Coordinator journal written
    under its flock names THIS API transaction in a consistent terminal state."""
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path), product_root=tmp_path / "opt")
    _coordinator_record(paths, "runtime_active")
    _product_current(paths)

    def runner(paths, upload_id, request):
        journal = _active_runtime_journal(
            paths, state=journal_state,
            api_id=request["api_transaction_id"] if bound else "e" * 32)
        data = json.loads(journal.read_text(encoding="utf-8"))
        data["error_code"] = code
        journal.write_text(json.dumps(data), encoding="utf-8")
        raise bootstrap.BootstrapServiceError("deployment engine failed with exit 1")

    server = _host_only_server(paths, runner)
    _, record = _submit_host_only_runtime(server, paths)
    assert record["state"] == expected
    if expected == "failed":
        assert record["error_code"] == code
        assert record["result"]["coordinator_receipt"]["coordinator_state"] == journal_state
        assert record["result"]["coordinator_receipt"]["coordinator_transaction_id"] == "new-coord-tx"
    else:
        assert (record["error_code"], record["result"]) == ("coordinator_result_unreconciled", None)


@pytest.mark.parametrize("returncode,expected", [
    (3, "DeploymentNotExecuted"), (2, "BootstrapServiceError"), (1, "BootstrapServiceError")])
def test_runner_maps_only_kit_exit_3_to_not_executed(tmp_path: Path, monkeypatch, returncode, expected):
    tool = tmp_path / "ppu-bootstrap-kit.py"
    tool.write_text("# inert fixture", encoding="utf-8")
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path), kit_tool=tool)
    upload = bootstrap._upload_paths(paths, "a" * 32)
    upload.meta.parent.mkdir(parents=True, exist_ok=True)
    upload.meta.write_text('{"state":"committed"}', encoding="utf-8")
    upload.committed.write_bytes(b"fixture")
    upload.sidecar.write_text("fixture", encoding="utf-8")
    monkeypatch.setattr(bootstrap.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=returncode, stdout="refused"))
    request = {"api_transaction_id": "f" * 32, "gateway_host": "127.0.0.1",
               "ppu_id": "ppu-01", "facility_id": "lab", "display_name": "PPU"}
    with pytest.raises(Exception) as caught:
        bootstrap.run_deployment_subprocess(paths, "a" * 32, request)
    assert type(caught.value).__name__ == expected


def test_kit_tool_exit_3_only_when_verification_refused(tmp_path: Path, monkeypatch):
    args = ["deploy", str(tmp_path / "kit.tar.gz"), "--sidecar", str(tmp_path / "kit.sha256"),
            "--gateway-host", "127.0.0.1", "--ppu-id", "p", "--facility-id", "f"]

    def refuse(*_a, **_k):
        raise kit_tool.BootstrapKitError("Z2 PS kit is missing required deployment tooling")
    monkeypatch.setattr(kit_tool, "verify_kit", refuse)
    assert kit_tool.main(args) == kit_tool.EXIT_PREINSTALL_REFUSED == 3

    monkeypatch.setattr(kit_tool, "verify_kit", lambda *_a, **_k: object())

    def install_fails(*_a, **_k):
        raise kit_tool.BootstrapKitError("kit deployment failed with exit 1")
    monkeypatch.setattr(kit_tool, "install_verified_kit", install_fails)
    assert kit_tool.main(args) == 2  # tooling may have run: never "not executed"


def _installed_bootstrap_source(path: str) -> bytes | None:
    import subprocess as sp
    out = sp.run(["git", "-C", str(ROOT), "show", f"{INSTALLED_BOOTSTRAP_COMMIT}:{path}"],
                 capture_output=True, timeout=30)
    return out.stdout if out.returncode == 0 else None


KIT_SCRIPTS = ("plasmactl", "plasmactl-z2-ps", "ppu-bootstrap-deployment.py", "ppu-z2-installer.py",
               "ppu_package_units.py", "z2-python-runtime.py", "openocd-runtime.py",
               "ppu_runtime_local_readiness.py")


def _build_kit(base: Path, *, omit: str | None = None) -> tuple[Path, Path]:
    """The kit layout z2-ps-release.yml assembles (synthetic artifacts)."""
    import tarfile
    name = "plasma-z2-ps-kit-0.2.1-aaaaaaaaaaaa"
    root = base / name
    (root / "scripts").mkdir(parents=True)
    (root / "artifacts").mkdir()
    for script in KIT_SCRIPTS:
        if script == omit:
            continue
        source_path = (ROOT / "utilities/plasmactl/backends" / script) if script == "plasmactl-z2-ps" else (control_plane_or_script(script))
        (root / "scripts" / script).write_bytes(source_path.read_bytes())
    cli = root / "utilities/plasmactl/src/plasma_cli"
    cli.mkdir(parents=True)
    for source in (ROOT / "utilities/plasmactl/src/plasma_cli").glob("*.py"):
        (cli / source.name).write_bytes(source.read_bytes())
    for artifact in ("plasma-ppu-0.2.1-aaaaaaaaaaaa-linux-armv7l.tar.gz",
                     "plasma-python-3.12.13-linux-armv7l.tar.gz",
                     "plasma-openocd-0.12.0-aaaaaaaaaaaa-linux-armv7l.tar.gz"):
        (root / "artifacts" / artifact).write_bytes(artifact.encode())
        (root / "artifacts" / (artifact + ".sha256")).write_text(
            f"{hashlib.sha256(artifact.encode()).hexdigest()}  {artifact}\n")
    sums = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(root).as_posix()}"
            for p in sorted(root.rglob("*")) if p.is_file()]
    (root / "SHA256SUMS").write_text("\n".join(sums) + "\n")
    kit = base / f"{name}.tar.gz"
    with tarfile.open(kit, "w:gz") as tar:
        tar.add(root, arcname=name)
    sidecar = base / f"{name}.tar.gz.sha256"
    sidecar.write_text(f"{hashlib.sha256(kit.read_bytes()).hexdigest()}  {kit.name}\n")
    return kit, sidecar


def _tree_state(root: Path) -> dict[str, bytes | str]:
    return {p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else "dir")
            for p in sorted(root.rglob("*"))}


def test_installed_bootstrap_kit_tool_accepts_current_kit_and_refuses_missing_tooling_cleanly(
        tmp_path: Path, capsys):
    """Run the INSTALLED (#1722) kit tool against the current kit layout.

    D07: the Kit no longer carries the retired pre-#1433 installer core and the
    #1722 verifier never required it. TR-1 semantics: a kit missing required
    tooling (the shape a later Kit rename produces) is refused before any
    product mutation, exit 3 (recorded by the service as kit_preinstall_refused).
    """
    old_source = _installed_bootstrap_source("ps/bootstrap/ppu-bootstrap-kit.py")
    if old_source is None:
        pytest.skip("#1722 objects unavailable in this checkout")
    module_path = tmp_path / "installed_ppu_bootstrap_kit.py"
    module_path.write_bytes(old_source)
    spec = importlib.util.spec_from_file_location("installed_ppu_bootstrap_kit_1722", module_path)
    old = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = old
    try:
        spec.loader.exec_module(old)
        kit, sidecar = _build_kit(tmp_path / "current")
        verified = old.verify_kit(kit, sidecar=sidecar, extract_to=tmp_path / "x1")
        assert verified.plasmactl.name == "plasmactl"
        assert sorted(p.name for p in (verified.root / "scripts").iterdir()) == sorted(KIT_SCRIPTS)

        product = tmp_path / "opt"
        (product / "install").mkdir(parents=True)
        (product / "install/last-install.json").write_text('{"result":"PASS"}')
        before = _tree_state(product)
        kit, sidecar = _build_kit(tmp_path / "renamed", omit="z2-python-runtime.py")
        code = old.main(["deploy", str(kit), "--sidecar", str(sidecar), "--gateway-host", "127.0.0.1",
                         "--ppu-id", "z2", "--facility-id", "lab", "--product-root", str(product)])
        assert code == old.EXIT_PREINSTALL_REFUSED == 3
        assert "missing required deployment tooling" in capsys.readouterr().err
        assert _tree_state(product) == before
    finally:
        sys.modules.pop(spec.name, None)


def test_kit_launcher_routes_bootstrap_install_argv_unchanged_to_z2_backend(tmp_path: Path):
    """The Bootstrap runs `bash kit/scripts/plasmactl deploy z2-ps ...` (any version).

    Copy the kit layout the release workflow assembles and prove the Unified
    CLI launcher hands the exact argv to the kit's z2-ps backend, with no
    checkout, no bytecode written into the hash-pinned tree and System Python.
    """
    import subprocess as sp
    root = tmp_path / "plasma-z2-ps-kit-0.2.1-aaaaaaaaaaaa"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts/plasmactl").write_bytes((ROOT / "scripts/plasmactl").read_bytes())
    log = tmp_path / "argv.log"
    (root / "scripts/plasmactl-z2-ps").write_text(f'printf "%s\\n" "$@" > {log}\n')
    cli = root / "utilities/plasmactl/src/plasma_cli"
    cli.mkdir(parents=True)
    for source in (ROOT / "utilities/plasmactl/src/plasma_cli").glob("*.py"):
        (cli / source.name).write_bytes(source.read_bytes())
    argv = ["deploy", "z2-ps", "--release-artifact", "/k/a.tar.gz", "--release-sidecar",
            "/k/a.tar.gz.sha256", "--gateway-host", "192.168.2.99", "--ppu-id", "z2-hil",
            "--facility-id", "lab", "--display-name", "Plasma Z2 PS"]
    env = {"PATH": "/usr/bin:/bin"}
    result = sp.run(["bash", str(root / "scripts/plasmactl"), *argv], env=env,
                    capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == ["deploy", *argv[2:]]
    assert not list(root.rglob("__pycache__"))
    workflow = (ROOT / ".github/workflows/z2-ps-release.yml").read_text(encoding="utf-8")
    assert 'cp utilities/plasmactl/src/plasma_cli/*.py "$root/utilities/plasmactl/src/plasma_cli/"' in workflow
    assert "find scripts utilities artifacts docs -type f" in workflow
    kit_source = (ROOT / "ps/bootstrap/ppu-bootstrap-kit.py").read_text(encoding="utf-8")
    assert 'root / "utilities/plasmactl/src/plasma_cli/main.py"' in kit_source


def _recovery_lab(tmp_path: Path, *, error=None, journal_api="4f30ccc9101a4c7bbe146d36b0f80819"):
    import os
    state, product = tmp_path / "state", tmp_path / "opt"
    state.mkdir(mode=0o700)
    (product / "releases/0.2.1-783102b9e552").mkdir(parents=True)
    (product / "install").mkdir()
    (product / "assets").mkdir()
    (product / "current").symlink_to("/opt/plasma/releases/0.2.1-783102b9e552")
    (product / "install/last-install.json").write_text('{"result":"PASS"}')
    (product / "assets/active.json").write_text(json.dumps({"asset_set_sha256": "a" * 64}))
    old = 1_000_000.0
    for p in (product / "install/last-install.json", product / "releases/0.2.1-783102b9e552"):
        os.utime(p, (old, old))
    record = {"schema_version": 1, "transaction_id": "b" * 32, "state": "recovery_required",
              "upload_id": "c" * 32, "started_at_epoch_s": old + 10, "updated_at_epoch_s": old + 20,
              "error_code": "coordinator_result_unreconciled", "result": None,
              "error": error or ("deployment engine failed with exit 2: ppu-bootstrap-kit: "
                                 "Z2 PS kit is missing required deployment tooling\n")}
    (state / "deployment-api.json").write_text(json.dumps(record))
    (state / "deployment.json").write_text(json.dumps(
        {"transaction_id": "coord", "api_transaction_id": journal_api, "state": "asset_set_active"}))
    for name in ("deployment-api.json", "deployment.json"):
        (state / name).chmod(0o600)
    (state / "deployment.lock").write_text("")
    args = SimpleNamespace(
        transaction_id="b" * 32, allow_non_root_for_tests=True,
        expected_coordinator_sha256=hashlib.sha256((state / "deployment.json").read_bytes()).hexdigest(),
        expected_current_release="/opt/plasma/releases/0.2.1-783102b9e552",
        expected_active_asset_set_sha256="a" * 64)
    return state, product, args


def test_operator_recovery_records_confirmed_not_executed_failure(tmp_path: Path):
    state, product, args = _recovery_lab(tmp_path)
    original = (state / "deployment-api.json").read_bytes()
    receipt = recovery.recover(args, state_root=state, product_root=product,
                               is_active=lambda unit: False, now=lambda: 2_000_000.0)
    record = json.loads((state / "deployment-api.json").read_text())
    assert receipt["result"] == "RECOVERED" and receipt["install_executed"] is False
    assert (record["state"], record["error_code"]) == ("failed", "kit_preinstall_refused")
    assert record["transaction_id"] == "b" * 32 and record["result"] is None  # never "succeeded"
    assert record["operator_recovery"]["original_record_sha256"] == hashlib.sha256(original).hexdigest()
    backup = Path(record["operator_recovery"]["original_backup"])
    assert backup.read_bytes() == original and backup.stat().st_mode & 0o077 == 0
    assert bootstrap._deployment_api_record(bootstrap.ServicePaths(state_root=state))["state"] == "failed"
    # One-shot: a second run refuses and writes nothing.
    after = (state / "deployment-api.json").read_bytes()
    with pytest.raises(recovery.Refused, match="RECORD_STATE_NOT_ELIGIBLE"):
        recovery.recover(args, state_root=state, product_root=product, is_active=lambda unit: False)
    assert (state / "deployment-api.json").read_bytes() == after


@pytest.mark.parametrize("case,code", [
    ("service_running", "BOOTSTRAP_SERVICE_RUNNING"),
    ("journal_changed", "COORDINATOR_JOURNAL_CHANGED"),
    ("journal_names_tx", "COORDINATOR_NAMES_TRANSACTION"),
    ("other_error", "ERROR_NOT_KIT_VERIFY_REFUSAL"),
    ("install_failure_error", "ERROR_NOT_KIT_VERIFY_REFUSAL"),
    ("current_changed", "CURRENT_RELEASE_CHANGED"),
    ("new_release", "RELEASE_CREATED_AFTER_TRANSACTION"),
    ("install_after", "INSTALL_EVIDENCE_AFTER_TRANSACTION"),
    ("active_changed", "ACTIVE_ASSET_SET_CHANGED"),
    ("wrong_tx", "RECORD_TRANSACTION_MISMATCH"),
    ("lock_held", "COORDINATOR_LOCK_HELD"),
])
def test_operator_recovery_refuses_any_inconsistency_without_writing(tmp_path: Path, case, code):
    import fcntl, os
    error = {"other_error": "deployment engine failed with exit 1: something else",
             "install_failure_error": "deployment engine failed with exit 2: ppu-bootstrap-kit: "
                                      "kit deployment failed with exit 1: boom"}.get(case)
    state, product, args = _recovery_lab(
        tmp_path, error=error, journal_api=("b" * 32 if case == "journal_names_tx" else "4f30ccc9101a4c7bbe146d36b0f80819"))
    if case == "journal_names_tx":
        args.expected_coordinator_sha256 = hashlib.sha256((state / "deployment.json").read_bytes()).hexdigest()
    if case == "journal_changed":
        args.expected_coordinator_sha256 = "0" * 64
    if case == "current_changed":
        args.expected_current_release = "/opt/plasma/releases/0.2.1-other"
    if case == "new_release":
        (product / "releases/0.2.1-1224cb000618").mkdir()
    if case == "install_after":
        os.utime(product / "install/last-install.json", None)
    if case == "active_changed":
        args.expected_active_asset_set_sha256 = "d" * 64
    if case == "wrong_tx":
        args.transaction_id = "e" * 32
    holder = None
    if case == "lock_held":
        holder = os.open(state / "deployment.lock", os.O_RDWR)
        fcntl.flock(holder, fcntl.LOCK_EX)
    before = {p.name: p.read_bytes() for p in state.iterdir() if p.is_file()}
    try:
        with pytest.raises(recovery.Refused, match=code):
            recovery.recover(args, state_root=state, product_root=product,
                             is_active=lambda unit: case == "service_running")
    finally:
        if holder is not None:
            os.close(holder)
    assert {p.name: p.read_bytes() for p in state.iterdir() if p.is_file()} == before
    assert not (state / "operator-recovery").exists() or not any((state / "operator-recovery").iterdir())


OPENOCD_ERROR = ("deployment engine failed with exit 2: ppu-bootstrap-kit: kit deployment failed "
                 "with exit 2: [plasmactl z2-ps] installing verified Plasma-owned ARMv7 OpenOCD "
                 "runtime\nopenocd-runtime: existing OpenOCD runtime content does not match the "
                 "verified artifact\n\n")


def _openocd_lab(tmp_path: Path):
    """Record window [old+10, old+20]; a later, separate deployment ran at old+100."""
    import os
    state, product, args = _recovery_lab(tmp_path, error=OPENOCD_ERROR)
    later = 1_000_100.0
    (product / "releases/0.2.1-dd767b51182d").mkdir()
    for p in (product / "install/last-install.json", product / "releases/0.2.1-dd767b51182d"):
        os.utime(p, (later, later))
    return state, product, args


def test_operator_recovery_closes_a_pre_coordinator_openocd_refusal(tmp_path: Path):
    state, product, args = _openocd_lab(tmp_path)
    original = (state / "deployment-api.json").read_bytes()
    receipt = recovery.recover(args, state_root=state, product_root=product,
                               is_active=lambda unit: False, now=lambda: 2_000_000.0)
    record = json.loads((state / "deployment-api.json").read_text())
    assert receipt["result"] == "RECOVERED" and receipt["install_executed"] is False
    assert receipt["refusal_class"] == "openocd_runtime_mismatch_before_coordinator"
    assert (record["state"], record["error_code"]) == ("failed", "kit_preinstall_refused")
    assert record["result"] is None and record["error"] == OPENOCD_ERROR  # never "succeeded"
    assert Path(record["operator_recovery"]["original_backup"]).read_bytes() == original
    assert bootstrap._deployment_api_record(bootstrap.ServicePaths(state_root=state))["state"] == "failed"


@pytest.mark.parametrize("case,code", [
    ("install_in_window", "INSTALL_EVIDENCE_IN_TRANSACTION_WINDOW"),
    ("install_names_tx", "INSTALL_EVIDENCE_IN_TRANSACTION_WINDOW"),
    ("release_in_window", "RELEASE_CREATED_IN_TRANSACTION_WINDOW"),
    ("no_end", "RECORD_END_INVALID"),
    ("journal_names_tx", "COORDINATOR_NAMES_TRANSACTION"),
    ("other_openocd_text", "ERROR_NOT_KIT_VERIFY_REFUSAL"),
    ("service_running", "BOOTSTRAP_SERVICE_RUNNING"),
])
def test_openocd_refusal_recovery_refuses_without_writing(tmp_path: Path, case, code):
    import os
    state, product, args = _openocd_lab(tmp_path)
    record = json.loads((state / "deployment-api.json").read_text())
    if case == "install_in_window":
        os.utime(product / "install/last-install.json", (1_000_015.0, 1_000_015.0))
    if case == "install_names_tx":
        (product / "install/last-install.json").write_text(json.dumps({"api": "b" * 32}))
        os.utime(product / "install/last-install.json", (1_000_100.0, 1_000_100.0))
    if case == "release_in_window":
        (product / "releases/0.2.1-aaaaaaaaaaaa").mkdir()
        os.utime(product / "releases/0.2.1-aaaaaaaaaaaa", (1_000_012.0, 1_000_012.0))
    if case == "no_end":
        record["updated_at_epoch_s"] = None
    if case == "other_openocd_text":
        record["error"] = OPENOCD_ERROR.replace("[plasmactl z2-ps] installing", "[plasmactl z2-ps] x")
    if case in ("no_end", "other_openocd_text"):
        (state / "deployment-api.json").write_text(json.dumps(record))
    if case == "journal_names_tx":
        (state / "deployment.json").write_text(json.dumps(
            {"transaction_id": "coord", "api_transaction_id": "b" * 32, "state": "runtime_active"}))
        (state / "deployment.json").chmod(0o600)
        args.expected_coordinator_sha256 = hashlib.sha256(
            (state / "deployment.json").read_bytes()).hexdigest()
    before = {p.name: p.read_bytes() for p in state.iterdir() if p.is_file()}
    with pytest.raises(recovery.Refused, match=code):
        recovery.recover(args, state_root=state, product_root=product,
                         is_active=lambda unit: case == "service_running")
    assert {p.name: p.read_bytes() for p in state.iterdir() if p.is_file()} == before


def test_kit_verify_refusal_keeps_the_strict_since_start_rule(tmp_path: Path):
    import os
    state, product, args = _recovery_lab(tmp_path)
    os.utime(product / "install/last-install.json", (1_000_100.0, 1_000_100.0))  # after the window
    with pytest.raises(recovery.Refused, match="INSTALL_EVIDENCE_AFTER_TRANSACTION"):
        recovery.recover(args, state_root=state, product_root=product, is_active=lambda unit: False)


def _fpga_fenced_lab(tmp_path: Path, *, root_status="UNKNOWN"):
    """PR #1540: B3 FPGA download outcome uncertain; Root journal still UNKNOWN."""
    state, product, args = _recovery_lab(tmp_path)
    tx = "e" * 32
    (state / "deployment-api.json").write_text(json.dumps({
        "schema_version": 1, "transaction_id": tx, "state": "recovery_required",
        "upload_id": "c" * 32, "started_at_epoch_s": 1.0, "updated_at_epoch_s": 2.0,
        "error_code": "b3_install_outcome_unreconciled", "error": "BootstrapServiceError",
        "result": None, "fpga_load": True, "mode": "activate"}))
    (state / "deployment.json").write_text(json.dumps({
        "schema_version": 1, "transaction_id": "coord-1", "state": "recovery_required",
        "sequence": 7, "started_at_epoch_s": 1.0, "updated_at_epoch_s": 2.0,
        "release_artifact": "/x.tar.gz", "kind": "bundle", "api_transaction_id": tx,
        "error_code": "b3_fpga_download_outcome_uncertain", "error_message": "OSError",
        "asset_activation_fpga": True,
        "asset_activation_previous": {"asset_set_sha256": "a" * 64, "generation": 29}}))
    root = tmp_path / "fpga-deployment-state.json"
    root.write_text(json.dumps({"status": root_status}))
    for path in (state / "deployment-api.json", state / "deployment.json", root):
        path.chmod(0o600)
    args.transaction_id = tx
    args.expected_coordinator_sha256 = hashlib.sha256((state / "deployment.json").read_bytes()).hexdigest()
    return state, product, args, root


def test_fpga_fenced_recovery_closes_both_records_as_failure(tmp_path: Path):
    state, product, args, root = _fpga_fenced_lab(tmp_path)
    receipt = recovery.recover_fpga_download(
        args, state_root=state, product_root=product, root_journal=root,
        is_active=lambda unit: False, now=lambda: 3.0)
    assert receipt["result"] == "RECOVERED" and receipt["fpga_recovery"] == "ROOT_RESTORE_REQUIRED"
    api = json.loads((state / "deployment-api.json").read_text())
    assert (api["state"], api["error_code"]) == ("failed", "fpga_download_failed_root_fenced")
    assert api["result"] is None
    journal = json.loads((state / "deployment.json").read_text())
    assert (journal["state"], journal["sequence"]) == ("verify_failed", 8)
    # The real Coordinator reader accepts it and no longer blocks new transactions.
    deployment = _load("ppu_bootstrap_deployment_fpga_fenced", "ppu-bootstrap-deployment.py")
    record = deployment.Journal(state / "deployment.json").read()
    assert record.state in deployment.SAFE_RESTART_STATES
    assert sorted(p.name for p in (state / "operator-recovery").iterdir()) == [
        "e" * 32 + "-deployment-api.json.orig", "e" * 32 + "-deployment.json.orig"]
    with pytest.raises(recovery.Refused, match="RECORD_STATE_NOT_ELIGIBLE"):
        recovery.recover_fpga_download(args, state_root=state, product_root=product,
                                       root_journal=root, is_active=lambda unit: False)


@pytest.mark.parametrize("case,code", [
    ("root_recovered", "ROOT_FENCE_NOT_UNKNOWN"),
    ("active_changed", "ACTIVE_ASSET_SET_CHANGED"),
    ("journal_changed", "COORDINATOR_JOURNAL_CHANGED"),
    ("service_running", "BOOTSTRAP_SERVICE_RUNNING"),
    ("preinstall_record", "RECORD_STATE_NOT_ELIGIBLE"),
])
def test_fpga_fenced_recovery_refuses_without_writing(tmp_path: Path, case, code):
    state, product, args, root = _fpga_fenced_lab(
        tmp_path, root_status="RECOVERY" if case == "root_recovered" else "UNKNOWN")
    if case == "active_changed":
        (product / "assets/active.json").write_text(json.dumps({"asset_set_sha256": "f" * 64}))
    if case == "journal_changed":
        args.expected_coordinator_sha256 = "0" * 64
    if case == "preinstall_record":
        record = json.loads((state / "deployment-api.json").read_text())
        record.update(error_code="coordinator_result_unreconciled", fpga_load=False)
        (state / "deployment-api.json").write_text(json.dumps(record))
    before = {p.name: p.read_bytes() for p in state.iterdir() if p.is_file()}
    with pytest.raises(recovery.Refused, match=code):
        recovery.recover_fpga_download(
            args, state_root=state, product_root=product, root_journal=root,
            is_active=lambda unit: case == "service_running")
    assert {p.name: p.read_bytes() for p in state.iterdir() if p.is_file()} == before


@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("held", [True, False])
def test_interrupted_api_closes_only_exact_unlocked_coordinator_failure(tmp_path, bound, held):
    import fcntl
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path))
    paths.state_root.mkdir()
    tx = "a" * 32
    bootstrap._atomic_json(paths.deployment_record, {
        "schema_version": 1, "state": "running", "transaction_id": tx,
        "upload_id": "b" * 32, "error": None, "result": None})
    bootstrap._atomic_json(paths.coordinator_journal, {
        "schema_version": 1, "sequence": 1, "kind": "ppu-runtime",
        "transaction_id": "coord", "api_transaction_id": tx if bound else "c" * 32,
        "state": "rolled_back", "error_code": "activation_failed_rolled_back"})
    paths.coordinator_lock.touch(mode=0o600)
    with paths.coordinator_lock.open("rb") as lock:
        if held:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        record = bootstrap._recover_interrupted_api_deployment(paths)
    assert record["state"] == ("failed" if bound and not held else "recovery_required")
    if bound and not held:
        assert record["result"]["coordinator_receipt"]["api_transaction_id"] == tx


@pytest.mark.parametrize("phase", ["queued", "running"])
@pytest.mark.parametrize("changed", ["journal", "current", None])
def test_interrupted_before_worker_only_closes_unchanged_queued_record(tmp_path, phase, changed):
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path), product_root=tmp_path / "opt")
    paths.state_root.mkdir()
    tx = "a" * 32
    prior = bootstrap._file_sha256(paths.coordinator_journal)
    bootstrap._atomic_json(paths.deployment_record, {
        "schema_version": 1, "state": phase, "transaction_id": tx,
        "upload_id": "b" * 32, "previous_coordinator_sha256": prior,
        "previous_current_target": None, "result": None})
    if changed == "journal":
        _coordinator_record(paths, "runtime_active")
    elif changed == "current":
        _product_current(paths)
    result = bootstrap._recover_interrupted_api_deployment(paths)
    assert result["state"] == ("failed" if phase == "queued" and changed is None else "recovery_required")


@pytest.mark.parametrize("phase", ["staging", "verified", "recovery_required", "verify_failed"])
def test_os_phase_never_proves_runtime_completion_or_safe_failure(tmp_path, phase):
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path))
    paths.state_root.mkdir()
    tx = "a" * 32
    bootstrap._atomic_json(paths.deployment_record, {
        "schema_version": 1, "state": "running", "transaction_id": tx,
        "upload_id": "b" * 32, "result": None})
    bootstrap._atomic_json(paths.coordinator_journal, {
        "schema_version": 1, "sequence": 1, "kind": "ppu-runtime",
        "module": "os-provisioning", "transaction_id": "coord",
        "api_transaction_id": tx, "state": phase, "error_code": "os_provisioning_mutation_unverified"})
    paths.coordinator_lock.touch(mode=0o600)
    assert bootstrap._coordinator_safe_failure(paths, tx, None) is None
    assert bootstrap._recover_interrupted_api_deployment(paths)["state"] == "recovery_required"


# --- Free space before a Runtime Kit is installed (#2050) --------------------

GIB = 1024 ** 3
NESTED = 300_000


def _packed(name: str) -> bytes:
    """An artifact that unpacks to ``NESTED`` bytes, the same bytes every time."""
    import gzip
    import io
    import tarfile
    raw = io.BytesIO()
    with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as packed, tarfile.open(fileobj=packed, mode="w") as tar:
        info = tarfile.TarInfo(name + "/file")
        info.size = NESTED
        tar.addfile(info, io.BytesIO(bytes(NESTED)))
    return raw.getvalue()


@pytest.fixture
def real_kit(tmp_path, monkeypatch):
    """A Kit that verifies. Nothing is installed: the tooling call is counted."""
    from .test_ppu_bootstrap_core import _factory_kit
    kit, sidecar = _factory_kit(tmp_path / "kit", _packed)
    installed = []
    monkeypatch.setattr(kit_tool, "install_verified_kit",
                        lambda *a, **k: installed.append(1) or {"result": "PASS"})
    product = tmp_path / "opt/plasma"
    args = ["deploy", str(kit), "--sidecar", str(sidecar), "--gateway-host", "127.0.0.1",
            "--ppu-id", "p", "--facility-id", "f", "--product-root", str(product)]
    return SimpleNamespace(args=args, installed=installed, product=product,
                           unpacked=kit_tool._unpacked_size(kit))


def _free(monkeypatch, value):
    def usage(_path):
        if isinstance(value, Exception):
            raise value
        return SimpleNamespace(free=value)
    monkeypatch.setattr("shutil.disk_usage", usage)


def _storage_line(output: str) -> dict:
    line = next(x for x in output.splitlines() if x.startswith(kit_tool.PREINSTALL_REFUSAL_PREFIX))
    return json.loads(line.removeprefix(kit_tool.PREINSTALL_REFUSAL_PREFIX))


def test_a_kit_is_installed_only_with_its_real_size_and_the_reserve_free(real_kit, monkeypatch, capsys):
    needed = 2 * 3 * NESTED + GIB                      # each artifact: once temporary, once installed
    _free(monkeypatch, needed)
    assert kit_tool.main(real_kit.args) == 0 and real_kit.installed == [1]
    capsys.readouterr()
    for free, code, required in ((needed - 1, "INSTALL_STORAGE_INSUFFICIENT", needed),
                                 (real_kit.unpacked + GIB - 1, "INSTALL_STORAGE_INSUFFICIENT",
                                  real_kit.unpacked + GIB),       # not even room to unpack the Kit
                                 (OSError("no answer"), "INSTALL_STORAGE_UNKNOWN", real_kit.unpacked + GIB)):
        _free(monkeypatch, free)
        assert kit_tool.main(real_kit.args) == kit_tool.EXIT_PREINSTALL_REFUSED
        line = _storage_line(capsys.readouterr().out)
        assert (line["component"], line["mutation"], line["code"], line["required_bytes"]) == (
            "storage", False, code, required)
        assert line["free_bytes"] == (None if isinstance(free, Exception) else free)
    assert real_kit.installed == [1] and not real_kit.product.exists()


@pytest.mark.parametrize("where", ["mkdtemp", "copyfileobj"])
def test_a_full_disk_while_a_kit_is_unpacked_is_a_preinstall_refusal(real_kit, monkeypatch, capsys, where):
    def full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr({"mkdtemp": "tempfile.mkdtemp", "copyfileobj": "shutil.copyfileobj"}[where], full)
    assert kit_tool.main(real_kit.args) == kit_tool.EXIT_PREINSTALL_REFUSED
    assert "No space left on device" in capsys.readouterr().err and not real_kit.installed


def test_the_record_keeps_the_storage_reason_of_a_refused_kit(real_kit, tmp_path, monkeypatch, capsys):
    """The real Kit answer through the real runner and worker."""
    _free(monkeypatch, 5)
    assert kit_tool.main(real_kit.args) == 3
    output = capsys.readouterr()
    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap", machine_id_path=machine_id_file(tmp_path),
                                   product_root=tmp_path / "opt", kit_tool=tmp_path / "ppu-bootstrap-kit.py")
    paths.kit_tool.write_text("# inert fixture", encoding="utf-8")
    _coordinator_record(paths, "runtime_active")
    _product_current(paths)
    monkeypatch.setattr(bootstrap.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=3, stdout=output.out + output.err))

    def runner(paths, upload_id, request):
        upload = bootstrap._upload_paths(paths, upload_id)
        upload.committed.write_bytes(b"fixture")
        upload.sidecar.write_text("fixture", encoding="utf-8")
        return bootstrap.run_deployment_subprocess(paths, upload_id, request)

    server = _host_only_server(paths, runner)
    _, record = _submit_host_only_runtime(server, paths)
    assert (record["state"], record["error_code"]) == ("failed", "kit_preinstall_refused")
    assert record["result"]["storage"] == {
        "code": "INSTALL_STORAGE_INSUFFICIENT", "free_bytes": 5, "required_bytes": real_kit.unpacked + GIB,
        "path": record["result"]["storage"]["path"]}
    # No recovery is needed: the next deployment is accepted.
    ppu_operation_state.publish(paths)
    server.deployment_runner = lambda paths, upload_id, request: (
        _active_runtime_journal(paths, api_id=request["api_transaction_id"]),
        {"result": "PASS", "kit_release_id": "0.4.0-abcdef123456"})[1]
    assert _submit_host_only_runtime(server, paths)[1]["state"] == "succeeded"


@pytest.mark.parametrize("message,storage", [
    ('{"code": "INSTALL_STORAGE_INSUFFICIENT", "free_bytes": 5, "required_bytes": 9, "path": "/opt/plasma"}', True),
    ("B3_EXISTING_FILE_MISMATCH", False), (None, False), ("[1]", False), ('{"code": "OTHER"}', False)])
def test_a_refused_bundle_installation_is_a_known_failure_with_its_reason(message, storage):
    assert bool(bootstrap._storage_detail(message)) is storage
