#!/usr/bin/env python3
"""Offline contract tests for owner-approved Path 2 generic operator CLI.

No SWPC, SSH, Z2, FPGA Manager, USB, LA2016 or DUT is ever exercised.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import plasma_development_dispatch as dispatch

SHA = "a" * 40
REGISTRY = json.loads(
    (ROOT / "specs/engineering-dispatch/development-tasks-v1.json").read_text())


def work_order(**changes):
    data = {
        "schema": "plasma.development.work_order.v1",
        "objective": "Run a deterministic source-reviewed operator CLI.",
        "acceptance": "Record the real process exit without claiming hardware PASS.",
        "execution_path": "path2-cli",
        "capability": "operator-cli",
        "scope": "guarded-hardware",
        "script": "scripts/experiments/example.py",
        "argv": ["--probe", "value with spaces"],
        "timeout_seconds": 600,
    }
    data.update(changes)
    return data


def event(order):
    return {
        "action": "created",
        "issue": {"number": 981},
        "comment": {"id": 321123, "user": {"login": "physicslu"},
                    "body": dispatch.WORK_ORDER_PREFIX + json.dumps(order)},
        "sender": {"login": "physicslu"},
        "repository": {"full_name": "physicslu/plasma"},
    }


def context():
    return {
        "GITHUB_EVENT_NAME": "issue_comment",
        "GITHUB_ACTOR": "physicslu",
        "GITHUB_REPOSITORY": "physicslu/plasma",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_SHA": SHA,
        "GITHUB_RUN_ATTEMPT": "1",
    }


def admitted(order):
    ev = event(order)
    req = dispatch.request(ev, context())
    task = dispatch.task_for_request(REGISTRY, req, ev)
    approval = dispatch.authorize(ev, context(), REGISTRY)
    return task, approval


class Path2OperatorCLI(unittest.TestCase):
    def test_generic_cli_has_no_operation_or_f1b_dependency(self):
        task, approval = admitted(work_order(
            script="pl/hil/swd04.py", argv=["--dpidr", "0x1ba01477"]))
        self.assertEqual(task["capability"], "operator-cli")
        self.assertEqual(task["verification"], "exit-code")
        self.assertEqual(task["timeout_seconds"], 600)
        self.assertNotIn("operation", task)
        self.assertNotIn("project", task)
        self.assertNotIn("authorized_operation", task)
        self.assertEqual(approval["execution_capability"], "operator-cli")
        self.assertEqual(approval["monitor_stage"], "Guarded CLI")

    def test_checked_in_script_runs_as_bounded_nonshell_process(self):
        task, approval = admitted(work_order())
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "scripts/experiments/example.py"
            source.parent.mkdir(parents=True)
            source.write_text('print("offline")\n')
            executor = Mock(return_value=subprocess.CompletedProcess(
                args=[], returncode=0, stdout=b"offline\n", stderr=b""))
            result = dispatch.run_task(
                task, workspace=Path(td), approval=approval,
                executor=executor, sandbox=False)
        args, kwargs = executor.call_args
        self.assertEqual(args[0],
                         [sys.executable, str(source), "--probe", "value with spaces"])
        self.assertEqual(kwargs["timeout"], 600)
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(result["status"],
                         "OPERATOR_CLI_EXIT_ZERO_EVIDENCE_REVIEW_REQUIRED")
        self.assertEqual(result["physical_hil"], "NOT_VERIFIED")
        self.assertEqual(result["exit_code"], 0)


    def test_canonical_plasmactl_runs_via_bash_without_shell(self):
        # Pure executor mocks: no Control Station deployment or sudo.
        commands = (
            ["status", "local-control-station"],
            ["verify", "local-control-station"],
            ["deploy", "local-control-station"],
            ["deploy", "local-control-station", "--dev-fresh-state"],
            ["deploy", "z2-ps"],
            ["install", "local-control-station"],
            ["program", "submit", "--target", "z2:1,2", "--icpn",
             "STM32F103C8T6", "--image", "firmware.bin",
             "--journal", "new-submission-journal.json", "--retry-limit", "0"],
        )
        for argv in commands:
            with self.subTest(argv=argv):
                task, approval = admitted(work_order(
                    script="scripts/plasmactl", argv=argv,
                    timeout_seconds=1800))
                with tempfile.TemporaryDirectory() as td:
                    source = Path(td) / "scripts/plasmactl"
                    source.parent.mkdir(parents=True)
                    source.write_text("#!/usr/bin/env bash\nexit 0\n")
                    owner_command = len(argv) >= 2 and argv[1] == "local-control-station"
                    if owner_command and argv[0] == "install":
                        with patch.object(dispatch, "LOCAL_CS_OWNER_REPO", Path(td)):
                            executor = Mock()
                            with self.assertRaisesRegex(dispatch.Denied,
                                                        "LOCAL_CS_OWNER_OPERATION_DENIED"):
                                dispatch.run_task(task, workspace=Path(td), approval=approval,
                                                  executor=executor, sandbox=False)
                            executor.assert_not_called()
                        continue
                    success = subprocess.CompletedProcess(
                        args=[], returncode=0, stdout=b"mock\n", stderr=b"")
                    if owner_command:
                        def execute(args, **kwargs):
                            if "rev-parse" in args:
                                return subprocess.CompletedProcess(args, 0, SHA.encode(), b"")
                            if "symbolic-ref" in args:
                                return subprocess.CompletedProcess(args, 0, b"refs/heads/main", b"")
                            if "status" in args and "git" in args:
                                return subprocess.CompletedProcess(args, 0, b"", b"")
                            return success
                        executor = Mock(side_effect=execute)
                    else:
                        executor = Mock(return_value=success)
                    with patch.object(dispatch, "LOCAL_CS_OWNER_REPO", Path(td)):
                        result = dispatch.run_task(
                            task, workspace=Path(td), approval=approval,
                            executor=executor, sandbox=False)
                args, kwargs = executor.call_args
                if owner_command:
                    self.assertEqual(len(executor.call_args_list), 7 if argv[0] == "deploy" else 3)
                    self.assertEqual(args[0], [
                        "sudo", "-n", "-u", "gordon",
                        "HOME=/home/gordon", "XDG_RUNTIME_DIR=/run/user/1000",
                        "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus",
                        "/bin/bash", str(source), *argv])
                else:
                    self.assertEqual(args[0], ["/bin/bash", str(source), *argv])
                self.assertEqual(kwargs["timeout"], 1800)
                self.assertFalse(kwargs.get("shell", False))
                self.assertEqual(result["status"],
                                 "OPERATOR_CLI_EXIT_ZERO_EVIDENCE_REVIEW_REQUIRED")

    def test_local_station_owner_bridge_fails_closed_before_cli(self):
        for mode, reason in (
            ("dirty", "LOCAL_CS_OWNER_SOURCE_DIRTY"),
            ("sudo_denied", "LOCAL_CS_OWNER_BRANCH_DENIED"),
            ("branch", "LOCAL_CS_OWNER_BRANCH_DENIED"),
            ("pr", "LOCAL_CS_OWNER_MAIN_ONLY"),
            ("fresh_verify", "LOCAL_CS_OWNER_OPERATION_DENIED"),
            ("fresh_extra", "LOCAL_CS_OWNER_OPERATION_DENIED"),
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                source = Path(td) / "scripts/plasmactl"
                source.parent.mkdir(parents=True)
                source.write_text("#!/usr/bin/env bash\nexit 0\n")
                args = ["deploy", "local-control-station"]
                if mode == "fresh_verify":
                    args = ["verify", "local-control-station", "--dev-fresh-state"]
                if mode == "fresh_extra":
                    args += ["--dev-fresh-state", "--dev-fresh-state"]
                task, approval = admitted(work_order(script="scripts/plasmactl", argv=args))
                if mode == "pr":
                    approval = dict(approval, pr_number=1, pinned_sha="b" * 40,
                                    source_sha="b" * 40)
                first = subprocess.CompletedProcess(
                    args=[], returncode=77 if mode == "sudo_denied" else 0,
                    stdout=b"refs/heads/topic" if mode == "branch" else b"refs/heads/main",
                    stderr=b"")
                second = subprocess.CompletedProcess(
                    args=[], returncode=0,
                    stdout=b"?? untracked\n" if mode == "dirty" else b"", stderr=b"")
                executor = Mock(side_effect=[first, second])
                with patch.object(dispatch, "LOCAL_CS_OWNER_REPO", Path(td)):
                    with self.assertRaisesRegex(dispatch.Denied, reason):
                        dispatch.run_task(task, workspace=Path(td), approval=approval,
                                          executor=executor, sandbox=False)
                self.assertLessEqual(executor.call_count, 2)

    def test_real_git_owner_sync_pinned_fast_forward_and_fail_closed(self):
        # Real Git histories in disposable repositories; only owner identity
        # and canonical remote URL are simulated. No SWPC or network access.
        for mode in ("behind", "same", "ahead", "diverged", "dirty",
                     "wrong_branch", "not_main", "fetch_denied", "remote_denied",
                     "merge_denied", "observe"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                upstream, owner = root / "upstream", root / "owner"
                def git(path, *args):
                    return subprocess.check_output(
                        ["git", "-C", str(path), *args], stderr=subprocess.PIPE).strip()
                def commit(path, message):
                    git(path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                        "commit", "--allow-empty", "-m", message)
                    return git(path, "rev-parse", "HEAD").decode()
                upstream.mkdir()
                git(upstream, "init", "-b", "main")
                commit(upstream, "initial")
                subprocess.run(["git", "clone", str(upstream), str(owner)],
                               check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                pinned = commit(upstream, "approved")
                latest = commit(upstream, "later main")
                if mode == "same":
                    git(owner, "fetch", "origin")
                    git(owner, "merge", "--ff-only", pinned)
                elif mode == "ahead":
                    git(owner, "fetch", "origin")
                    git(owner, "merge", "--ff-only", latest)
                elif mode == "diverged":
                    commit(owner, "local")
                elif mode == "dirty":
                    (owner / "untracked").write_text("keep me")
                elif mode == "wrong_branch":
                    git(owner, "checkout", "-b", "topic")
                elif mode == "not_main":
                    git(upstream, "checkout", "-b", "topic")
                    pinned = commit(upstream, "not main")
                    git(upstream, "checkout", "main")
                before = git(owner, "rev-parse", "HEAD")
                def execute(args, **kwargs):
                    self.assertEqual(args[:6],
                                     ["sudo", "-n", "-u", "gordon", "git", "-C"])
                    self.assertEqual(args[6], str(owner))
                    cmd = args[7:]
                    if cmd == ["remote", "get-url", "origin"]:
                        return subprocess.CompletedProcess(args, 0,
                            b"https://github.com/other/repo" if mode == "remote_denied"
                            else b"https://github.com/physicslu/plasma.git", b"")
                    if (cmd[0] == "fetch" and mode == "fetch_denied"
                            or "merge" in cmd and mode == "merge_denied"):
                        return subprocess.CompletedProcess(args, 1, b"", b"denied")
                    return subprocess.run(["git", "-C", str(owner), *cmd], **kwargs)
                executor = Mock(side_effect=execute)
                reason = {
                    "ahead": "LOCAL_CS_OWNER_NON_FAST_FORWARD",
                    "diverged": "LOCAL_CS_OWNER_NON_FAST_FORWARD",
                    "dirty": "LOCAL_CS_OWNER_SOURCE_DIRTY",
                    "wrong_branch": "LOCAL_CS_OWNER_BRANCH_DENIED",
                    "not_main": "LOCAL_CS_OWNER_PIN_NOT_MAIN",
                    "fetch_denied": "LOCAL_CS_OWNER_FETCH_DENIED",
                    "remote_denied": "LOCAL_CS_OWNER_REMOTE_DENIED",
                    "merge_denied": "LOCAL_CS_OWNER_FAST_FORWARD_DENIED",
                    "observe": "LOCAL_CS_OWNER_SOURCE_SHA_DENIED",
                }.get(mode)
                kwargs = dict(deploy=mode != "observe", workspace_root=root,
                              executor=executor)
                if reason:
                    with self.assertRaisesRegex(dispatch.Denied, reason):
                        dispatch.sync_local_cs_owner_source(owner, pinned, **kwargs)
                    self.assertEqual(git(owner, "rev-parse", "HEAD"), before)
                else:
                    dispatch.sync_local_cs_owner_source(owner, pinned, **kwargs)
                    self.assertEqual(git(owner, "rev-parse", "HEAD"), pinned.encode())
                    self.assertEqual(git(owner, "status", "--porcelain"), b"")
                    self.assertNotEqual(pinned, latest)
                if mode == "dirty":
                    self.assertEqual((owner / "untracked").read_text(), "keep me")

    def test_plasmactl_never_bypasses_signature_or_sandbox_guards(self):
        task, approval = admitted(work_order(
            script="scripts/plasmactl", argv=["status", "local-control-station"]))
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "scripts/plasmactl"
            source.parent.mkdir(parents=True)
            source.write_text("#!/usr/bin/env bash\nexit 0\n")
            executor = Mock()
            with self.assertRaisesRegex(dispatch.Denied, "OPERATOR_CLI_SANDBOX_DENIED"):
                dispatch.run_task(task, workspace=Path(td), approval=approval,
                                  executor=executor, sandbox=True)
            with self.assertRaisesRegex(dispatch.Denied, "OPERATOR_CLI_APPROVAL_DENIED"):
                dispatch.run_task(task, workspace=Path(td),
                                  approval={**approval, "work_order_sha256": "b" * 64},
                                  executor=executor)
            executor.assert_not_called()

    def test_plasmactl_symlink_is_denied_before_spawn(self):
        task, approval = admitted(work_order(
            script="scripts/plasmactl", argv=["status", "local-control-station"]))
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "scripts/plasmactl"
            source.parent.mkdir(parents=True)
            outside = Path(td) / "outside"
            outside.write_text("#!/usr/bin/env bash\nexit 0\n")
            source.symlink_to(outside)
            executor = Mock()
            with self.assertRaisesRegex(dispatch.Denied, "SCRIPT_NOT_FOUND"):
                dispatch.run_task(task, workspace=Path(td), approval=approval,
                                  executor=executor)
            executor.assert_not_called()

    def test_invalid_fields_paths_and_timeouts_fail_before_execution(self):
        cases = (
            {"scope": "host-only"},
            {"operation": "download"},
            {"project": "pl/projects/z2-fixed-unified-site1"},
            {"script": "/usr/bin/python3"},
            {"script": "scripts/../private.py"},
            {"script": "scripts/experiments/bad.sh"},
            {"script": "utilities/plasmactl/backends/plasmactl-local-control-station"},
            {"script": "scripts/experiments/../bad.py"},
            {"timeout_seconds": 1801},
            {"timeout_seconds": 0},
            {"timeout_seconds": True},
            {"argv": "not-an-array"},
            {"argv": ["good", "\nmalicious"]},
            {"argv": ["x" * 2049]},
            {"verification": "stdout-sha256"},
        )
        for fields in cases:
            with self.subTest(fields=fields), self.assertRaises(dispatch.Denied):
                admitted(work_order(**fields))

    def test_unapproved_digest_denied_and_no_process_spawn(self):
        task, approval = admitted(work_order())
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "scripts/experiments/example.py"
            source.parent.mkdir(parents=True)
            source.write_text('print("offline")\n')
            executor = Mock()
            with self.assertRaisesRegex(dispatch.Denied,
                                        "OPERATOR_CLI_APPROVAL_DENIED"):
                dispatch.run_task(
                    task, workspace=Path(td),
                    approval={**approval, "work_order_sha256": "b" * 64},
                    executor=executor)
            executor.assert_not_called()

    def test_missing_and_symlink_scripts_fail_closed(self):
        task, approval = admitted(work_order())
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "scripts/experiments"
            base.mkdir(parents=True)
            executor = Mock()
            with self.assertRaisesRegex(dispatch.Denied, "SCRIPT_NOT_FOUND"):
                dispatch.run_task(
                    task, workspace=Path(td), approval=approval,
                    executor=executor)
            external = Path(td) / "actual.py"
            external.write_text('print("outside")\n')
            (base / "example.py").symlink_to(external)
            with self.assertRaisesRegex(dispatch.Denied, "SCRIPT_NOT_FOUND"):
                dispatch.run_task(
                    task, workspace=Path(td), approval=approval,
                    executor=executor)
            executor.assert_not_called()

    def test_nonzero_exit_is_never_reported_pass(self):
        task, approval = admitted(work_order())
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "scripts/experiments/example.py"
            source.parent.mkdir(parents=True)
            source.write_text('raise RuntimeError("offline")\n')
            executor = Mock(return_value=subprocess.CompletedProcess(
                args=[], returncode=7, stdout=b"", stderr=b"error"))
            with self.assertRaisesRegex(dispatch.Denied, "COMMAND_FAILED"):
                dispatch.run_task(
                    task, workspace=Path(td), approval=approval,
                    executor=executor)

    def test_operator_permission_and_missing_resource_are_explicit_not_run(self):
        task, approval = admitted(work_order())
        for code, reason in (
            (69, "OPERATOR_CLI_NOT_RUN_RESOURCE_UNAVAILABLE"),
            (77, "OPERATOR_CLI_NOT_RUN_PERMISSION_DENIED"),
        ):
            with self.subTest(exit_code=code), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                script = root / task["script"]
                script.parent.mkdir(parents=True)
                script.write_text("print('offline')\\n")
                executor = Mock(return_value=subprocess.CompletedProcess(
                    args=[], returncode=code, stdout=b"", stderr=b"private diagnostics"))
                with self.assertRaisesRegex(dispatch.Denied, reason):
                    dispatch.run_task(task, workspace=root, approval=approval,
                                      executor=executor, evidence_dir=root)
                receipt = json.loads(
                    (root / "plasma-path2-process.json").read_text())
                self.assertEqual(receipt["exit_code"], code)
                self.assertEqual(
                    receipt["execution_classification"],
                    "NOT_RUN_RESOURCE_UNAVAILABLE" if code == 69
                    else "NOT_RUN_PERMISSION_DENIED")
                self.assertEqual((root / "plasma-path2-stderr.txt").read_bytes(),
                                 b"private diagnostics")
                executor.assert_called_once()

    def test_generic_cli_other_nonzero_codes_remain_failures(self):
        task, approval = admitted(work_order())
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / task["script"]
            script.parent.mkdir(parents=True)
            script.write_text("print('offline')\\n")
            executor = Mock(return_value=subprocess.CompletedProcess(
                args=[], returncode=1, stdout=b"", stderr=b""))
            with self.assertRaisesRegex(dispatch.Denied, "COMMAND_FAILED"):
                dispatch.run_task(task, workspace=root, approval=approval,
                                  executor=executor, evidence_dir=root)
            receipt = json.loads(
                (root / "plasma-path2-process.json").read_text())
            self.assertEqual(receipt["execution_classification"], "COMMAND_FAILED")

    def test_candidate_source_sha_binding_is_preserved(self):
        task, approval = admitted(work_order())
        approval = dict(approval)
        approval["pr_number"] = 1
        approval["pinned_sha"] = "b" * 40
        approval["source_sha"] = "b" * 40
        # Owner PR HEAD binding is provided by the trusted Dispatcher.
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "scripts/experiments/example.py"
            source.parent.mkdir(parents=True)
            source.write_text('print("offline")\n')
            executor = Mock(return_value=subprocess.CompletedProcess(
                args=[], returncode=0, stdout=b"ok", stderr=b""))
            result = dispatch.run_task(
                task, workspace=Path(td), approval=approval,
                executor=executor)
            self.assertEqual(result["exit_code"], 0)
            executor.assert_called_once()
            approval["source_sha"] = SHA
            executor.reset_mock()
            with self.assertRaisesRegex(dispatch.Denied,
                                        "OPERATOR_CLI_APPROVAL_DENIED"):
                dispatch.run_task(
                    task, workspace=Path(td), approval=approval,
                    executor=executor)
            executor.assert_not_called()


if __name__ == "__main__":
    unittest.main()
