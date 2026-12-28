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
import plasma_trusted_z2_ci_artifact as artifact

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
    pr = None
    if req["pr_number"]:
        pr = {"number": req["pr_number"], "state": "open", "merged_at": None,
              "head": {"repo": {"full_name": dispatch.REPO},
                       "ref": "agent/candidate", "sha": req["source_sha"]},
              "base": {"repo": {"full_name": dispatch.REPO}, "ref": "main"},
              "user": {"login": dispatch.OWNER}}
    approval = dispatch.authorize(ev, context(), REGISTRY, pr_info=pr)
    return task, approval


class Path3OwnerPPU(unittest.TestCase):
    release = "0.2.1-b5bbf97c3bce"
    op = dict(action="update", release=release, sha256="b"*64)

    def order(self, **kwargs):
        return dict({"schema": dispatch.WORK_ORDER_SCHEMA, "execution_path": "path3-codex",
                     "capability": "codex-workspace", "owner_ppu": self.op,
                     "objective": "Review a single Z2 update receipt.",
                     "acceptance": "Verify the matching transaction and POST."}, **kwargs)

    def test_bound_runner_and_replay(self):
        for ref in ({}, dict(pr_number=42, source_sha="c"*40)):
            task, approval = admitted(self.order(**ref))
            self.assertEqual(dispatch.execution_identity(task, None), "runner")
            self.assertEqual(approval["pinned_sha"], ref.get("source_sha", SHA))
            self.assertNotEqual(task["work_order_sha256"], admitted(self.order(
                owner_ppu={"action": "status"}, **ref))[0]["work_order_sha256"])
        with self.assertRaises(dispatch.Denied):
            dispatch.authorize(event(self.order()), dict(context(), GITHUB_RUN_ATTEMPT="2"), REGISTRY)

    def test_reject_extra_authority(self):
        for change in (dict(execution_identity="owner"), dict(codex_profile="quick-observe"),
                       dict(codex_execution="guarded-hardware-no-sandbox"),
                       dict(owner_ppu=dict(self.op, force=True)),
                       dict(owner_ppu=dict(self.op, release="../escape")),
                       dict(owner_ppu=dict(self.op, sha256="bad")),
                       dict(owner_ppu={"action": "shell"})):
            with self.subTest(change=change), self.assertRaises(dispatch.Denied):
                admitted(self.order(**change))

    def run_fixture(self, outcome="ok"):
        task, approval = admitted(self.order())
        def status(tx, ts):
            return dict(ppu_alias="z2", pairing=dict(authentication="PROVEN"), bootstrap=dict(
                runtime=dict(release_id=self.release), bootstrap=dict(running_software_release_id=self.release),
                operation=dict(operation_state="IDLE", post=dict(result="PASS", observed_at_epoch_s=ts)),
                deployment=dict(transaction_id=tx)))
        update = dict(transaction_id="new", ppu_alias="z2", artifact=dict(sha256="b"*64),
                      submission="SUCCEEDED", operation_state="IDLE", deployment_post_count=1,
                      force=False, deployment=dict(transaction_id="new", state="succeeded",
                      result=dict(coordinator_receipt=dict(coordinator_release_id=self.release))))
        def result(data):
            return subprocess.CompletedProcess([], 0, json.dumps(data).encode(), b"")
        responses = [result(status("old", 1)), result(update),
                     result(status("wrong" if outcome == "wrong" else "new", 1 if outcome == "stale" else 2))]
        if outcome == "timeout":
            responses[1] = subprocess.TimeoutExpired("update", 1200)
        with patch.dict(dispatch.os.environ, GITHUB_RUN_ATTEMPT="1"), patch.object(
                dispatch, "owner_operator_command", return_value=(ROOT, ["plasmactl"])), patch.object(
                dispatch.subprocess, "run", side_effect=responses) as run:
            report = dispatch.path3_owner_ppu(task, approval, ROOT)
            calls = [c.args[0] for c in run.call_args_list]
            self.assertEqual([c[2] for c in calls], ["status", "update"] +
                             ([] if outcome == "timeout" else ["status"]))
            self.assertIn("/home/gordon/dep1817-path3-321123.json", calls[1])
            return report

    def test_same_version_once(self):
        self.assertTrue(self.run_fixture()["verified"])

    def test_timeout_stale_post_and_wrong_transaction(self):
        for case in ("timeout", "stale", "wrong"):
            with self.subTest(case=case):
                self.assertFalse(self.run_fixture(case)["verified"])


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
        commands = (
            ["status", "local-control-station"],
            ["verify", "local-control-station"],
            ["logs", "local-control-station"],
            ["restart", "local-control-station"],
            ["deploy", "local-control-station"],
            ["deploy", "local-control-station", "--dev-fresh-state"],
            ["deploy", "z2-ps"],
            ["install", "local-control-station"],
            ["program", "submit", "--target", "z2:1,2", "--icpn",
             "STM32F103C8T6", "--image", "firmware.bin",
             "--journal", "new-submission-journal.json", "--retry-limit", "0"],
        )
        for argv in commands:
            with self.subTest(argv=argv), tempfile.TemporaryDirectory() as td:
                task, approval = admitted(work_order(
                    script="scripts/plasmactl", argv=argv, timeout_seconds=1800,
                    execution_identity=("owner" if argv[1] ==
                                        "local-control-station" else "runner")))
                root = Path(td)
                source = root / "scripts/plasmactl"
                source.parent.mkdir(parents=True)
                source.write_text("#!/usr/bin/env bash\nexit 0\n")
                deploy_tree = root / "worktrees/deploy"
                owner_command = argv[1] == "local-control-station"
                executor = Mock(return_value=subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=b"mock\n", stderr=b""))
                with patch.object(dispatch, "LOCAL_CS_DEPLOY_WORKTREE", deploy_tree), \
                        patch.object(dispatch, "sync_owner_source") as sync:
                    if owner_command and argv[0] == "install":
                        with self.assertRaisesRegex(dispatch.Denied, "LOCAL_CS_OWNER_OPERATION_DENIED"):
                            dispatch.run_task(task, workspace=root, approval=approval,
                                              executor=executor, sandbox=False)
                        executor.assert_not_called()
                        sync.assert_not_called()
                        continue
                    result = dispatch.run_task(task, workspace=root, approval=approval,
                                               executor=executor, sandbox=False)
                args, kwargs = executor.call_args
                if owner_command:
                    sync.assert_called_once_with(
                        dispatch.LOCAL_CS_OWNER_REPO, deploy_tree, SHA,
                        deploy=argv[0] == "deploy", workspace_root=root, executor=executor)
                    self.assertEqual(args[0], [
                        "sudo", "-n", "-u", "gordon",
                        "HOME=/home/gordon", "XDG_RUNTIME_DIR=/run/user/1000",
                        "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus",
                        "/bin/bash", str(deploy_tree / "scripts/plasmactl"), *argv])
                else:
                    sync.assert_not_called()
                    self.assertEqual(args[0], ["/bin/bash", str(source), *argv])
                self.assertEqual(kwargs["timeout"], 1800)
                self.assertFalse(kwargs.get("shell", False))
                self.assertEqual(result["status"],
                                 "OPERATOR_CLI_EXIT_ZERO_EVIDENCE_REVIEW_REQUIRED")

    def test_local_station_owner_bridge_fails_closed_before_cli(self):
        for mode, reason in (
            ("dirty", "LOCAL_CS_DEPLOY_SOURCE_DIRTY"),
            ("sudo_denied", "LOCAL_CS_OWNER_REPO_DENIED"),
            ("pr", "LOCAL_CS_OWNER_MAIN_ONLY"),
            ("fresh_verify", "LOCAL_CS_OWNER_OPERATION_DENIED"),
            ("fresh_extra", "LOCAL_CS_OWNER_OPERATION_DENIED"),
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                source = root / "scripts/plasmactl"
                source.parent.mkdir(parents=True)
                source.write_text("#!/usr/bin/env bash\nexit 0\n")
                args = ["deploy", "local-control-station"]
                if mode == "fresh_verify":
                    args = ["verify", "local-control-station", "--dev-fresh-state"]
                if mode == "fresh_extra":
                    args += ["--dev-fresh-state", "--dev-fresh-state"]
                task, approval = admitted(work_order(
                    script="scripts/plasmactl", argv=args, execution_identity="owner"))
                if mode == "pr":
                    approval = dict(approval, pr_number=1, pinned_sha="b" * 40,
                                    source_sha="b" * 40)
                executor = Mock()
                with patch.object(dispatch, "sync_owner_source",
                                  side_effect=dispatch.Denied(reason)) as sync:
                    with self.assertRaisesRegex(dispatch.Denied, reason):
                        dispatch.run_task(task, workspace=root, approval=approval,
                                          executor=executor, sandbox=False)
                executor.assert_not_called()
                self.assertEqual(sync.call_count, int(mode in ("dirty", "sudo_denied")))

    def test_real_git_owner_sync_pinned_worktree_and_fail_closed(self):
        # Actual Git operations in disposable repositories. Only sudo identity
        # and canonical remote URL are simulated; no SWPC, network or service.
        for mode in ("new_dirty_owner", "behind", "same", "ahead", "diverged",
                     "dirty", "wrong_branch", "not_main", "fetch_denied",
                     "remote_denied", "checkout_denied", "observe", "observe_same",
                     "observe_missing", "foreign", "symlink"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve()
                upstream, owner = root / "upstream", root / "owner"
                worktree = root / "worktrees" / "deploy"
                worktree.parent.mkdir()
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
                initial = git(owner, "rev-parse", "HEAD").decode()
                pinned = commit(upstream, "approved")
                latest = commit(upstream, "later main")
                # The developer checkout can be dirty and on a topic branch.
                git(owner, "switch", "-c", "developer")
                (owner / "untracked").write_text("keep me")
                git(owner, "fetch", "origin")
                if mode not in ("new_dirty_owner", "observe_missing", "foreign", "symlink"):
                    git(owner, "worktree", "add", "--detach", str(worktree), initial)
                if mode in ("same", "observe_same"):
                    git(worktree, "switch", "--detach", pinned)
                elif mode == "ahead":
                    git(worktree, "switch", "--detach", latest)
                elif mode == "diverged":
                    commit(worktree, "local")
                elif mode == "dirty":
                    (worktree / "untracked").write_text("do not touch")
                elif mode == "wrong_branch":
                    git(worktree, "switch", "-c", "deployment-topic")
                elif mode == "not_main":
                    git(upstream, "switch", "-c", "topic")
                    pinned = commit(upstream, "not main")
                    git(upstream, "switch", "main")
                elif mode == "foreign":
                    subprocess.run(["git", "clone", str(upstream), str(worktree)],
                                   check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                elif mode == "symlink":
                    worktree.symlink_to(owner, target_is_directory=True)
                before = git(owner, "rev-parse", "HEAD")
                before_status = git(owner, "status", "--porcelain")
                before_worktree = (git(worktree, "rev-parse", "HEAD")
                                   if worktree.exists() else None)
                def execute(args, **kwargs):
                    self.assertEqual(args[:6],
                                     ["sudo", "-n", "-u", "gordon", "git", "-C"])
                    self.assertIn(args[6], (str(owner), str(worktree)))
                    cmd = args[7:]
                    if args[6] == str(owner):
                        self.assertNotIn(cmd[0], ("status", "switch", "merge", "reset", "stash", "clean"))
                    if cmd == ["remote", "get-url", "origin"]:
                        return subprocess.CompletedProcess(args, 0,
                            b"https://github.com/other/repo" if mode == "remote_denied"
                            else b"https://github.com/physicslu/plasma.git", b"")
                    if (cmd[0] == "fetch" and mode == "fetch_denied"
                            or "switch" in cmd and mode == "checkout_denied"):
                        return subprocess.CompletedProcess(args, 1, b"", b"denied")
                    return subprocess.run(["git", "-C", args[6], *cmd], **kwargs)
                executor = Mock(side_effect=execute)
                reason = {
                    "ahead": "LOCAL_CS_OWNER_NON_FAST_FORWARD",
                    "diverged": "LOCAL_CS_OWNER_NON_FAST_FORWARD",
                    "dirty": "LOCAL_CS_DEPLOY_SOURCE_DIRTY",
                    "wrong_branch": "LOCAL_CS_DEPLOY_BRANCH_DENIED",
                    "not_main": "LOCAL_CS_OWNER_PIN_NOT_MAIN",
                    "fetch_denied": "LOCAL_CS_OWNER_FETCH_DENIED",
                    "remote_denied": "LOCAL_CS_OWNER_REMOTE_DENIED",
                    "checkout_denied": "LOCAL_CS_DEPLOY_CHECKOUT_DENIED",
                    "observe": "LOCAL_CS_OWNER_SOURCE_SHA_DENIED",
                    "observe_missing": "LOCAL_CS_OWNER_SOURCE_SHA_DENIED",
                    "foreign": "LOCAL_CS_DEPLOY_WORKTREE_DENIED",
                    "symlink": "LOCAL_CS_DEPLOY_WORKTREE_DENIED",
                }.get(mode)
                kwargs = dict(deploy=not mode.startswith("observe"), workspace_root=root,
                              executor=executor)
                if reason:
                    with self.assertRaisesRegex(dispatch.Denied, reason):
                        dispatch.sync_owner_source(owner, worktree, pinned, **kwargs)
                    if before_worktree is not None:
                        self.assertEqual(git(worktree, "rev-parse", "HEAD"), before_worktree)
                else:
                    dispatch.sync_owner_source(owner, worktree, pinned, **kwargs)
                    self.assertEqual(git(worktree, "rev-parse", "HEAD"), pinned.encode())
                    self.assertEqual(git(worktree, "status", "--porcelain"), b"")
                    self.assertEqual(git(worktree, "rev-parse", "--abbrev-ref", "HEAD"), b"HEAD")
                    self.assertNotEqual(pinned, latest)
                self.assertEqual(git(owner, "rev-parse", "HEAD"), before)
                self.assertEqual(git(owner, "status", "--porcelain"), before_status)
                self.assertEqual((owner / "untracked").read_text(), "keep me")
                if mode == "dirty":
                    self.assertEqual((worktree / "untracked").read_text(), "do not touch")
                if mode.startswith("observe"):
                    self.assertFalse(any("fetch" in c.args[0] or "switch" in c.args[0]
                                         or "add" in c.args[0] for c in executor.call_args_list))

    def test_plasmactl_never_bypasses_signature_or_sandbox_guards(self):
        task, approval = admitted(work_order(
            script="scripts/plasmactl", argv=["status", "local-control-station"],
            execution_identity="owner"))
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
            script="scripts/plasmactl", argv=["status", "local-control-station"],
            execution_identity="owner"))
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


class SharedExecutionIdentity(unittest.TestCase):
    def owner_task(self):
        return admitted(work_order(
            script="scripts/plasma_trusted_z2_ci_artifact.py", argv=["accept"],
            scope="host-only", execution_identity="owner",
            artifact_source={"run_id": 42451604271, "source_sha": SHA}))

    def test_identity_is_generic_work_order_property(self):
        self.assertEqual(dispatch.execution_identity(
            {"execution_path": "path3-codex", "capability": "codex-workspace"}, None),
            "runner")
        for ref in ({}, {"pr_number": 123, "source_sha": "b" * 40}):
            for spec in ({}, {"script": "scripts/plasmactl",
                            "argv": ["ppu", "status", "--ppu", "z2"]}):
                with self.subTest(ref=ref, spec=spec), tempfile.TemporaryDirectory() as td:
                    task, approval = admitted(work_order(
                        execution_identity="owner", **ref, **spec))
                    self.assertEqual(dispatch.execution_identity(task, approval), "owner")
                    root = Path(td)
                    candidate = root / "candidate"
                    owner = root / "worktrees/operator"
                    for tree in (candidate, owner):
                        source = tree / task["script"]
                        source.parent.mkdir(parents=True)
                        source.write_text("print('reviewed')\n")
                    executor = Mock(return_value=subprocess.CompletedProcess(
                        [], 0, b"reviewed\n", b""))
                    with patch.object(dispatch, "verify_trusted_source") as verify, \
                         patch.object(dispatch, "sync_owner_source") as sync, \
                         patch.object(dispatch, "OWNER_OPERATOR_WORKTREE", owner):
                        result = dispatch.run_task(task, workspace=candidate,
                                                   approval=approval, executor=executor)
                    verify.assert_called_once_with(approval, ("scripts/plasma_development_dispatch.py",))
                    sync.assert_called_once_with(
                        dispatch.LOCAL_CS_OWNER_REPO, owner, approval["pinned_sha"],
                        deploy=True, workspace_root=candidate, executor=executor,
                        operator=True, pr_number=approval["pr_number"])
                    command, kwargs = executor.call_args
                    self.assertEqual(command[0][:4], ["sudo", "-n", "-u", "gordon"])
                    self.assertEqual(command[0][-1-len(task["argv"]):],
                                     [str(owner / task["script"]), *task["argv"]])
                    self.assertEqual(kwargs["cwd"], owner)
                    self.assertNotIn(str(candidate / task["script"]), command[0])
                    self.assertEqual(result["execution_identity"], "owner")
                    for change in ({"pr_number": 1 if not ref else 0},
                                   {"work_order_sha256": "0" * 64},
                                   {"trusted_sha": approval["pinned_sha"] if ref else "b" * 40},
                                   {"execution_identity": "runner"},
                                   {"source_sha": "c" * 40}):
                        with self.subTest(change=change), self.assertRaises(dispatch.Denied):
                            dispatch.execution_identity(task, approval | change)

    def test_owner_local_development_kit_reuses_main_operator(self):
        # The reviewed Kit's source need not be the CLI's source. No CI handoff
        # is inferred from the local file and no candidate code runs as Owner.
        argv = ["ppu", "update", "--ppu", "z2", "--kit",
                "/owner/evidence/candidate-kit.tar.gz", "--sha256", "b" * 64,
                "--journal", "/owner/evidence/new-journal.json"]
        task, approval = admitted(work_order(
            script="scripts/plasmactl", argv=argv, execution_identity="owner",
            pr_number=0))
        self.assertEqual(approval["pinned_sha"], SHA)
        self.assertEqual(approval["trusted_sha"], SHA)
        self.assertNotIn("artifact_source", task)
        self.assertEqual(task["argv"], argv)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            owner = root / "operator"
            workspace = root / "candidate"
            for tree in (workspace, owner):
                source = tree / "scripts/plasmactl"
                source.parent.mkdir(parents=True)
                source.write_text("#!/bin/bash\nexit 0\n")
            executor = Mock(return_value=subprocess.CompletedProcess(
                [], 0, b"offline fixture\n", b""))
            with patch.object(dispatch, "verify_trusted_source"), \
                 patch.object(dispatch, "sync_owner_source") as sync, \
                 patch.object(dispatch, "OWNER_OPERATOR_WORKTREE", owner):
                result = dispatch.run_task(task, workspace=workspace,
                                           approval=approval, executor=executor)
            self.assertEqual(sync.call_args.kwargs["pr_number"], 0)
            self.assertEqual(executor.call_args.args[0][-1-len(argv):],
                             [str(owner / "scripts/plasmactl"), *argv])
            self.assertEqual(result["execution_identity"], "owner")
            self.assertEqual(result["physical_hil"], "NOT_VERIFIED")

    def test_owner_path3_and_candidate_trusted_kit_denied(self):
        for change in ({"execution_path": "path3-codex", "capability": "codex-workspace"},
                       {"pr_number": 123, "source_sha": "b" * 40,
                        "script": "scripts/plasma_trusted_z2_ci_artifact.py", "argv": ["accept"],
                        "scope": "host-only",
                        "artifact_source": {"run_id": 42451604271, "source_sha": SHA}},
                       {"pr_number": 123}):
            with self.subTest(change=change), self.assertRaises(dispatch.Denied):
                dispatch.parse_dynamic_work_order(event(work_order(
                    execution_identity="owner", **change)))
        task, approval = self.owner_task()
        self.assertEqual(approval["execution_capability"], "operator-cli")
        with self.assertRaises(dispatch.Denied):
            dispatch.execution_identity(task | {"execution_identity": "bogus"}, approval)

    def test_owner_candidate_verifies_authenticated_pr_metadata(self):
        order = work_order(execution_identity="owner", pr_number=123, source_sha="b" * 40)
        ev = event(order)
        pr = {"number": 123, "state": "open", "merged_at": None,
              "head": {"repo": {"full_name": dispatch.REPO},
                       "ref": "agent/candidate", "sha": "b" * 40},
              "base": {"repo": {"full_name": dispatch.REPO}, "ref": "main"},
              "user": {"login": dispatch.OWNER}}
        self.assertEqual(dispatch.authorize(ev, context(), REGISTRY, pr)["execution_identity"],
                         "owner")
        for bad in (pr | {"state": "closed"}, pr | {"user": {"login": "other"}},
                    pr | {"head": pr["head"] | {"sha": "c" * 40}},
                    pr | {"head": pr["head"] | {"repo": {"full_name": "other/plasma"}}}):
            with self.assertRaises(dispatch.Denied):
                dispatch.authorize(ev, context(), REGISTRY, bad)
        with self.assertRaises(dispatch.Denied):
            dispatch.authorize(ev, context() | {"GITHUB_ACTOR": "other"}, REGISTRY, pr)

    def test_real_git_operator_worktree_switches_exact_pr_and_main(self):
        # Actual local Git fixture: simulate only sudo and the remote identity.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            upstream, owner = root / "upstream", root / "owner"
            tree = root / "worktrees/operator"
            tree.parent.mkdir()
            upstream.mkdir()
            def git(path, *argv):
                return subprocess.check_output(["git", "-C", str(path), *argv],
                                               stderr=subprocess.PIPE).strip()
            def commit(message):
                git(upstream, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                    "commit", "--allow-empty", "-m", message)
                return git(upstream, "rev-parse", "HEAD").decode()
            git(upstream, "init", "-b", "main")
            main = commit("base")
            subprocess.run(["git", "clone", str(upstream), str(owner)], check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            git(upstream, "switch", "-c", "feature")
            head = commit("candidate")
            git(upstream, "update-ref", "refs/pull/123/head", head)
            git(upstream, "switch", "main")
            (owner / "untouched").write_text("preserve me")
            def execute(args, **kwargs):
                self.assertEqual(args[:6], ["sudo", "-n", "-u", "gordon", "git", "-C"])
                self.assertIn(args[6], (str(owner), str(tree)))
                if args[7:] == ["remote", "get-url", "origin"]:
                    return subprocess.CompletedProcess(args, 0,
                        b"https://github.com/physicslu/plasma.git", b"")
                return subprocess.run(["git", "-C", args[6], *args[7:]], **kwargs)
            kw = dict(deploy=True, workspace_root=root, executor=execute, operator=True)
            dispatch.sync_owner_source(owner, tree, head, pr_number=123, **kw)
            self.assertEqual(git(tree, "rev-parse", "HEAD"), head.encode())
            with self.assertRaisesRegex(dispatch.Denied, "OWNER_OPERATOR_PR_SHA_DENIED"):
                dispatch.sync_owner_source(owner, tree, main, pr_number=123, **kw)
            self.assertEqual(git(tree, "rev-parse", "HEAD"), head.encode())
            dispatch.sync_owner_source(owner, tree, main, **kw)
            self.assertEqual(git(tree, "rev-parse", "HEAD"), main.encode())
            dispatch.sync_owner_source(owner, tree, head, pr_number=123, **kw)
            (tree / "dirty").write_text("preserve")
            with self.assertRaisesRegex(dispatch.Denied, "LOCAL_CS_DEPLOY_SOURCE_DIRTY"):
                dispatch.sync_owner_source(owner, tree, main, **kw)
            self.assertEqual(git(tree, "rev-parse", "HEAD"), head.encode())
            self.assertEqual((tree / "dirty").read_text(), "preserve")
            self.assertEqual(git(owner, "rev-parse", "HEAD"), main.encode())
            self.assertEqual((owner / "untouched").read_text(), "preserve me")

    def test_docker_helper_preserves_functional_result_and_sanitizes_failure(self):
        task, _ = self.owner_task()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kit = root / "plasma-z2-ps-kit-0.2.1-aaaaaaaaaaaa"
            kit.write_bytes(b"kit")
            digest = dispatch.hashlib.sha256(b"kit").hexdigest()
            sidecar = root / (kit.name + ".sha256")
            sidecar.write_text(f"{digest}  {kit.name}\n")
            receipt = root / "verified.json"
            receipt.write_text(json.dumps({
                "status": "TRUSTED_CI_ARTIFACT_VERIFIED",
                "source_sha": SHA, "run_id": task["artifact_source"]["run_id"],
                "artifact_name": kit.name, "kit_sha256": digest,
                "kit_path": str(kit), "sidecar_path": str(sidecar)}))
            receipt_sha = dispatch.hashlib.sha256(receipt.read_bytes()).hexdigest()
            result = {"result": "PASS", "scope": "ARMv7 offline kit installation/userspace",
                      "release_id": "0.2.1-aaaaaaaaaaaa",
                      "ntp_services": {"chrony.service": "absent",
                                       "systemd-timesyncd.service": "off"},
                      "systemd_activation": "NOT_RUN", "gateway_health": "NOT_RUN",
                      "bootstrap_restart": "NOT_RUN", "time_sync": "NOT_RUN",
                      "hardware": "NOT_RUN"}
            executor = Mock(return_value=subprocess.CompletedProcess(
                [], 0, (json.dumps(result) + "\n").encode(), b""))
            evidence = root / "process.json"
            args = dict(receipt_path=receipt, receipt_sha=receipt_sha,
                        source_sha=SHA, run_id=task["artifact_source"]["run_id"],
                        fixture_root=dispatch.ROOT, evidence_path=evidence,
                        owner_prefix=["sudo", "-n", "-u", "gordon"], executor=executor)
            with patch.object(artifact, "verify_kit_source"), \
                 patch.object(artifact.subprocess, "check_output",
                              return_value=artifact.ACCEPT_IMAGE_ID + "\n"):
                success = artifact.accept_verified_kit(**args)
                self.assertEqual(success["functional_result"], result)
                self.assertEqual(json.loads(evidence.read_text())["functional_result"], result)
                command = executor.call_args.args[0]
                self.assertIn("--rm", command)
                self.assertIn("none", command)
                self.assertIn("--cap-add=NET_ADMIN", command)
                self.assertEqual(command.count("--mount"), 4)
                self.assertTrue(all(command[i + 1].endswith(",readonly")
                                    for i, item in enumerate(command) if item == "--mount"))
                self.assertFalse(any("SYS_TIME" in item or "docker.sock" in item
                                     for item in command))
                executor.return_value = subprocess.CompletedProcess(
                    [], 0, b"invalid\n", b"private diagnostic")
                with self.assertRaisesRegex(artifact.ArtifactDenied,
                                            "Z2_DOCKER_RESULT_CONTRACT_DENIED"):
                    artifact.accept_verified_kit(**args)
                self.assertEqual(json.loads(evidence.read_text())["functional_result"],
                                 {"result": "FAIL", "reason": "Z2_DOCKER_RESULT_CONTRACT_DENIED"})
                self.assertNotIn("private diagnostic", evidence.read_text())
                executor.return_value = subprocess.CompletedProcess(
                    [], 1, b"", b"private install failure")
                with self.assertRaisesRegex(artifact.ArtifactDenied,
                                            "Z2_DOCKER_PROCESS_FAILED"):
                    artifact.accept_verified_kit(**args)
                self.assertNotIn("private install failure", evidence.read_text())
            with patch.object(artifact, "verify_kit_source"), \
                 patch.object(artifact.subprocess, "check_output",
                              side_effect=subprocess.CalledProcessError(1, ["sudo"])):
                with self.assertRaisesRegex(artifact.ArtifactDenied,
                                            "Z2_DOCKER_PREFLIGHT_NOT_RUN"):
                    artifact.accept_verified_kit(**args)
            sidecar.write_text("0" * 64 + f"  {kit.name}\n")
            with self.assertRaisesRegex(artifact.ArtifactDenied,
                                        "Z2_DOCKER_ARTIFACT_INTEGRITY_DENIED"):
                artifact.accept_verified_kit(**args)
            with self.assertRaisesRegex(artifact.ArtifactDenied,
                                        "Z2_DOCKER_RECEIPT_INTEGRITY_DENIED"):
                artifact.accept_verified_kit(**(args | {"receipt_sha": "0" * 64}))

    def test_staged_verifier_denied_before_import(self):
        task, approval = self.owner_task()
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            paths = ("scripts/plasma_development_dispatch.py",
                     "scripts/plasma_trusted_z2_ci_artifact.py",
                     "tools/engineering/runtime/plasma_trusted_z2_ci_artifact.py",
                     "ps/bootstrap/ppu-bootstrap-kit.py",
                     "software/python/tests/z2_kit_clean_install.py")
            for relative in paths:
                target = repo / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("trusted\n")
            def git(*parts):
                return subprocess.run(["git", "-C", str(repo), *parts],
                                      capture_output=True, text=True, check=True).stdout.strip()
            git("init", "-q")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            git("add", ".")
            git("commit", "-qm", "trusted")
            sha = git("rev-parse", "HEAD")
            (repo / paths[2]).write_text("staged tamper\n")
            git("add", paths[2])
            self.assertEqual(subprocess.run(
                ["git", "-C", str(repo), "diff", "--quiet", "--", paths[2]],
                check=False).returncode, 0)
            approved = approval | {"trusted_sha": sha, "pinned_sha": sha,
                                   "source_sha": sha}
            with patch.object(dispatch, "ROOT", repo), \
                 patch.dict(sys.modules, {"plasma_trusted_z2_ci_artifact": None}):
                with self.assertRaisesRegex(dispatch.Denied, "OWNER_TRUSTED_SOURCE_DENIED"):
                    dispatch.run_task(task, workspace=repo, approval=approved,
                                      executor=Mock())
            git("reset", "-q", "HEAD", "--", paths[2])
            with patch.object(dispatch, "ROOT", repo), \
                 patch.dict(sys.modules, {"plasma_trusted_z2_ci_artifact": None}):
                with self.assertRaisesRegex(dispatch.Denied, "OWNER_TRUSTED_SOURCE_DENIED"):
                    dispatch.run_task(task, workspace=repo, approval=approved,
                                      executor=Mock())

    def test_artifact_handoff_uses_generic_selected_identity(self):
        task, approval = self.owner_task()
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / task["script"]
            script.parent.mkdir(parents=True)
            script.write_text("# trusted fixture\n")
            with patch.object(dispatch, "verify_trusted_source") as verify, \
                 patch.object(artifact, "accept_verified_kit",
                              return_value={"status": "Z2_DOCKER_ACCEPTANCE_PASS"}) as accept:
                result = dispatch.run_task(task, workspace=Path(td),
                                           approval=approval, executor=Mock())
            self.assertEqual(result["status"], "Z2_DOCKER_ACCEPTANCE_PASS")
            verify.assert_called_once()
            args = accept.call_args.kwargs
            self.assertEqual(args["source_sha"], SHA)
            self.assertEqual(args["run_id"], task["artifact_source"]["run_id"])
            self.assertEqual(args["owner_prefix"][:6],
                             ["sudo", "-n", "-u", "gordon", "/usr/bin/env", "-i"])
            self.assertNotIn("GH_TOKEN", str(args))


if __name__ == "__main__":
    unittest.main()
