"""Deployment/maintenance routing and execution-path neutrality (host-only).

Backends are stand-in scripts that record their argv; no install, deploy,
restart, systemd, sudo, SSH, Z2 or GitHub interaction happens here.
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from plasma_cli import operations
from plasma_cli.main import main

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "plasma_cli"
REPO = Path(__file__).resolve().parents[3]

ENV_FOR = {
    "integration": "PLASMACTL_INTEGRATION_BACKEND",
    "integration-verify": "PLASMACTL_VERIFY_BACKEND",
    "local-control-station": "PLASMA_LOCAL_CONTROL_STATION_BACKEND",
    "swpc-z2like": "PLASMA_SWPC_Z2LIKE_BACKEND",
    "swpc-z2like-bootstrap": "PLASMA_SWPC_Z2LIKE_BOOTSTRAP_BACKEND",
    "z2-ps": "PLASMA_Z2_PS_BACKEND",
}


@pytest.fixture
def backends(tmp_path, monkeypatch):
    """Recording backends; integration also exposes library functions."""
    log = tmp_path / "calls.jsonl"
    for name, env in ENV_FOR.items():
        script = tmp_path / f"{name}.sh"
        body = (
            f'record() {{ python3 -c \'import json,sys;open("{log}","a").write('
            'json.dumps(sys.argv[1:])+"\\n")\' "$@"; }\n'
        )
        if name == "integration":
            body += "".join(
                f'{fn}() {{ record integration {fn} "$@"; }}\n'
                for fn in ("install_services", "deploy", "show_status", "restart_services",
                           "show_logs", "update_code", "run_tests", "restart_web_console",
                           "start_services", "stop_services", "show_ports"))
            body += 'repo=/nonexistent\nbash() { record integration bash "$@"; }\n'
            body += '[[ "${PLASMACTL_LIB_ONLY:-0}" == 1 ]] && return 0\n'
        body += f'record {name} "$@"\n'
        script.write_text(body)
        monkeypatch.setenv(env, str(script))
    monkeypatch.setenv("PLASMA_CLI_BACKEND_DIR", str(tmp_path))

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return calls


@pytest.mark.parametrize(("argv", "expected"), [
    (["install", "local-control-station", "--ppu-endpoint", "http://10.0.0.2:18080"],
     ["local-control-station", "install", "--ppu-endpoint", "http://10.0.0.2:18080"]),
    (["deploy", "local-control-station"], ["local-control-station", "deploy"]),
    (["verify", "local-control-station"], ["local-control-station", "verify"]),
    (["status", "local-control-station"], ["local-control-station", "status"]),
    (["logs", "local-control-station"], ["local-control-station", "logs"]),
    (["restart", "local-control-station"], ["local-control-station", "restart"]),
    (["install", "z2-ps", "--release-artifact", "r.tgz", "--gateway-host", "192.168.2.99"],
     ["z2-ps", "install", "--release-artifact", "r.tgz", "--gateway-host", "192.168.2.99"]),
    (["deploy", "z2-ps", "--release-artifact", "r.tgz"], ["z2-ps", "deploy", "--release-artifact", "r.tgz"]),
    (["verify", "z2-ps"], ["z2-ps", "verify"]),
    (["status", "z2-ps"], ["z2-ps", "status"]),
    (["logs", "z2-ps"], ["z2-ps", "logs"]),
    (["verify", "swpc-z2like"], ["swpc-z2like", "verify"]),
    (["bootstrap-sites", "swpc-z2like"], ["swpc-z2like-bootstrap"]),
    (["install"], ["integration", "install_services"]),
    (["deploy"], ["integration", "deploy"]),
    (["status"], ["integration", "show_status"]),
    (["restart"], ["integration", "restart_services"]),
    (["logs"], ["integration", "show_logs", "all"]),
    (["logs", "web"], ["integration", "show_logs", "web"]),
    (["update"], ["integration", "update_code"]),
    (["verify", "fleet"], ["integration-verify", "fleet"]),
    (["verify"], ["integration-verify"]),
    (["test"], ["integration", "run_tests"]),
    (["restart-web"], ["integration", "restart_web_console"]),
    (["update-and-restart"], ["integration", "deploy"]),
])
def test_profile_commands_delegate_to_existing_backend(backends, argv, expected):
    assert main(argv) == 0
    assert backends() == [expected]


@pytest.mark.parametrize("argv", [
    ["restart", "z2-ps"],             # Coordinator-owned: no out-of-band restart
    ["restart", "swpc-z2like"],
    ["logs", "swpc-z2like"],
    ["install", "z2like-demo"],       # retired by #1481
    ["deploy", "z2"],                 # reserved, never an alias
    ["status", "z2-ps", "--extra"],
    ["install", "integration", "--x"],
    ["bootstrap-sites", "z2-ps"],
    ["update", "integration"],
])
def test_unsupported_or_unsafe_operations_fail_closed_without_backend(backends, argv):
    assert main(argv) == 1
    assert backends() == []


def test_standalone_install_without_checkout_refuses_deployment(monkeypatch, capsys):
    for env in [*ENV_FOR.values(), "PLASMA_CLI_BACKEND_DIR"]:
        monkeypatch.delenv(env, raising=False)
    assert main(["deploy", "local-control-station"]) == 1
    assert "not available on this host" in capsys.readouterr().err


def test_backend_failure_exit_code_is_preserved(backends, tmp_path, monkeypatch):
    failing = tmp_path / "fail.sh"
    failing.write_text("exit 7\n")
    monkeypatch.setenv("PLASMA_Z2_PS_BACKEND", str(failing))
    assert main(["verify", "z2-ps"]) == 7


# --- execution-path neutrality ------------------------------------------------

FORBIDDEN = ("path2", "path3", "GITHUB_", "RUNNER_", "P2HW", "systemctl", "sudo",
             "journalctl", "ssh", "192.168.", "plasma-engineering-claims")


def test_cli_core_has_no_execution_path_runner_or_platform_coupling():
    for source in PACKAGE.glob("*.py"):
        text = source.read_text()
        tree = ast.parse(text)
        for node in ast.walk(tree):  # judge executable code, not prose
            body = getattr(node, "body", None)
            if isinstance(body, list) and body and isinstance(body[0], ast.Expr) \
                    and isinstance(body[0].value, ast.Constant):
                body.pop(0)
        code = ast.unparse(tree).lower()
        for token in FORBIDDEN:
            assert token.lower() not in code, (source.name, token)
        imports = {alias.name.split(".")[0]
                   for node in ast.walk(ast.parse(text))
                   if isinstance(node, (ast.Import, ast.ImportFrom))
                   for alias in getattr(node, "names", [])}
        modules = {node.module.split(".")[0] for node in ast.walk(ast.parse(text))
                   if isinstance(node, ast.ImportFrom) and node.module}
        assert not ({"ppu_path2_hardware_baseline", "plasma_development_dispatch",
                     "plasma_engineering_hil"} & (imports | modules)), source.name


@pytest.mark.parametrize("environment", [
    {},
    {"GITHUB_ACTIONS": "true", "GITHUB_RUN_ATTEMPT": "2", "RUNNER_TEMP": "/tmp"},
    {"PLASMA_EXECUTION_PATH": "path3-codex", "CODEX_SANDBOX": "workspace-write"},
])
def test_same_cli_behaviour_under_any_execution_environment(environment, tmp_path):
    """Path 2, Path 3 and a plain Controller run the identical code path."""
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(PACKAGE.parent), **environment}
    image = tmp_path / "fw.bin"
    image.write_bytes(b"x")
    run = subprocess.run(
        [sys.executable, "-m", "plasma_cli.main", "program", "submit", "--manager-url",
         "http://127.0.0.1:9", "--timeout", "1", "--icpn", "X", "--target", "z2:1",
         "--image", str(image), "--journal", str(tmp_path / "j.json")],
        env=env, capture_output=True, text=True, check=False)
    assert run.returncode == 4, run.stderr
    assert json.loads(run.stdout)["submission"] == "NOT_SUBMITTED"


def test_bootstrap_transport_remains_execution_path_neutral():
    neutral = (REPO / "scripts/ppu_bootstrap_transport.py").read_text()
    assert "path2" not in neutral.lower() and "GITHUB_" not in neutral


# Source ownership: nine canonical backends and zero legacy entry paths.
@pytest.mark.parametrize("name", [
    "plasmactl-integration",
    "plasmactl-local-control-station",
    "plasmactl-swpc-z2like",
    "plasmactl-swpc-z2like-bootstrap-sites",
    "plasmactl-swpc-z2like-managed-ingress",
    "plasmactl-swpc-z2like-orchestrator",
    "plasmactl-swpc-z2like-programming",
    "plasmactl-verify",
    "plasmactl-z2-ps",
])
def test_no_legacy_backend_path_after_migration(name):
    canonical = REPO / "utilities" / "plasmactl" / "backends" / name
    legacy = REPO / "scripts" / name
    assert canonical.is_file()
    assert not legacy.exists()
    assert not legacy.is_symlink()


def test_launcher_points_at_canonical_backend_directory():
    launcher = (REPO / "scripts/plasmactl").read_text()
    assert 'backend_root="$repo_root/utilities/plasmactl/backends"' in launcher
    assert 'PLASMA_CLI_BACKEND_DIR="$backend_root"' in launcher


def test_integration_install_uses_operator_launcher_not_backend():
    integration = (REPO / "utilities/plasmactl/backends/plasmactl-integration").read_text()
    assert 'ln -sfn "$repo/scripts/plasmactl" "$bin_dir/plasmactl"' in integration
    assert 'PLASMACTL_DEPLOY_REEXEC=1 exec "$repo/scripts/plasmactl" deploy' in integration


def test_hil_programming_execs_canonical_checkout_harness(tmp_path, monkeypatch):
    harness = tmp_path / operations.HIL_HARNESS
    harness.parent.mkdir(parents=True)
    harness.write_text("")
    monkeypatch.setenv("PLASMACTL_WRAPPER", str(tmp_path / "scripts" / "plasmactl"))
    monkeypatch.setenv("PLASMA_CLI_BACKEND_DIR", str(tmp_path / "backends"))
    seen = []
    monkeypatch.setattr(operations.os, "execvp", lambda *call: seen.append(call))
    main(["hil", "programming", "--profile", "bluepill-ab"])
    assert seen == [("python3", ["python3", str(harness),
                                 "--profile", "bluepill-ab"])]


@pytest.mark.parametrize("launcher", [None, "kit"])
def test_hil_programming_refuses_without_launcher_or_harness(launcher, tmp_path, monkeypatch,
                                                             capsys):
    """A wheel has no launcher; a Z2 kit's scripts/ does not ship the SWPC harness."""
    monkeypatch.delenv("PLASMACTL_WRAPPER", raising=False)
    if launcher:
        monkeypatch.setenv("PLASMACTL_WRAPPER", str(tmp_path / "plasmactl"))
    monkeypatch.setattr(operations.os, "execvp", lambda *call: pytest.fail("must not exec"))
    assert main(["hil", "programming"]) != 0
    assert "hil programming" in capsys.readouterr().err


def test_launcher_resolves_existing_hil_harness():
    run = subprocess.run([str(REPO / "scripts/plasmactl"), "hil", "programming", "--help"],
                         capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stderr
    assert "--execute" in run.stdout


@pytest.fixture
def remote_update(tmp_path, monkeypatch):
    """DPS-01: the CLI signs straight to the PPU Bootstrap through the
    Controller library; the fake stands at that library's (status, payload)
    boundary, so the CLI's own refused/unknown mapping is exercised."""
    import base64
    import hashlib
    kit = tmp_path / "kit.tar.gz"
    kit.write_bytes(b"qualified component bytes")
    digest = hashlib.sha256(kit.read_bytes()).hexdigest()
    config = tmp_path / "manager.yaml"
    upload_id, tx = "a" * 32, "b" * 32
    calls, chunks, now = [], bytearray(), [0.0]
    record = {"transaction_id": tx, "upload_id": upload_id, "state": "succeeded"}
    control = {"lose_chunk": False, "lose_deploy": False, "lose_activate": False,
               "operation_state": "IDLE", "authentication": "PROVEN", "refuse": None,
               "chunk_malformed": False, "state": "succeeded", "wrong_transaction": False}

    class Coordinator:
        def status(self, alias):
            calls.append(("GET", "status", None))
            observed = dict(record, state=control["state"])
            if control["wrong_transaction"]:
                observed["transaction_id"] = "c" * 32
            device_id = "ppu-device-" + "a" * 24
            result = {"ok": True, "ppu_alias": alias,
                      "pairing": {"authentication": control["authentication"],
                                  "ppu_class": "physical", "device_id": device_id},
                      "bootstrap": {"deployment": observed, "identity": {"device_id": device_id},
                                    "operation": {"operation_state": control["operation_state"]}}}
            if "runtime_deployment" in control:
                result["bootstrap"]["runtime_deployment"] = control["runtime_deployment"]
            return result

        def create_upload(self, alias, body):
            if control.get("upload_preflight_refused"):
                return 409, {"ok": False, "error": {"code": "PPU_INTERFACE_CONTRACT_INCOMPATIBLE"}}
            calls.append(("POST", "uploads", body))
            if control["refuse"] is not None:
                return 409, {"ok": False, "error": "operation_state_refused",
                             "code": control["refuse"]}
            return 201, {"ok": True, "upload": {"upload_id": upload_id}}

        def append_chunk(self, alias, upload, body):
            calls.append(("POST", "chunks", body))
            raw = base64.b64decode(body["data_base64"])
            assert upload == upload_id and hashlib.sha256(raw).hexdigest() == body["sha256"]
            if body["offset"] == len(chunks):
                chunks.extend(raw)
            else:
                assert body["offset"] == len(chunks) - len(raw)
                assert bytes(chunks[body["offset"]:]) == raw
            if control["lose_chunk"]:
                control["lose_chunk"] = False
                raise OSError("lost chunk answer")
            return 200, {"ok": True, "upload": {"upload_id": upload_id,
                         "received_bytes": 999 if control["chunk_malformed"] else len(chunks)}}

        def commit_upload(self, alias, upload):
            calls.append(("POST", "commit", None))
            return 200, {"ok": True, "upload": {"upload_id": upload_id, "state": "committed",
                                                "sha256": digest}}

        def start_deployment(self, alias, body):
            calls.append(("POST", "deployments", body))
            if control["lose_deploy"]:
                raise OSError("deployment accepted but response lost")
            if control["lose_activate"] and body.get("mode") == "activate":
                raise OSError("activation accepted but response lost")
            if body.get("kind") == "bundle" and "admission_transaction_id" not in body:
                return 200, {"ok": True, "deployment": dict(record, state="admitted", result={
                    "stage": "package_admission_only", "install_qualified": False, "owner_authorized": True,
                    "plan": {"kind": "bundle", "execution_permitted": False, "archive_sha256": digest,
                             "owner_authorization": {"status": "OWNER_AUTHORIZED", "action": "bundle.admit",
                                                     "subject_sha256": digest}}})}
            if body.get("mode") == "activate":
                record["transaction_id"] = "c" * 32
            return 202, {"ok": True, "deployment": dict(record, state="queued")}

    def bound(self, manager_config, alias, *, timeout=30.0):
        assert Path(manager_config) == config.resolve()
        self.alias, self.coordinator = alias, Coordinator()
    monkeypatch.setattr(operations.PPUBootstrap, "__init__", bound)

    def submit(**kwargs):
        options = dict(wait_timeout=6, clock=lambda: now[0],
                       sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
        options.update(kwargs)
        return operations.ppu_submit(config, "z2", kit, digest,
                                      tmp_path / "update.json", **options)
    return submit, calls, control, tmp_path, kit, digest


def _posts(calls, action):
    return [body for method, name, body in calls if method == "POST" and name == action]


def test_remote_update_requires_authenticated_device_before_upload(remote_update):
    from plasma_cli.api import FleetError

    submit, calls, _, tmp_path, *_ = remote_update
    with pytest.raises(FleetError, match="authenticated PPU device"):
        submit(expected_device_id="ppu-device-" + "b" * 24)
    assert calls == [("GET", "status", None)]
    assert not (tmp_path / "update.json").exists()
    receipt, code = submit(expected_device_id="ppu-device-" + "a" * 24)
    assert code == 0 and receipt["submission"] == "SUCCEEDED"
    assert len(_posts(calls, "deployments")) == 1


def test_remote_update_reports_incompatible_bootstrap_as_refused(remote_update):
    submit, calls, control, *_ = remote_update
    control["upload_preflight_refused"] = True
    receipt, code = submit()
    assert code == 4 and receipt["submission"] == "REFUSED"
    assert "PPU_INTERFACE_CONTRACT_INCOMPATIBLE" in receipt["reason"]
    assert receipt["upload_id"] is None and receipt["deployment_post_count"] == 0
    assert calls == []


def test_remote_update_goes_straight_to_bootstrap(remote_update):
    submit, calls, _, directory, kit, digest = remote_update
    receipt, code = submit()
    assert code == 0 and receipt["submission"] == "SUCCEEDED"
    assert receipt["deployment_post_count"] == 1 and receipt["operation_state"] == "IDLE"
    assert [name for method, name, _ in calls if method == "POST"] == [
        "uploads", "chunks", "commit", "deployments"]
    assert _posts(calls, "deployments") == [{"upload_id": "a"*32, "archive_sha256": digest}]
    assert _posts(calls, "uploads") == [{"size": kit.stat().st_size, "sha256": digest}]
    with pytest.raises(Exception, match="journal already exists"):
        submit()
    assert len(_posts(calls, "deployments")) == 1


def test_remote_force_update_carries_explicit_force_on_upload_and_deployment(remote_update):
    submit, calls, control, _, _, _ = remote_update
    receipt, code = submit(force=True)
    assert code == 0 and receipt["force"] is True
    assert _posts(calls, "uploads")[0]["force"] is True
    assert _posts(calls, "deployments") == [{"upload_id": "a"*32, "force": True,
                                             "archive_sha256": _posts(calls, "uploads")[0]["sha256"]}]
    with pytest.raises(Exception, match="Runtime Kit only"):
        submit(kind="bundle", force=True)


def test_remote_update_operation_state_refusal_is_not_accepted(remote_update):
    submit, calls, control, _, _, _ = remote_update
    control["refuse"] = "PROGRAMMING_ACTIVE"
    receipt, code = submit()
    assert code == 4 and receipt["submission"] == "REFUSED"
    assert "PROGRAMMING_ACTIVE" in receipt["reason"]
    assert _posts(calls, "deployments") == []


def test_remote_update_exact_last_chunk_replay_only(remote_update):
    submit, calls, control, _, _, _ = remote_update
    control["lose_chunk"] = True
    assert submit()[1] == 0
    chunks = _posts(calls, "chunks")
    assert len(chunks) == 2 and chunks[0] == chunks[1]
    assert len(_posts(calls, "deployments")) == 1


def test_remote_update_lost_deployment_response_reconciles_read_only(remote_update):
    submit, calls, control, directory, _, _ = remote_update
    control["lose_deploy"] = True
    receipt, code = submit()
    assert code == 3 and receipt["submission"] == "OUTCOME_UNKNOWN"
    before = len(calls)
    recovered, code = operations.ppu_reconcile(directory / "update.json")
    assert code == 0 and recovered["transaction_id"] == "b"*32
    assert all(method == "GET" for method, _, _ in calls[before:])
    assert len(_posts(calls, "deployments")) == 1


def test_remote_update_passes_only_when_the_ppu_operation_state_settles(remote_update):
    submit, _, control, directory, _, _ = remote_update
    control["operation_state"] = "BOOTING"     # success recorded, POST not yet passed
    receipt, code = submit()
    assert code == 3 and receipt["reason"] == "OBSERVATION_TIMEOUT"
    control["operation_state"] = "RECOVERY"    # POST failed after the deployment
    assert operations.ppu_reconcile(directory / "update.json")[1] == 1
    control["operation_state"] = "IDLE"
    assert operations.ppu_reconcile(directory / "update.json")[1] == 0


def test_remote_update_unproven_status_is_never_completion(remote_update):
    submit, _, control, _, _, _ = remote_update
    control["authentication"] = "UNAVAILABLE"
    receipt, code = submit()
    assert code == 3 and receipt["reason"] == "OBSERVATION_TIMEOUT"


def test_remote_update_malformed_chunk_does_not_commit_or_activate(remote_update):
    submit, calls, control, _, _, _ = remote_update
    control["chunk_malformed"] = True
    assert submit()[1] == 3
    assert not _posts(calls, "commit") and not _posts(calls, "deployments")


def test_remote_update_cannot_replace_transaction_identity(remote_update):
    submit, _, control, directory, _, _ = remote_update
    assert submit(no_wait=True)[1] == 5
    control["wrong_transaction"] = True
    assert operations.ppu_reconcile(directory / "update.json")[1] == 3
    with pytest.raises(Exception, match="controller differs"):
        operations.ppu_reconcile(directory / "update.json", manager_config=directory / "other.yaml")


def test_remote_update_reconcile_rejects_corrupt_journal_without_network(remote_update):
    submit, calls, _, directory, _, _ = remote_update
    assert submit(no_wait=True)[1] == 5
    path = directory / "update.json"
    record = json.loads(path.read_text())
    record.pop("ppu_alias")
    path.write_text(json.dumps(record))
    before = len(calls)
    with pytest.raises(Exception, match="journal identity"):
        operations.ppu_reconcile(path)
    assert len(calls) == before


@pytest.mark.parametrize("state", ["failed", "recovery_required"])
def test_remote_update_preserves_failed_and_recovery_outcomes(remote_update, state):
    submit, _, control, _, _, _ = remote_update
    control["state"] = state
    receipt, code = submit()
    assert code == 1 and receipt["submission"] == state.upper()


def test_remote_bundle_reuses_existing_owner_authorized_b2_b3_contract(remote_update):
    submit, calls, _, _, _, _ = remote_update
    receipt, code = submit(kind="bundle")
    assert code == 0 and receipt["admission_transaction_id"] == "b"*32
    deployments = _posts(calls, "deployments")
    assert len(deployments) == 2
    assert deployments[1] == {**deployments[0], "admission_transaction_id": "b"*32,
                              "mode": "activate", "fpga_load": False}


def test_remote_bundle_admission_never_activates(remote_update):
    submit, calls, _, _, _, _ = remote_update
    receipt, code = submit(kind="bundle", admit_only=True)
    assert code == 0 and receipt["submission"] == "ADMITTED"
    assert len(_posts(calls, "deployments")) == 1


def test_remote_bundle_unknown_activation_cannot_reuse_admission_receipt(remote_update):
    submit, calls, control, directory, _, _ = remote_update
    control["lose_activate"] = True
    assert submit(kind="bundle")[1] == 3
    assert operations.ppu_reconcile(directory / "update.json")[1] == 3
    assert len(_posts(calls, "deployments")) == 2


def test_remote_cli_commands_need_no_manager_service(remote_update, capsys, monkeypatch):
    _, calls, _, directory, kit, digest = remote_update
    config = directory / "manager.yaml"
    assert main(["ppu", "update", "--manager-config", str(config), "--ppu", "z2", "--force",
                 "--kit", str(kit), "--sha256", digest, "--journal", str(directory / "cli.json")]) == 0
    assert json.loads(capsys.readouterr().out)["submission"] == "SUCCEEDED"
    assert _posts(calls, "deployments")[-1]["force"] is True
    monkeypatch.setenv(operations.MANAGER_CONFIG_ENV, str(config))
    assert main(["ppu", "reconcile", "--journal", str(directory / "cli.json")]) == 0
    assert json.loads(capsys.readouterr().out)["transaction_id"] == "b"*32
    assert main(["ppu", "status", "--ppu", "z2"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["bootstrap"]["operation"]["operation_state"] == "IDLE"


@pytest.mark.parametrize("proof,operation_state,expected", [
    ("b" * 32, "IDLE", 0), ("c" * 32, "IDLE", 3), ("b" * 32, "BOOTING", 5), (None, "IDLE", 3)])
def test_remote_reconciled_update_requires_matching_complete_runtime(remote_update, proof,
                                                                     operation_state, expected):
    submit, calls, control, directory, _, _ = remote_update
    assert submit(no_wait=True)[1] == 5
    control["state"] = "reconciled"
    control["operation_state"] = operation_state
    if proof is not None:
        control["runtime_deployment"] = {"schema": "plasma.ppu.runtime-deployment-state.v1",
            "state": "succeeded", "source": "api", "api_transaction_id": proof}
    before = len(calls)
    assert operations.ppu_reconcile(directory / "update.json")[1] == expected
    assert all(method == "GET" for method, _, _ in calls[before:])
    assert len(_posts(calls, "deployments")) == 1


