#!/usr/bin/env python3
"""Host-only tests for reusable Development Mode issue-comment dispatch."""
from __future__ import annotations

import copy
import errno
import hashlib
import json
import os
import subprocess
import tarfile
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/"scripts"))
import plasma_development_dispatch as dev
import plasma_host_observe as host_observe

WORKFLOW=ROOT/".github/workflows/plasma-engineering-runtime-dispatch.yml"
REGISTRY=ROOT/"specs/engineering-dispatch/development-tasks-v1.json"
HOST_BUILD_PROJECT = {
    "execution_path": "path2-cli", "capability": "vivado-host-build",
    "project": "pl/projects/z2-identity", "toolchain": "2026.1",
    "board_repo_sha": "e02d6a3866b5465218f777168cdc51344ac94e07",
}


class DevelopmentPath2Contracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.registry=json.loads(REGISTRY.read_text())
        cls.task=dev.task_by_id(cls.registry,"nine-nine-path2")

    def event(self):
        return {
            "action":"created","issue":{"number":981},
            "comment":{"id":31921,"user":{"login":"physicslu"},
                       "body":"/plasma-dispatch run nine-nine-path2 981"},
            "sender":{"login":"physicslu"},
            "repository":{"full_name":"physicslu/plasma"},
        }

    def context(self):
        return {
            "GITHUB_EVENT_NAME":"issue_comment",
            "GITHUB_ACTOR":"physicslu",
            "GITHUB_REPOSITORY":"physicslu/plasma",
            "GITHUB_REF":"refs/heads/main",
            "GITHUB_SHA":"a"*40,
        }

    def test_owner_issue_comment_authorizes_one_pinned_task(self):
        plan=dev.authorize(self.event(),self.context(),self.registry)
        self.assertEqual(plan["task_id"],"nine-nine-path2")
        self.assertEqual(plan["execution_path"],"path2-cli")
        self.assertEqual(plan["pinned_sha"],"a"*40)
        self.assertEqual(plan["status"],"AUTHORIZED_DEV_TASK")

    def test_real_reference_runs_as_bounded_process_in_hosted_ci(self):
        # This tests the registry and output contract, NOT SWPC execution.
        receipt=dev.run_task(self.task)
        self.assertEqual(receipt["status"],"PASS")
        self.assertEqual(receipt["rows"],81)
        self.assertEqual(receipt["exit_code"],0)
        self.assertEqual(receipt["stdout_bytes"],576)
        self.assertEqual(receipt["first_row"],"1,1,1")
        self.assertEqual(receipt["last_row"],"9,9,81")
        self.assertEqual(receipt["stdout_sha256"],
                         "142d9b788a5902e98048690e75e9d91ac8e22334c592f7e2e5a93e8bc878bc5d")

    def test_untrusted_event_and_newline_command_denied(self):
        event=self.event()
        ctx=self.context()
        for key,bad in (
            ("GITHUB_EVENT_NAME","pull_request"),
            ("GITHUB_ACTOR","attacker"),
            ("GITHUB_REPOSITORY","fork/plasma"),
            ("GITHUB_REF","refs/heads/dev"),
            ("GITHUB_SHA","main"),
        ):
            with self.subTest(key=key):
                tampered=dict(ctx)
                tampered[key]=bad
                with self.assertRaises(dev.Denied):
                    dev.authorize(event,tampered,self.registry)
        changes=[
            ("action","edited"),("issue.number",12),
            ("issue.pull_request",{"url":"example.invalid"}),
            ("sender.login","attacker"),("comment.user.login","attacker"),
            ("repository.full_name","fork/plasma"),
            ("comment.body","/plasma-dispatch run nine-nine-path2 981\n"),
            ("comment.body","/plasma-dispatch run nine-nine-path2 981; echo BAD"),
            ("comment.body","/plasma-dispatch run unknown-task 981"),
            ("comment.id",True),
        ]
        for key,bad in changes:
            with self.subTest(key=key):
                tampered=copy.deepcopy(event)
                obj=tampered
                path=key.split(".")
                for p in path[:-1]:
                    obj=obj[p]
                obj[path[-1]]=bad
                with self.assertRaises(dev.Denied):
                    dev.authorize(tampered,ctx,self.registry)

    def test_registry_refuses_arbitrary_commands_and_paths(self):
        for path in ("/tmp/run.py","scripts/experiments/../unsafe.py",
                     "scripts/experiments/hello.sh",
                     "scripts/experiments/a.py; sudo",
                     "scripts/plasma_engineering_runtime_v1.py"):
            task=copy.deepcopy(self.registry)
            task["tasks"]["nine-nine-path2"]["script"]=path
            with self.subTest(path=path),self.assertRaises(dev.Denied):
                dev.task_by_id(task,"nine-nine-path2")
        for args in (["-c"],["a;id"],["../passwd"],["foo bar"],[""]):
            task=copy.deepcopy(self.registry)
            task["tasks"]["nine-nine-path2"]["argv"]=args
            with self.subTest(args=args),self.assertRaises(dev.Denied):
                dev.task_by_id(task,"nine-nine-path2")
        task=copy.deepcopy(self.registry)
        task["tasks"]["nine-nine-path2"]["execution_path"]="path3-codex"
        with self.assertRaises(dev.Denied):
            dev.task_by_id(task,"nine-nine-path2")
        task=copy.deepcopy(self.registry)
        task["tasks"]["nine-nine-path2"]["expected_stdout_sha256"]="0"*64
        with self.assertRaisesRegex(dev.Denied,"OUTPUT_SHA256_MISMATCH"):
            dev.run_task(dev.task_by_id(task,"nine-nine-path2"))

    def test_worker_checks_identity_before_script_execution(self):
        # Never touches any device or starts Codex in this test.
        with tempfile.TemporaryDirectory() as tmp:
            event_path=Path(tmp)/"event.json"
            event_path.write_text(json.dumps(self.event()))
            env=self.context() | {
                "RUNNER_NAME":"untrusted",
                "RUNNER_ENVIRONMENT":"self-hosted",
                "GITHUB_RUN_ID":"123",
            }
            args=["execute","--event",str(event_path),
                  "--pinned-sha","a"*40]
            with patch.object(sys,"argv",["dispatch.py",*args]),patch.dict(os.environ,env):
                self.assertEqual(dev.main(),2)

    def test_one_existing_shared_runner_and_no_per_task_workflow(self):
        wf=WORKFLOW.read_text()
        self.assertIn("issue_comment:",wf)
        self.assertIn("github.actor == 'physicslu'",wf)
        self.assertIn("github.event.issue.number == 981",wf)
        self.assertIn("development-authorize:",wf)
        self.assertIn("development-execute:",wf)
        self.assertIn("runs-on: [self-hosted, linux, x64, plasma-codex]",wf)
        self.assertIn("needs: development-authorize",wf)
        self.assertIn("persist-credentials: false",wf)
        self.assertIn("github.event_name == 'issue_comment'",wf)
        self.assertNotIn("run: sudo ",wf)
        self.assertNotIn("plasma-path2-nine-nine.yml",wf)
        self.assertEqual(self.registry["mode"],"development")


class DevelopmentBranchDispatchContracts(DevelopmentPath2Contracts):
    """Hosted-only positive and adversarial PR branch admission contracts."""

    def branch_event(self, task="nine-nine-path2", pr=1100, sha="b"*40):
        e=self.event()
        e["comment"]["body"]=(
            f"/plasma-dispatch run {task} --pr {pr} --sha {sha} 981"
        )
        return e

    def valid_pr(self, pr=1100, sha="b"*40):
        return {
            "number":pr, "state":"open", "merged_at":None,
            "user":{"login":"physicslu"},
            "base":{"ref":"main","repo":{"full_name":"physicslu/plasma"}},
            "head":{"ref":"feature/example-software",
                    "sha":sha,
                    "repo":{"full_name":"physicslu/plasma"}},
        }

    def test_valid_pr_head_is_routed_without_merging_to_main(self):
        event=self.branch_event()
        request=dev.request(event,self.context())
        self.assertEqual(request["pr_number"],1100)
        self.assertEqual(request["source_sha"],"b"*40)
        self.assertEqual(request["trusted_sha"],"a"*40)
        plan=dev.authorize(event,self.context(),self.registry,
                           pr_info=self.valid_pr())
        self.assertEqual(plan["status"],"AUTHORIZED_DEV_TASK")
        self.assertEqual(plan["execution_path"],"path2-cli")
        self.assertEqual(plan["pinned_sha"],"b"*40)
        self.assertEqual(plan["trusted_sha"],"a"*40)
        event=self.branch_event(task="nine-nine-path3")
        plan=dev.authorize(event,self.context(),self.registry,
                           pr_info=self.valid_pr())
        self.assertEqual(plan["execution_path"],"path3-codex")

    def test_branch_rejects_bad_pr_head_owner_repo_base_state(self):
        event=self.branch_event()
        for label, mutate in (
            ("wrong head",lambda p:p["head"].update(sha="c"*40)),
            ("fork head",lambda p:p["head"]["repo"].update(full_name="other/plasma")),
            ("wrong base",lambda p:p["base"].update(ref="release")),
            ("fork base",lambda p:p["base"]["repo"].update(full_name="other/plasma")),
            ("not owner",lambda p:p["user"].update(login="other")),
            ("bad branch",lambda p:p["head"].update(ref="main")),
            ("not open",lambda p:p.update(state="closed")),
            ("merged",lambda p:p.update(merged_at="2026-10-19")),
            ("wrong number",lambda p:p.update(number=99)),
        ):
            pr=self.valid_pr()
            mutate(pr)
            with self.subTest(label=label),self.assertRaises(dev.Denied):
                dev.authorize(event,self.context(),self.registry,pr_info=pr)
        with self.assertRaisesRegex(dev.Denied,"PR_METADATA_DENIED"):
            dev.authorize(event,self.context(),self.registry)

    def test_branch_rejects_command_injection_non_exact_sha_and_untrusted_actor(self):
        for command in (
            "/plasma-dispatch run nine-nine-path2 --pr 1100 --sha abc 981",
            "/plasma-dispatch run nine-nine-path2 --pr 01100 --sha "+"b"*40+" 981",
            "/plasma-dispatch run nine-nine-path2 --pr 1100 --sha "+"b"*40+" 981\n",
            "/plasma-dispatch run nine-nine-path2 --pr 1100 --sha "+"b"*40+" 981;id",
            "/plasma-dispatch run nine-nine-path2 --pr 1100 --sha "+"b"*40+" 981 && true",
            "/plasma-dispatch run nine-nine-path2 --pr 1100 --sha "+"b"*40+" 982",
        ):
            event=self.event()
            event["comment"]["body"]=command
            with self.subTest(command=command),self.assertRaises(dev.Denied):
                dev.request(event,self.context())
        for field in ("GITHUB_ACTOR","GITHUB_REF","GITHUB_REPOSITORY"):
            ctx=self.context()
            ctx[field]="untrusted"
            with self.subTest(field=field),self.assertRaises(dev.Denied):
                dev.request(self.branch_event(),ctx)

    def test_generic_cpu_only_route_has_no_test_specific_task_allowlist(self):
        wf = WORKFLOW.read_text()
        guard = wf.split("  development-execute:", 1)[1].split(
            "  development-codex:", 1
        )[0].split("    if: >-", 1)[1].split("    runs-on:", 1)[0]
        self.assertIn("needs.development-authorize.result == 'success'", guard)
        self.assertIn("outputs.execution_path == 'path2-cli'", guard)
        self.assertIn('"cpu-only"', guard)
        self.assertNotIn("needs.development-claim.result == 'skipped'", guard)
        self.assertNotIn("'nine-nine-path2'", guard)
        self.assertNotIn("'auto4-premerge-path2'", guard)
        self.assertNotIn("'1055'", guard)
        self.assertNotIn("'b19fd8f6c9806e99678d8c5c71fc0f8634379ac3'", guard)
        self.assertIn("execution_capability: ${{ steps.approve.outputs.execution_capability }}", wf)
        self.assertIn("--execution-capability \"$EXECUTION_CAPABILITY\"", wf)

    def test_a2_hardware_claim_route_is_still_restricted(self):
        wf = WORKFLOW.read_text()
        guard = wf.split("  development-execute:", 1)[1].split(
            "  development-codex:", 1
        )[0].split("    if: >-", 1)[1].split("    runs-on:", 1)[0]
        self.assertIn("outputs.execution_capability == 'z2-cpu-only'", guard)
        self.assertIn("outputs.task_id == 'hil-a2-cpu-only'", guard)
        self.assertIn("needs.development-claim.result == 'success'", guard)
        self.assertIn("needs.development-claim.outputs.claim_ref ==", guard)
        self.assertIn("needs.development-claim.outputs.work_order_sha256 ==", guard)
        self.assertIn("github.run_attempt == 1", guard)
        self.assertIn("github.event.issue.number == 981", wf)
        self.assertIn("github.actor == 'physicslu'", wf)
        self.assertIn("needs.development-authorize.outputs.task_id == 'hil-a2-cpu-only'", wf)

    def test_task_names_do_not_set_cpu_capability_and_hardware_is_denied(self):
        base = copy.deepcopy(self.registry["tasks"]["nine-nine-path2"])
        for name in ("my-project-smoke", "eeprom-algorithm-unit", "maths-only"):
            reg = {
                "schema_version": dev.VERSION,
                "mode": "development",
                "tasks": {name: dict(base)},
            }
            self.assertEqual(dev.task_by_id(reg, name)["capability"], "cpu-only")
            self.assertEqual(
                dev.authorize(
                    self.branch_event(task=name), self.context(),
                    reg, pr_info=self.valid_pr()
                )["execution_capability"], "cpu-only"
            )
        for cap in ("z2-cpu-only", "usb", "hardware", "network", ""):
            bad = dict(base, capability=cap)
            with self.subTest(cap=cap), self.assertRaisesRegex(
                dev.Denied, "DEV_CAPABILITY_DENIED"
            ):
                dev.task_by_id({
                    "schema_version": dev.VERSION,
                    "mode": "development", "tasks": {"cpu-generic": bad},
                }, "cpu-generic")
        for field, bad in (("verification", "nine-nine-table-v1"),
                           ("verification", "unchecked")):
            bad_task = dict(base, **{field: bad})
            with self.subTest(verification=bad), self.assertRaisesRegex(
                dev.Denied, "TASK_VERIFICATION_DENIED"
            ):
                dev.task_by_id({
                    "schema_version": dev.VERSION,
                    "mode": "development", "tasks": {"cpu-generic": bad_task},
                }, "cpu-generic")
        legacy = dict(base)
        del legacy["capability"]
        self.assertIs(dev.task_by_id({
            "schema_version": dev.VERSION,
            "mode": "development", "tasks": {"legacy-cpu": legacy},
        }, "legacy-cpu"), legacy)

    def test_candidate_dispatcher_premerge_task_is_exact_cpu_only_sandbox(self):
        task=dev.task_by_id(self.registry,"candidate-dispatcher-premerge-sandbox")
        self.assertEqual(task["execution_path"],"path2-cli")
        self.assertEqual(task["capability"],"cpu-only")
        self.assertEqual(task["argv"],[])
        self.assertEqual(
            task["script"],
            "scripts/experiments/plasma_candidate_dispatcher_branch_smoke.py")
        source=(ROOT/task["script"]).read_text()
        self.assertIn('ROOT = Path("/work")',source)
        self.assertIn("WORKTREE_MUST_BE_READ_ONLY",source)
        self.assertIn("HOST_SYSFS_MOUNT_DENIED",source)
        self.assertIn("HOST_UDEV_MOUNT_DENIED",source)
        self.assertEqual(
            task["expected_stdout_sha256"],
            hashlib.sha256(
                b"CANDIDATE_DISPATCHER_PREMERGE_SWPC_BWRAP_STUB_PASS\n"
            ).hexdigest())

    def test_candidate_premerge_sandbox_rejects_host_credential_and_device_leaks(self):
        import importlib.util
        file=ROOT/"scripts/experiments/plasma_candidate_dispatcher_branch_smoke.py"
        spec=importlib.util.spec_from_file_location("plasma_cpu_sandbox_guard",file)
        module=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        clean={"HOME":"/tmp", "PATH":"/usr/bin:/bin", "PYTHONNOUSERSITE":"1"}
        module.check_isolation(environ=clean, exists=lambda path: False)
        for leaked in ("GITHUB_TOKEN","OPENAI_API_KEY","SSH_AUTH_SOCK","CODEX_HOME",
                       "AWS_SECRET_ACCESS_KEY","PLASMA_Z2_AUTH"):
            with self.subTest(env=leaked), self.assertRaisesRegex(
                AssertionError,"HOST_CREDENTIAL_ENV_EXPOSED"
            ):
                module.check_isolation(
                    environ={**clean,leaked:"sensitive"},exists=lambda path:False)
        for exposed in ("/home","/root","/dev/mem","/dev/uio0",
                        "/dev/ttyUSB0","/dev/bus/usb","/dev/serial"):
            with self.subTest(path=exposed), self.assertRaisesRegex(
                AssertionError,"HOST_PATH_EXPOSED"
            ):
                module.check_isolation(
                    environ=clean,exists=lambda path,p=exposed:path==p)
        for p,reason in (("/sys","HOST_SYSFS_MOUNT_DENIED"),
                         ("/run/udev","HOST_UDEV_MOUNT_DENIED")):
            with self.subTest(path=p),self.assertRaisesRegex(AssertionError,reason):
                module.check_isolation(
                    environ=clean,exists=lambda path,expected=p:path==expected)

    def test_cpu_only_sandbox_fails_closed_without_bwrap(self):
        task = copy.deepcopy(self.registry["tasks"]["nine-nine-path2"])
        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td)
            script = workspace / task["script"]
            script.parent.mkdir(parents=True)
            script.write_text("print('ok')\\n")
            with patch.object(dev.shutil, "which", return_value=None):
                with self.assertRaisesRegex(
                    dev.Denied, "CPU_ONLY_SANDBOX_UNAVAILABLE"
                ):
                    dev.run_task(task, workspace=workspace, sandbox=True)

    def test_cpu_only_sandbox_blocks_network_and_host_devices(self):
        task = copy.deepcopy(self.registry["tasks"]["nine-nine-path2"])
        stdout = (ROOT / task["script"]).read_bytes()
        # The stub preserves the ordinary SHA receipt while inspecting the
        # real argv. This is an offline sandbox-contract test, not SWPC proof.
        captured = []
        class Child:
            returncode = 0
            stdout = (ROOT / task["script"]).read_text()[:0].encode()
            stderr = b""
        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td)
            script = workspace / task["script"]
            script.parent.mkdir(parents=True)
            script.write_text("print('sandbox-test')\\n")
            expected = b"sandbox-test\\n"
            task["expected_stdout_sha256"] = hashlib.sha256(expected).hexdigest()
            def fake_executor(command, **kwargs):
                captured.append((command, kwargs))
                return type("Child", (), {
                    "returncode": 0, "stdout": expected, "stderr": b"",
                })()
            # The synthetic executor never launches the wrapper; use a file
            # present on hosted CI as its path for this argv contract test.
            with patch.object(dev.shutil, "which", return_value="/usr/bin/python3"), \
                    patch.object(dev.sys, "executable", "/usr/bin/python3"):
                receipt = dev.run_task(
                    task, workspace=workspace,
                    executor=fake_executor, sandbox=True,
                )
            self.assertEqual(receipt["status"], "PASS")
            command, kwargs = captured[0]
            self.assertIn("--unshare-all", command)
            self.assertIn("--clearenv", command)
            self.assertIn("--die-with-parent", command)
            self.assertIn("--dev", command)
            self.assertIn("--ro-bind", command)
            self.assertIn("-I", command)
            self.assertIn("-S", command)
            self.assertNotIn("--share-net", command)
            self.assertNotIn("--bind", command)
            self.assertEqual(kwargs["timeout"], 40)

    def test_sha_only_candidate_cli_preserves_real_stdout_not_fixed_9x9(self):
        with tempfile.TemporaryDirectory() as td:
            work=Path(td)
            script=work/"scripts/experiments/plasma_branch_smoke.py"
            script.parent.mkdir(parents=True)
            script.write_text("print('branch-only-test')\n")
            output=b"branch-only-test\n"
            task={
                "script":"scripts/experiments/plasma_branch_smoke.py",
                "argv":[],
                "verification":"sha256-only",
                "expected_stdout_sha256":hashlib.sha256(output).hexdigest(),
            }
            receipt=dev.run_task(task,workspace=work,evidence_dir=work)
            self.assertEqual(receipt["status"],"PASS")
            self.assertEqual(receipt["stdout_sha256"],
                             task["expected_stdout_sha256"])
            self.assertEqual(
                (work/"plasma-path2-stdout.txt").read_bytes(),output)
            self.assertEqual(
                (work/"plasma-path2-stderr.txt").read_bytes(),b"")

    def test_relative_candidate_workspace_executes_single_prefix_and_captures_stdout(self):
        # Mirrors the live SWPC Path 2 call: --workspace candidate.
        # The earlier implementation produced candidate/candidate/scripts/...
        # after switching cwd and exited 2; this must execute real Python.
        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td) / "candidate"
            script = workspace / "scripts/experiments/plasma_auto4_relative_probe.py"
            script.parent.mkdir(parents=True)
            script.write_text("print('relative-workspace-pass')\n", encoding="utf-8")
            expected = b"relative-workspace-pass\n"
            task = {
                "script": "scripts/experiments/plasma_auto4_relative_probe.py",
                "argv": [],
                "verification": "sha256-only",
                "expected_stdout_sha256": hashlib.sha256(expected).hexdigest(),
            }
            previous = Path.cwd()
            try:
                os.chdir(td)
                receipt = dev.run_task(
                    task, workspace=Path("candidate"), evidence_dir=Path("candidate"),
                )
            finally:
                os.chdir(previous)
            self.assertEqual(receipt["status"], "PASS")
            self.assertEqual(receipt["exit_code"], 0)
            self.assertEqual((workspace / "plasma-path2-stdout.txt").read_bytes(),
                             expected)
            self.assertEqual((workspace / "plasma-path2-stderr.txt").read_bytes(), b"")

    def test_candidate_script_cannot_escape_through_parent_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td) / "candidate"
            outside = Path(td) / "outside"
            outside.mkdir()
            (outside / "escape.py").write_text("print('outside')\n", encoding="utf-8")
            (workspace / "scripts").mkdir(parents=True)
            (workspace / "scripts/experiments").symlink_to(
                outside, target_is_directory=True,
            )
            task = {
                "script": "scripts/experiments/escape.py",
                "argv": [],
                "expected_stdout_sha256": "0" * 64,
            }
            with self.assertRaisesRegex(dev.Denied, "SCRIPT_NOT_FOUND"):
                dev.run_task(task, workspace=workspace)

    def test_worker_requires_authorization_digest_and_matching_pr(self):
        with tempfile.TemporaryDirectory() as td:
            work=Path(td)
            reg=work/"registry.json"
            reg.write_text(json.dumps(self.registry))
            eventfile=work/"event.json"
            eventfile.write_text(json.dumps(self.branch_event()))
            env=self.context() | {
                "RUNNER_NAME":"SWPC-plasma-codex",
                "RUNNER_ENVIRONMENT":"self-hosted",
            }
            args=["execute","--event",str(eventfile),
                  "--registry",str(reg),"--workspace",str(work),
                  "--trusted-sha","a"*40,"--pinned-sha","b"*40,
                  "--pr-number","1100",
                  "--registry-sha256",hashlib.sha256(reg.read_bytes()).hexdigest()]
            from io import StringIO
            from contextlib import redirect_stdout
            with patch.dict(os.environ,env):
                with patch.object(dev,"live_pr_metadata", return_value=None), patch.object(dev,"run_task",return_value={"status":"PASS"}) as mock, patch.object(dev.os,"geteuid",return_value=1000):
                    with redirect_stdout(StringIO()) as out:
                        self.assertEqual(self._call_main(args),0)
                    self.assertEqual(json.loads(out.getvalue())["pinned_sha"],"b"*40)
                    mock.assert_called_once()
                for index,incorrect in (
                    (args.index("--pr-number")+1,"1200"),
                    (args.index("--pinned-sha")+1,"c"*40),
                    (args.index("--trusted-sha")+1,"d"*40),
                    (args.index("--registry-sha256")+1,"0"*64),
                ):
                    tampered=list(args)
                    tampered[index]=incorrect
                    with self.subTest(index=index), redirect_stdout(StringIO()) as out:
                        self.assertEqual(self._call_main(tampered),2)
                        self.assertEqual(json.loads(out.getvalue())["status"],
                                         "NOT_RUN_OR_FAIL")

    @staticmethod
    def _call_main(args):
        with patch.object(sys,"argv",["dispatch.py",*args]):
            return dev.main()

    def test_codex_can_repair_existing_source_and_return_text_evidence(self):
        task=dict(self.registry["tasks"]["nine-nine-path3"])
        task["output_format"]="text"
        del task["expected_stdout_sha256"]  # New task: output is not known yet.
        dev.task_by_id({**self.registry,"tasks":{"branch-codex":task}},
                       "branch-codex")
        with tempfile.TemporaryDirectory() as td:
            work=Path(td)
            source=work/task["output_path"]
            source.parent.mkdir(parents=True)
            source.write_text("print('wrong')\n")
            class Result:
                returncode=0
                stdout=b"fake Codex independently repaired and tested"
                stderr=b""
            def fake_codex(command, **kwargs):
                source.write_text("print('corrected')\n")
                source.with_suffix(".txt").write_text("corrected\n")
                source.with_suffix(".test.log").write_text(
                    "python3 -B generated.py\n1 positive PASS\nexit=0\n")
                return Result()
            receipt=dev.run_codex_task(task,workspace=work,
                                       executor=fake_codex)
            self.assertEqual(receipt["status"],"EVIDENCE_READY_REVIEW_REQUIRED")
            self.assertTrue(receipt["output_path"].endswith(".txt"))
            self.assertEqual(source.read_text(),"print('corrected')\n")
            self.assertIn("corrected",source.with_suffix(".txt").read_text())

    def test_one_trusted_main_dispatcher_two_checkouts_no_task_workflow(self):
        wf=WORKFLOW.read_text()
        self.assertIn("path: trusted",wf)
        self.assertIn("path: candidate",wf)
        self.assertIn("gh api \"repos/physicslu/plasma/pulls/$PR_NUMBER\"",wf)
        self.assertIn("trusted/scripts/plasma_development_dispatch.py",wf)
        self.assertIn("candidate/specs/engineering-dispatch/development-tasks-v1.json",wf)
        self.assertIn("needs.development-authorize.outputs.pinned_sha",wf)
        self.assertIn("runner.temp",wf)
        self.assertIn("plasma-path2-stdout.txt",wf)
        self.assertIn("candidate/scripts/experiments/plasma_*_generated.csv",wf)
        self.assertIn("candidate/scripts/experiments/plasma_*_generated.txt",wf)
        self.assertIn("plasma-path3-source.patch",wf)
        self.assertNotIn("plasma-path3-nine-nine.yml",wf)
        self.assertIn("github.event_name == 'issue_comment'",wf)


class DevelopmentPath3Contracts(DevelopmentPath2Contracts):
    @classmethod
    def setUpClass(cls):
        cls.registry=json.loads(REGISTRY.read_text())
        cls.task=dev.task_by_id(cls.registry,"nine-nine-path3")

    def event(self):
        value=super().event()
        value["comment"]["body"]="/plasma-dispatch run nine-nine-path3 981"
        return value

    def test_owner_issue_comment_authorizes_one_pinned_task(self):
        plan=dev.authorize(self.event(),self.context(),self.registry)
        self.assertEqual(plan["task_id"],"nine-nine-path3")
        self.assertEqual(plan["execution_path"],"path3-codex")
        self.assertEqual(plan["pinned_sha"],"a"*40)

    def test_real_reference_runs_as_bounded_process_in_hosted_ci(self):
        self.assertEqual(self.task["execution_path"], "path3-codex")
        self.assertIn("independently check all 81", self.task["objective"])
        self.assertNotIn("print(", self.task["objective"])
        self.assertEqual(self.task["expected_stdout_sha256"],
                         "142d9b788a5902e98048690e75e9d91ac8e22334c592f7e2e5a93e8bc878bc5d")

    def test_registry_refuses_arbitrary_commands_and_paths(self):
        for path in ("/tmp/payload.py",
                     "scripts/experiments/../../../tmp/evil.py",
                     "scripts/experiments/plasma_x_generated.sh",
                     "scripts/experiments/x.py"):
            task=copy.deepcopy(self.registry)
            task["tasks"]["nine-nine-path3"]["output_path"]=path
            with self.subTest(path=path), self.assertRaises(dev.Denied):
                dev.task_by_id(task,"nine-nine-path3")
        for prompt in ("", "x\x00malicious", "a"*8193):
            task=copy.deepcopy(self.registry)
            task["tasks"]["nine-nine-path3"]["objective"]=prompt
            with self.assertRaises(dev.Denied):
                dev.task_by_id(task,"nine-nine-path3")
        task=copy.deepcopy(self.registry)
        task["tasks"]["nine-nine-path3"]["argv"]=["sudo"]
        with self.assertRaisesRegex(dev.Denied,"TASK_FIELDS_DENIED"):
            dev.task_by_id(task,"nine-nine-path3")

    def test_fake_codex_returns_unreviewed_evidence_without_local_reexecution(self):
        # Fake agent deliberately emits an incorrect multiplication; runner
        # only collects evidence and must NOT certify PASS or execute Python.
        program='print("a,b,product")\nprint("1,1,999")\n'
        csv='a,b,product\n1,1,999\n'
        report='python3 generated.py > generated.csv\nFAIL: 1/81\nexit=0\n'
        with tempfile.TemporaryDirectory() as td:
            work=Path(td)
            target=work/self.task["output_path"]
            target.parent.mkdir(parents=True)
            calls=[]
            class Result:
                returncode=0
                stdout=b"fake Codex CLI session"
                stderr=b""
            def fake_codex(command, **kwargs):
                calls.append((command,kwargs))
                target.write_text(program)
                target.with_suffix(".csv").write_text(csv)
                target.with_suffix(".test.log").write_text(report)
                return Result()
            receipt=dev.run_codex_task(self.task,workspace=work,executor=fake_codex)
            self.assertEqual(receipt["status"],"EVIDENCE_READY_REVIEW_REQUIRED")
            self.assertEqual(receipt["codex_exit_code"],0)
            self.assertEqual(receipt["acceptance"],
                             "CHATGPT_REVIEW_OF_REAL_OUTPUT_AND_TEST_LOG")
            self.assertEqual(receipt["output_sha256"],
                             hashlib.sha256(csv.encode()).hexdigest())
            self.assertEqual(receipt["test_log_sha256"],
                             hashlib.sha256(report.encode()).hexdigest())
            self.assertNotIn("rows",receipt)
            self.assertNotIn("PASS",receipt["status"])
            self.assertEqual(len(calls),1)  # No second Python subprocess.
            self.assertEqual(calls[0][0][0],"codex")
            self.assertIn("--json",calls[0][0])
            self.assertEqual(calls[0][0], ["codex", "exec", "--json", "--sandbox", "workspace-write", "-"])
            self.assertTrue((work/".plasma-path3-evidence/codex.log").is_file())
            self.assertEqual(receipt["codex_usage"]["status"],"unavailable")
            self.assertIsNone(receipt["codex_usage"]["input_tokens"])
            self.assertEqual(receipt["codex_model_selection"]["model"]["source"], "NOT_AVAILABLE")
            self.assertEqual(receipt["codex_model_selection"]["reasoning_effort"]["source"], "NOT_AVAILABLE")

    def test_codex_requested_model_effort_source_and_conflicts(self):
        run = ["codex", "--model", "gpt-6-sol", "-c",
               'model_reasoning_effort="medium"', "exec", "--json", "-"]
        result = dev.codex_requested_model_settings(run)
        self.assertEqual(result, {
            "schema_version": 1,
            "model": {"value": "gpt-6-sol", "source": "cli_requested"},
            "reasoning_effort": {"value": "medium", "source": "cli_requested"},
        })
        equivalent = ["codex", "--model=gpt-6-sol",
                      "--config=model_reasoning_effort=medium", "exec"]
        self.assertEqual(dev.codex_requested_model_settings(equivalent), result)
        for argv in (
            ["codex", "--model", "gpt-6-sol", "-c", "model=gpt-5", "exec"],
            ["codex", "-c", "model_reasoning_effort=medium",
             "-c", "model_reasoning_effort=high", "exec"],
        ):
            with self.subTest(argv=argv):
                result = dev.codex_requested_model_settings(argv)
                self.assertTrue(any(v["source"] == "NOT_AVAILABLE"
                                    for k, v in result.items() if k != "schema_version"))
                self.assertNotIn("runtime_observed", json.dumps(result))

    def test_codex_model_settings_fail_closed_on_untrusted_values(self):
        cases = [
            ["codex", "exec", "--json", "-"],
            ["codex", "--model", "gpt-6-sol\nINJECT", "exec"],
            ["codex", "--model", "-c", "exec"],
            ["codex", "-c", "model_reasoning_effort=ultra", "exec"],
            ["codex", "-c", "model_reasoning_effort=high\nSECRET", "exec"],
            ["codex", "-c", "api_key=DO_NOT_RECORD", "exec"],
            ["codex", "--", "--model", "gpt-6-sol", "exec"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                result = dev.codex_requested_model_settings(argv)
                self.assertTrue(all(v["source"] == "NOT_AVAILABLE"
                                    for k, v in result.items() if k != "schema_version"))
                self.assertTrue(all(v["value"] is None
                                    for k, v in result.items() if k != "schema_version"))
                self.assertNotIn("SECRET", json.dumps(result))
                self.assertNotIn("DO_NOT_RECORD", json.dumps(result))

    def test_codex_runtime_fields_without_verified_schema_are_not_evidence(self):
        # Upstream codex exec JSONL lacks effective model/effort in its
        # documented event contract; arbitrary extra keys are not proof.
        stream = [
            {"type": "thread.started",
             "thread_id": "0199a213-81c0-7800-8aa1-bbab2a035a53",
             "model": "gpt-6-sol", "reasoning_effort": "high"},
            {"type": "turn.started", "model": "gpt-6-sol",
             "reasoning_effort": "high"},
            {"type": "turn.completed",
             "usage": {"input_tokens": 1, "cached_input_tokens": 0,
                       "output_tokens": 1},
             "model": "gpt-6-sol", "reasoning_effort": "high"},
        ]
        class Result:
            returncode = 0
            stderr = b""
            stdout = ("\n".join(json.dumps(event) for event in stream)
                      + "\n").encode()
        with tempfile.TemporaryDirectory() as td:
            receipt = dev.run_codex_task(
                self.task, workspace=Path(td),
                executor=lambda *args, **kwargs: Result())
            model = receipt["codex_model_selection"]
            self.assertEqual(model["model"],
                             {"value": None, "source": "NOT_AVAILABLE"})
            self.assertEqual(model["reasoning_effort"],
                             {"value": None, "source": "NOT_AVAILABLE"})
            self.assertEqual(receipt["codex_usage"]["input_tokens"], 1)
            self.assertNotIn("gpt-6-sol", json.dumps(receipt))

    def test_path3_invocation_preserves_execution_receipt_without_prompt_assertions(self):
        seen = []
        class Result:
            returncode = 0
            stdout = b""
            stderr = b""
        def fake(command, **kwargs):
            seen.append((list(command), kwargs["input"]))
            return Result()
        with tempfile.TemporaryDirectory() as td:
            receipt = dev.run_codex_task(
                self.task, workspace=Path(td), executor=fake)
        self.assertEqual(len(seen), 1)
        audit = receipt["codex_context_audit"]
        self.assertEqual(audit["model_request_count_status"], "NOT_AVAILABLE")
        self.assertIsNone(audit["model_request_count"])
        self.assertIsNone(audit["repo_root_agents_bytes"])
        self.assertEqual(audit["actual_instruction_load_status"], "NOT_VERIFIED")
        argv = seen[0][0]
        self.assertEqual(argv, ["codex", "exec", "--json", "--sandbox", "workspace-write", "-"])

    def test_jsonl_usage_receipt_and_secret_redaction(self):
        secret = "PROMPT_AND_CREDENTIAL_SHOULD_NEVER_APPEAR"
        thread = "0199a213-81c0-7800-8aa1-bbab2a035a53"
        events = [
            {"type": "thread.started", "thread_id": thread},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message",
                "text": secret, "command": secret}},
            {"type": "turn.completed", "usage": {
                "input_tokens": 24763, "cached_input_tokens": 24448,
                "output_tokens": 122, "reasoning_output_tokens": 9}},
        ]
        class Result:
            returncode = 0
            stdout = ("\n".join(json.dumps(item) for item in events) + "\n").encode()
            stderr = secret.encode()
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            receipt = dev.run_codex_task(
                self.task, workspace=work, executor=lambda *a, **kw: Result())
            self.assertEqual(receipt["codex_usage"], {
                "schema_version": 1, "source": "codex_exec_jsonl",
                "status": "reported", "session_id": thread,
                "input_tokens": 24763, "cached_input_tokens": 24448,
                "output_tokens": 122})
            log = (work / receipt["codex_log_path"]).read_text()
            usage = (work / receipt["codex_usage_path"]).read_text()
            self.assertNotIn(secret, log + usage + json.dumps(receipt))
            self.assertIn("[codex turn.completed]", log)
            self.assertEqual(json.loads(usage), receipt["codex_usage"])
            self.assertEqual(hashlib.sha256(usage.encode()).hexdigest(),
                             receipt["codex_usage_sha256"])

    def test_usage_missing_invalid_and_oversized_events_fail_closed(self):
        cases = [
            (b'{"type":"turn.completed","usage":{"input_tokens":10,'
             b'"cached_input_tokens":11,"output_tokens":1}}\n', "invalid"),
            (b'{"type":"turn.completed","usage":{"input_tokens":true,'
             b'"cached_input_tokens":0,"output_tokens":1}}\n', "invalid"),
            (b'{"type":"turn.started"}\n', "unavailable"),
            (b'{"type": {}, "text":"bad kind"}\n', "unavailable"),
        ]
        for stream, status in cases:
            with self.subTest(stream=stream):
                collector = dev.CodexUsageCollector()
                safe = collector.feed(stream[:7]) + collector.feed(stream[7:])
                safe += collector.finish()
                self.assertNotIn(b"bad kind", safe)
                self.assertEqual(collector.snapshot()["status"], status)
                self.assertIsNone(collector.snapshot()["input_tokens"])
        collector = dev.CodexUsageCollector()
        safe = collector.feed(b'{"type":"item.started","secret":"' +
                              b'X' * (collector.MAX_LINE + 1))
        safe += collector.feed(b'"}\n') + collector.finish()
        self.assertIn(b"oversized event omitted", safe)
        self.assertNotIn(b'X', safe)
        self.assertIsNone(collector.snapshot()["input_tokens"])

    def test_codex_monitor_category_allowlist_preserves_evidence_bytes(self):
        events = [
            {"type": "item.started", "item": {
                "type": "command_execution", "command": "TOP_SECRET"}},
            {"type": "item.updated", "item": {
                "type": "agent_message", "text": "PRIVATE_MESSAGE"}},
            {"type": "item.completed", "item": {
                "type": "file_change", "changes": "PRIVATE_DIFF"}},
            {"type": "item.started", "item": {
                "type": "custom_EXFILTRATE", "command": "TOP_SECRET"}},
            {"type": "item.started", "item": {
                "type": "command_execution\nINJECTED", "command": "TOP_SECRET"}},
        ]
        stream = (b"\n".join(json.dumps(e).encode() for e in events) + b"\n")
        evidence = dev.CodexUsageCollector()
        monitor = dev.CodexUsageCollector(monitor_only=True)
        recorded = evidence.feed(stream) + evidence.finish()
        visible = monitor.feed(stream[:11]) + monitor.feed(stream[11:]) + monitor.finish()
        self.assertIn(b"[codex item.started]", recorded)
        self.assertNotIn(b"command_execution", recorded)
        self.assertIn(b"[codex command_execution.started]", visible)
        self.assertIn(b"[codex agent_message.updated]", visible)
        self.assertIn(b"[codex file_change.completed]", visible)
        self.assertIn(b"[codex item.started]", visible)
        for secret in (b"TOP_SECRET", b"PRIVATE_MESSAGE", b"PRIVATE_DIFF",
                       b"custom_EXFILTRATE", b"INJECTED"):
            self.assertNotIn(secret, visible + recorded)

    def test_codex_failure_preserves_session_log(self):
        with tempfile.TemporaryDirectory() as td:
            work=Path(td)
            target=work/self.task["output_path"]
            target.parent.mkdir(parents=True)
            class Failure:
                returncode=5
                stdout=b"attempt failed"
                stderr=b"problem detail"
            receipt=dev.run_codex_task(self.task,workspace=work,
                                       executor=lambda *args,**kwargs:Failure())
            self.assertEqual(receipt["status"],"CODEX_EXECUTION_FAILED_REVIEW_REQUIRED")
            self.assertEqual(receipt["failure_reason"],"CODEX_CLI_NONZERO")
            self.assertEqual(receipt["codex_exit_code"],5)
            self.assertFalse(receipt["evidence_complete"])
            self.assertNotIn("PASS",receipt["status"])
            log=(work/".plasma-path3-evidence/codex.log").read_text()
            self.assertIn("unstructured output omitted",log)
            self.assertIn("stderr omitted",log)
            self.assertNotIn("attempt failed",log)
            self.assertNotIn("problem detail",log)
            self.assertEqual(receipt["codex_usage"]["status"],"unavailable")
            self.assertEqual(receipt["codex_log_sha256"],
                             hashlib.sha256(log.encode()).hexdigest())

    def test_guarded_hardware_report_completeness_is_metadata(self):
        task = self.task | {"work_order_scope": "guarded-hardware"}
        with tempfile.TemporaryDirectory() as td:
            class Incomplete:
                returncode = 0
                stdout = b""
                stderr = b""
            receipt = dev.run_codex_task(
                task, workspace=Path(td),
                executor=lambda *args, **kwargs: Incomplete())
            self.assertEqual(receipt["status"], "EVIDENCE_READY_REVIEW_REQUIRED")
            self.assertNotIn("failure_reason", receipt)
            self.assertFalse(receipt["evidence_complete"])

    def test_codex_zero_exit_keeps_host_only_incomplete_evidence_as_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            class Incomplete:
                returncode=0
                stdout=b"output without reviewed evidence"
                stderr=b""
            receipt=dev.run_codex_task(
                self.task,workspace=Path(td),
                executor=lambda *args,**kwargs:Incomplete())
            self.assertEqual(receipt["status"], "EVIDENCE_READY_REVIEW_REQUIRED")
            self.assertNotIn("failure_reason", receipt)
            self.assertEqual(receipt["codex_exit_code"],0)
            self.assertFalse(receipt["evidence_complete"])
            self.assertTrue((Path(td)/".plasma-path3-evidence/codex.log").exists())

    def test_codex_failure_retains_partial_report_and_never_auto_retries(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            calls=[]
            class Failed:
                returncode=7
                stdout=b"compile FAIL, retry within Codex failed"
                stderr=b""
            def executor(command,**kwargs):
                calls.append(command)
                (root/".plasma-path3-evidence/engineering-report.md").write_text(
                    "Attempt 1 FAIL, fixed; attempt 2 FAIL. Real execution NOT_RUN.\n")
                return Failed()
            receipt=dev.run_codex_task(self.task,workspace=root,
                                       executor=executor)
            self.assertEqual(len(calls),1)  # One Codex job, NO supervisor retries.
            self.assertEqual(receipt["codex_exit_code"],7)
            self.assertTrue(receipt["evidence_complete"])
            self.assertEqual(receipt["status"],"CODEX_EXECUTION_FAILED_REVIEW_REQUIRED")
            self.assertIn("engineering_report_sha256",receipt)

    def test_worker_admission_rechecks_three_sha_boundaries(self):
        class Args:
            action="execute-codex"
            trusted_sha="a"*40
            pinned_sha="a"*40
            pr_number=0
            execution_capability=None

        with tempfile.TemporaryDirectory() as td:
            args=Args()
            args.workspace=Path(td)
            args.registry=Path(td)/"tasks.json"
            args.registry.write_text(json.dumps(self.registry))
            args.registry_sha256=hashlib.sha256(args.registry.read_bytes()).hexdigest()
            req={"trusted_sha":"a"*40,"source_sha":"a"*40,
                 "pr_number":0,"task_id":"nine-nine-path3"}
            env={"RUNNER_ENVIRONMENT":"self-hosted",
                 "RUNNER_NAME":"SWPC-plasma-codex"}
            with patch.dict(os.environ,env), patch.object(os,"geteuid",return_value=1000):
                result=dev.worker_admission(req,args,self.registry)
                self.assertEqual(result["status"],"WORKER_SOURCE_ADMITTED")
                self.assertEqual(result["trusted_sha"],"a"*40)
                self.assertEqual(result["pinned_sha"],"a"*40)
                self.assertEqual(result["registry_sha256"],args.registry_sha256)
                for attr,bad,reason in (
                    ("trusted_sha","f"*40,"AUTHORIZED_SOURCE_MISMATCH"),
                    ("pinned_sha","f"*40,"AUTHORIZED_SOURCE_MISMATCH"),
                    ("registry_sha256","0"*64,"AUTHORIZED_REGISTRY_MISMATCH"),
                    ("execution_capability","cpu-only","CAPABILITY_ROUTE_MISMATCH"),
                ):
                    original=getattr(args,attr)
                    setattr(args,attr,bad)
                    with self.subTest(attr=attr),self.assertRaisesRegex(dev.Denied,reason):
                        dev.worker_admission(req,args,self.registry)
                    setattr(args,attr,original)
                with patch.dict(os.environ,{"RUNNER_NAME":"OTHER"}):
                    self.assertEqual(dev.worker_admission(req,args,self.registry)["status"],
                                     "WORKER_SOURCE_ADMITTED")
                with patch.object(os,"geteuid",return_value=0):
                    with self.assertRaisesRegex(dev.Denied,"SWPC_RUNNER_DENIED"):
                        dev.worker_admission(req,args,self.registry)

    def test_main_failure_receipt_exits_nonzero_after_worker_admission(self):
        from contextlib import redirect_stdout
        from io import StringIO
        with tempfile.TemporaryDirectory() as td:
            work=Path(td)/"candidate"
            work.mkdir()
            event_file=Path(td)/"event.json"
            event_file.write_text(json.dumps(self.event()))
            registry=Path(td)/"tasks.json"
            registry.write_text(json.dumps(self.registry))
            digest=hashlib.sha256(registry.read_bytes()).hexdigest()
            argv=["execute-codex","--event",str(event_file),
                  "--registry",str(registry),"--workspace",str(work),
                  "--trusted-sha","a"*40,"--pinned-sha","a"*40,
                  "--pr-number","0","--registry-sha256",digest]
            env={**self.context(),
                 "RUNNER_ENVIRONMENT":"self-hosted",
                 "RUNNER_NAME":"SWPC-plasma-codex"}
            failures=[
                ({"status":"CODEX_EXECUTION_FAILED_REVIEW_REQUIRED",
                  "codex_exit_code":7},2),
                ({"status":"CODEX_EVIDENCE_INCOMPLETE_REVIEW_REQUIRED",
                  "codex_exit_code":0},2),
                ({"status":"EVIDENCE_READY_REVIEW_REQUIRED",
                  "codex_exit_code":0},0),
            ]
            with patch.dict(os.environ,env),patch.object(os,"geteuid",return_value=1000):
                for receipt,expected_exit in failures:
                    with self.subTest(receipt=receipt),patch.object(
                            dev,"run_codex_task",return_value=receipt) as agent:
                        with redirect_stdout(StringIO()) as output:
                            with patch.object(sys,"argv",["dispatch.py",*argv]):
                                rc=dev.main()
                        self.assertEqual(rc,expected_exit)
                        result=json.loads(output.getvalue())
                        self.assertEqual(result["status"],receipt["status"])
                        self.assertEqual(result["worker_admission"]["status"],
                                         "WORKER_SOURCE_ADMITTED")
                        agent.assert_called_once()
                bad=list(argv)
                bad[bad.index("--registry-sha256")+1]="0"*64
                with patch.object(dev,"run_codex_task") as agent:
                    with redirect_stdout(StringIO()) as output:
                        with patch.object(sys,"argv",["dispatch.py",*bad]):
                            rc=dev.main()
                    self.assertEqual(rc,2)
                    self.assertEqual(json.loads(output.getvalue())["reason"],
                                     "AUTHORIZED_REGISTRY_MISMATCH")
                    agent.assert_not_called()

    def test_hidden_codex_and_test_logs_are_archived_without_broad_hidden_upload(self):
        workflow=WORKFLOW.read_text()
        codex_job=workflow.split("  development-codex:",1)[1].split(
            "\n  authorize:",1)[0]
        self.assertIn("Collect Path 3 evidence even when Codex",codex_job)
        self.assertIn("tar -C candidate -czf",codex_job)
        self.assertIn("-- .plasma-path3-evidence",codex_job)
        self.assertIn("plasma-path3-engineering-evidence.tar.gz.sha256",codex_job)
        self.assertIn("PATH3_EVIDENCE_SYMLINK_DENIED",codex_job)
        self.assertNotIn("include-hidden-files: true",codex_job)
        # Simulate the exact GNU tar packaging command on temporary files,
        # without dispatching an Action or executing a Codex/host process.
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            candidate=root/"candidate"
            hidden=candidate/".plasma-path3-evidence"
            hidden.mkdir(parents=True)
            (hidden/"codex.log").write_text("Codex exit 0\n")
            (hidden/"triangular.test.log").write_text("12 rows PASS\n")
            archive=root/"evidence.tar.gz"
            proc=subprocess.run(
                ["tar","-C",str(candidate),"-czf",str(archive),
                 "--",".plasma-path3-evidence"],
                capture_output=True,check=False)
            self.assertEqual(proc.returncode,0,proc.stderr)
            with tarfile.open(archive,"r:gz") as t:
                names=set(t.getnames())
                self.assertIn(".plasma-path3-evidence/codex.log",names)
                self.assertIn(".plasma-path3-evidence/triangular.test.log",names)
                self.assertEqual(t.extractfile(
                    ".plasma-path3-evidence/codex.log").read(),
                    b"Codex exit 0\n")

    def test_workflow_has_unconditional_evidence_step_and_keeps_job_failure(self):
        wf=WORKFLOW.read_text()
        job=wf.split("  development-codex:",1)[1].split("\n  authorize:",1)[0]
        self.assertIn("Collect Path 3 evidence even when Codex",job)
        self.assertIn("if: always()",job)
        self.assertIn("git -C candidate diff --binary HEAD",job)
        self.assertIn("git -C candidate ls-files --others --exclude-standard -z",job)
        self.assertIn("plasma-path3-source.patch.sha256",job)
        self.assertLess(job.index("Collect Path 3 evidence even when"),
                        job.index("actions/upload-artifact@"))
        self.assertEqual(job.count("scripts/plasma_development_dispatch.py execute-codex"),1)
        self.assertNotIn("continue-on-error: true",job)
        self.assertNotIn("|| true",job)

    def test_path3_publisher_is_pr_pinned_and_keeps_token_out_of_codex(self):
        workflow = WORKFLOW.read_text()
        job = workflow.split("  development-codex:", 1)[1].split(
            "\n  authorize:", 1)[0]
        self.assertIn("contents: write  # trusted publisher", job)
        self.assertIn("Publish successful Path 3 edits to the exact authorized PR", job)
        self.assertIn("git -C candidate diff --cached --check", job)
        self.assertIn("p[\"head\"][\"sha\"]==sys.argv[1]", job)
        self.assertIn("git -C candidate push origin", job)
        self.assertIn("GIT_ASKPASS=", job)
        self.assertIn("persist-credentials: false", job)
        self.assertLess(job.index("Collect Path 3 evidence even when"),
                        job.index("Publish successful Path 3 edits"))
        self.assertLess(job.index("Publish successful Path 3 edits"),
                        job.index("actions/upload-artifact@"))
        self.assertIn("os.environ.pop(\"GH_TOKEN\", None)",
                      (ROOT / "scripts/plasma_development_dispatch.py").read_text())
        self.assertIn('"GH_TOKEN", "GITHUB_TOKEN"',
                      (ROOT / "scripts/plasma_development_codex_sandbox.py").read_text())

    def test_path3_publisher_stages_source_without_build_or_evidence(self):
        job=WORKFLOW.read_text().split("  development-codex:",1)[1].split(
            "\n  authorize:",1)[0]
        publisher=job.split("Publish successful Path 3 edits to the exact authorized PR",1)[1]
        add="git -C candidate add -A"
        exclude="git -C candidate reset -q HEAD -- pl/build .plasma-path3-evidence"
        self.assertIn(add+"\n",publisher)
        self.assertIn(exclude+"\n",publisher)
        self.assertLess(publisher.index(add),publisher.index(exclude))
        self.assertNotIn("git -C candidate add -f",publisher)

        def git(candidate,*args):
            return subprocess.run(["git","-C",str(candidate),*args],
                                  text=True,capture_output=True,check=True).stdout

        with tempfile.TemporaryDirectory() as td:
            candidate=Path(td)/"candidate"
            candidate.mkdir()
            git(candidate,"init","-q")
            git(candidate,"config","user.name","Path 3 test")
            git(candidate,"config","user.email","path3@example.invalid")
            (candidate/"source-modified.txt").write_text("old\n")
            (candidate/"source-deleted.txt").write_text("delete\n")
            build=candidate/"pl/build"
            build.mkdir(parents=True)
            (build/"tracked.txt").write_text("old build\n")
            evidence=candidate/".plasma-path3-evidence"
            evidence.mkdir()
            (evidence/"tracked.log").write_text("old evidence\n")
            git(candidate,"add","-A")
            git(candidate,"commit","-qm","baseline")
            (candidate/".gitignore").write_text("pl/build/\n")
            git(candidate,"add",".gitignore")
            git(candidate,"commit","-qm","ignore build")

            (candidate/"source-modified.txt").write_text("new\n")
            (candidate/"source-deleted.txt").unlink()
            (candidate/"source-added.txt").write_text("added\n")
            (build/"tracked.txt").write_text("changed build\n")
            (build/"nested").mkdir()
            (build/"nested/ignored.bin").write_bytes(b"build output")
            (evidence/"tracked.log").unlink()
            (evidence/"new.log").write_text("private evidence\n")

            stage=subprocess.run(["bash","-euo","pipefail","-c",
                                  add+"\n"+exclude],cwd=td,
                                 text=True,capture_output=True)
            self.assertEqual(stage.returncode,0,stage.stderr)
            self.assertEqual(git(candidate,"diff","--cached","--name-status").splitlines(),
                             ["A\tsource-added.txt","D\tsource-deleted.txt",
                              "M\tsource-modified.txt"])
            git(candidate,"diff","--cached","--check")
            self.assertEqual(git(candidate,"ls-files","pl/build/nested/ignored.bin"),"")

            git(candidate,"reset","-q","--hard","HEAD")
            (build/"nested").mkdir(exist_ok=True)
            (build/"nested/ignored.bin").write_bytes(b"build output")
            (evidence/"new.log").write_text("private evidence\n")
            stage=subprocess.run(["bash","-euo","pipefail","-c",
                                  add+"\n"+exclude],cwd=td,
                                 text=True,capture_output=True)
            self.assertEqual(stage.returncode,0,stage.stderr)
            self.assertEqual(git(candidate,"diff","--cached","--name-only"),"")

    def test_development_path3_supports_vivado_and_full_source_edits(self):
        # Stub-only contract: no Vivado or physical device is invoked by CI.
        task={
            "execution_path":"path3-codex",
            "objective":"Complete actual Vivado 2026.1 project implementation, "
                        "record all errors/fixes and real BIT HWH timing DRC evidence.",
        }
        dev.task_by_id({
            "schema_version":dev.VERSION, "mode":"development",
            "tasks":{"vivado-development":task},
        },"vivado-development")
        with tempfile.TemporaryDirectory() as td:
            work=Path(td)
            rtl=work/"pl/rtl/host_fixture.sv"
            rtl.parent.mkdir(parents=True)
            rtl.write_text("module placeholder; endmodule\n")
            calls=[]
            class Result:
                returncode=0
                stdout=b"host-build trial logged by stub"
                stderr=b""
            def fake_codex(command, **kwargs):
                calls.append((command,kwargs))
                rtl.write_text("module host_fixture; endmodule\n")
                evidence=work/".plasma-path3-evidence"
                (evidence/"engineering-report.md").write_text(
                    "Actual Vivado build log (stub fixture; NOT_RUN).\n"
                    "Root cause and fix entries required in real execution.\n")
                return Result()
            receipt=dev.run_codex_task(task,workspace=work,
                                       executor=fake_codex,
                                       task_id="vivado-development")
            self.assertEqual(receipt["status"],"EVIDENCE_READY_REVIEW_REQUIRED")
            self.assertNotIn("source_path",receipt)
            self.assertIn("engineering_report_sha256",receipt)
            self.assertIn("module host_fixture",rtl.read_text())
            args,kwargs=calls[0]
            self.assertEqual(kwargs["timeout"],None)
            self.assertEqual(args, ["codex", "exec", "--json", "--sandbox", "workspace-write", "-"])
        workflow=WORKFLOW.read_text()
        codex_job=workflow.split("  development-codex:",1)[1]
        self.assertIn("timeout-minutes: 360",codex_job)
        self.assertIn("git -C candidate diff --binary",codex_job)
        self.assertIn("plasma-path3-new-files.tar.gz",codex_job)
        self.assertIn("candidate/.plasma-path3-evidence/**",codex_job)
        self.assertNotIn("CODEX_UNAPPROVED_WORKSPACE_CHANGE",codex_job)

    def test_one_existing_shared_runner_and_no_per_task_workflow(self):
        wf=WORKFLOW.read_text()
        self.assertIn("development-codex:",wf)
        self.assertIn("needs: development-authorize",wf)
        self.assertIn("needs.development-authorize.outputs.execution_path == 'path3-codex'",wf)
        self.assertIn("runs-on: [self-hosted, linux, x64, plasma-codex]",wf)
        self.assertIn("scripts/plasma_development_dispatch.py execute-codex",wf)
        self.assertIn("persist-credentials: false",wf)
        self.assertNotIn("plasma-path3-nine-nine.yml",wf)
        self.assertIn("candidate/scripts/experiments/plasma_*_generated.csv",wf)
        self.assertIn("candidate/scripts/experiments/plasma_*_generated.test.log",wf)
        self.assertIn("candidate/scripts/experiments/plasma_*_generated.codex.log",wf)
        self.assertNotIn("bounded validator runs it",wf)




class DevelopmentVivadoHostBuildContracts(unittest.TestCase):
    """Generic host-build utility and retired fixed-build routing tests."""

    @classmethod
    def setUpClass(cls):
        cls.registry=json.loads(REGISTRY.read_text())
        cls.task=HOST_BUILD_PROJECT

    def event(self):
        e=DevelopmentPath2Contracts().event()
        e["comment"]["body"]="/plasma-dispatch run fixed-site1-vivado-host-build 981"
        return e

    def context(self):
        return DevelopmentPath2Contracts().context() | {"GITHUB_RUN_ATTEMPT":"1"}

    def test_retired_fixed_builds_cannot_be_dispatched(self):
        for task_id in ("fixed-site1-vivado-host-build", "z2-path2-build"):
            with self.subTest(task_id=task_id):
                self.assertNotIn(task_id, self.registry["tasks"])
                with self.assertRaisesRegex(dev.Denied, "TASK_ID_DENIED"):
                    dev.authorize(self.event() | {
                        "comment": {**self.event()["comment"],
                                    "body": f"/plasma-dispatch run {task_id} 981"}
                    }, self.context(), self.registry)
                with self.assertRaisesRegex(dev.Denied, "RETIRED_PATH2_FIXED_BUILD_TASK"):
                    dev.task_by_id({**self.registry, "tasks": {task_id: self.task}},
                                   task_id)
                with patch.object(dev, "reviewed_host_build_driver") as loader:
                    with self.assertRaisesRegex(dev.Denied, "HOST_BUILD_APPROVAL_REQUIRED"):
                        dev.run_task(self.task, workspace=ROOT, approval={
                            "task_id": task_id, "execution_path": "path2-cli",
                            "execution_capability": "vivado-host-build",
                            "pr_number": 0, "pinned_sha": "a" * 40,
                            "trusted_sha": "a" * 40})
                    loader.assert_not_called()
        with self.assertRaisesRegex(dev.Denied, "RETIRED_PATH2_AUTO_STAGE_FLAGS"):
            dev.request({**self.event(), "comment": {
                **self.event()["comment"],
                "body": "/plasma-dispatch run z2-path2-build --auto-download 981"
            }}, self.context())




    def test_runner_guard_allows_approved_pr_host_build_without_new_runner(self):
        wf=WORKFLOW.read_text()
        guard=wf.split("  development-execute:",1)[1].split(
            "  development-codex:",1)[0].split(
            "    if: >-",1)[1].split("    runs-on:",1)[0]
        self.assertIn('"vivado-host-build"',guard)
        self.assertNotIn("outputs.task_id == 'fixed-site1-vivado-host-build'",guard)
        self.assertNotIn("outputs.pr_number == '0'",guard)
        self.assertIn("github.run_attempt == 1",guard)
        self.assertIn('"cpu-only"',guard)
        self.assertIn("execution_capability == 'z2-cpu-only'",guard)
        self.assertIn("needs.development-claim.result == 'success'",guard)
        self.assertIn("runs-on: [self-hosted, linux, x64, plasma-codex]",wf)
        self.assertIn("== 'vivado-host-build' && 50 ||",wf)
        self.assertIn("== 'operator-cli' && 35 || 5",wf)
        self.assertNotIn("runs-on: [self-hosted, linux, x64, vivado]",wf)




    def test_workflow_transports_authorized_pr_identity_to_existing_runner(self):
        wf=WORKFLOW.read_text()
        self.assertIn("pr_info_base64: ${{ steps.approve.outputs.pr_info_base64 }}",wf)
        self.assertIn("PR_INFO_BASE64: ${{ needs.development-authorize.outputs.pr_info_base64 }}",wf)
        self.assertIn('pr_info_args+=(--pr-info "$RUNNER_TEMP/plasma-dev-pr.json")',wf)
        self.assertIn('"${pr_info_args[@]}"',wf)
        self.assertIn("ref: ${{ needs.development-authorize.outputs.trusted_sha }}",wf)
        self.assertIn("ref: ${{ needs.development-authorize.outputs.pinned_sha }}",wf)
        self.assertIn("python3 trusted/scripts/plasma_development_dispatch.py execute",wf)
        dispatch=(ROOT/"scripts/plasma_development_dispatch.py").read_text()
        self.assertIn("authorize(event, os.environ, registry, pr_info=pr)",dispatch)
        self.assertNotIn("sudo ",wf)

    def test_sanitize_real_swpc_build_failure_codes(self):
        import plasma_vivado_host_build as build
        self.assertEqual(
            dev.safe_error_reason(build.BuildDenied("BUILD_BOARD_REPO_MISSING")),
            "BUILD_BOARD_REPO_MISSING",
        )
        self.assertEqual(
            dev.safe_error_reason(build.BuildDenied("BUILD_BOARD_SHA_MISMATCH")),
            "BUILD_BOARD_SHA_MISMATCH",
        )
        self.assertEqual(dev.safe_error_reason(dev.Denied("OWNER_DENIED")),
                         "OWNER_DENIED")
        for exc in (ValueError("/home/private/ssh/id_rsa"),
                    OSError("/etc/private/secret"),
                    build.BuildDenied("unsafe secret: /home/user")):
            with self.subTest(error=str(exc)):
                self.assertEqual(dev.safe_error_reason(exc), "EXECUTION_ERROR")

    def test_vivado_invokes_original_board_prepare_with_pinned_source(self):
        import plasma_vivado_host_build as build
        with tempfile.TemporaryDirectory() as td:
            board=Path(td)/"pynq-board"
            board.mkdir()
            calls=[]
            class Ready:
                returncode=0
                stdout=(str(board)+"\n").encode()
                stderr=b""
            def runner(command,**kwargs):
                calls.append((command,kwargs))
                return Ready()
            selected=build.resolve_board_repository(
                self.task,workspace=ROOT,executor=runner,
                env={"HOME":"/nonexistent"})
            self.assertEqual(selected,board)
            self.assertEqual(len(calls),1)
            command,kwargs=calls[0]
            self.assertEqual(command[0],"/usr/bin/bash")
            self.assertTrue(command[1].endswith(
                "/pl/projects/z2-swd-gpio/prepare-board-repository.sh"))
            self.assertEqual(kwargs["timeout"],180)
            self.assertEqual(kwargs["env"]["GIT_TERMINAL_PROMPT"],"0")
            script=(ROOT/"pl/projects/z2-swd-gpio/prepare-board-repository.sh").read_text()
            self.assertIn('source_commit="'+self.task["board_repo_sha"]+'"',script)
            self.assertIn("git clone --quiet",script)
            self.assertIn('status --porcelain --untracked-files=no',script)
            self.assertIn("board.xml preset.xml part0_pins.xml",script)

    def test_vivado_explicit_board_repo_preserves_override(self):
        import plasma_vivado_host_build as build
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"board"
            p.mkdir()
            def forbidden(*args,**kwargs):
                self.fail("PREPARE_MUST_NOT_EXECUTE_WHEN_EXPLICIT_PATH_EXISTS")
            actual=build.resolve_board_repository(
                self.task,workspace=ROOT,executor=forbidden,
                env={"PLASMA_BOARD_REPO":str(p)})
            self.assertEqual(actual,p)
            with self.assertRaisesRegex(build.BuildDenied,
                                        "BUILD_BOARD_REPO_PATH_DENIED"):
                build.resolve_board_repository(
                    self.task,workspace=ROOT,executor=forbidden,
                    env={"PLASMA_BOARD_REPO":str(p)+"/../board"})
            with self.assertRaisesRegex(build.BuildDenied,
                                        "BUILD_BOARD_REPO_MISSING"):
                build.resolve_board_repository(
                    self.task,workspace=ROOT,executor=forbidden,
                    env={"PLASMA_BOARD_REPO":str(p/"missing")})

    def test_vivado_board_prepare_fails_closed_before_build(self):
        import plasma_vivado_host_build as build
        with tempfile.TemporaryDirectory() as td:
            board=Path(td)/"board"
            board.mkdir()
            class Fail:
                returncode=2
                stdout=b""
                stderr=b"BOARD_REPO_FAIL: pinned revision unavailable"
            with self.assertRaisesRegex(build.BuildDenied,
                                        "BUILD_BOARD_PREPARE_FAILED"):
                build.resolve_board_repository(
                    self.task,workspace=ROOT,executor=lambda *a,**k:Fail(),
                    env={})
            class BadOutput:
                returncode=0
                stdout=b"not-an-absolute-path\n"
                stderr=b""
            with self.assertRaisesRegex(build.BuildDenied,
                                        "BUILD_BOARD_REPO_PATH_DENIED"):
                build.resolve_board_repository(
                    self.task,workspace=ROOT,executor=lambda *a,**k:BadOutput(),
                    env={})
            with self.assertRaisesRegex(build.BuildDenied,
                                        "BUILD_BOARD_PREPARE_PIN_MISMATCH"):
                build.resolve_board_repository(
                    {**self.task,"board_repo_sha":"f"*40},
                    workspace=ROOT,executor=lambda *a,**k:self.fail(
                        "MUST_NOT_RUN_WRONG_BOARD_REVISION"),env={})
            with self.assertRaisesRegex(build.BuildDenied,
                                        "BUILD_BOARD_PREPARE_SCRIPT_MISSING"):
                build.resolve_board_repository(
                    self.task,workspace=Path(td),
                    executor=lambda *a,**k:self.fail(
                        "MUST_NOT_RUN_MISSING_BOARD_PREPARE"),env={})

    def test_vivado_uses_existing_candidate_local_build_root(self):
        import plasma_vivado_host_build as build
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "candidate"
            output = work / "pl/build"
            output.mkdir(parents=True)
            folder = build.prepare_host_build_dir(work)
            self.assertEqual(folder.parent, output)
            self.assertTrue(folder.name.startswith("vivado-"))
            self.assertTrue((folder / "reports").is_dir())
            self.assertFalse(str(folder).startswith("/storage/projects/plasma/"))
            self.assertTrue(folder.resolve().is_relative_to(work.resolve()))
            # Never follow a candidate symlink into arbitrary host folders.
            import shutil
            shutil.rmtree(output)
            outside = Path(td) / "outside"
            outside.mkdir()
            output.symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(build.BuildDenied,
                                        "BUILD_OUTPUT_ROOT_MISSING"):
                build.prepare_host_build_dir(work)

    def test_vivado_output_errors_are_actionable_and_path_sanitized(self):
        import plasma_vivado_host_build as build
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "candidate"
            (work / "pl/build").mkdir(parents=True)
            for number, reason in (
                (errno.EACCES, "BUILD_OUTPUT_PERMISSION_DENIED"),
                (errno.EPERM, "BUILD_OUTPUT_PERMISSION_DENIED"),
                (errno.EROFS, "BUILD_OUTPUT_READ_ONLY"),
                (errno.ENOSPC, "BUILD_OUTPUT_NO_SPACE"),
                (errno.EIO, "BUILD_OUTPUT_CREATE_FAILED"),
            ):
                exc = OSError(number, "private path should stay hidden")
                with self.subTest(errno=number),patch.object(
                        build.tempfile, "mkdtemp", side_effect=exc):
                    with self.assertRaisesRegex(build.BuildDenied, reason) as ctx:
                        build.prepare_host_build_dir(work)
                    self.assertEqual(dev.safe_error_reason(ctx.exception), reason)
                    self.assertNotIn("private path", str(ctx.exception))

    def test_vivado_board_helper_launch_and_timeout_codes(self):
        import plasma_vivado_host_build as build
        for exc, reason in (
            (FileNotFoundError(errno.ENOENT, "missing bash"),
             "BUILD_BOARD_PREPARE_LAUNCH_FAILED"),
            (PermissionError(errno.EACCES, "private helper"),
             "BUILD_BOARD_PREPARE_LAUNCH_FAILED"),
            (subprocess.TimeoutExpired("mock-board-helper", 180),
             "BUILD_BOARD_PREPARE_TIMEOUT"),
        ):
            def stub(*args, **kwargs):
                raise exc
            with self.subTest(reason=reason,type=type(exc).__name__):
                with self.assertRaisesRegex(build.BuildDenied, reason) as ctx:
                    build.resolve_board_repository(
                        self.task, workspace=ROOT,
                        executor=stub,env={"HOME": "/nonexistent"})
                self.assertEqual(dev.safe_error_reason(ctx.exception), reason)

    def test_vivado_preparation_has_no_new_workflow_or_runner(self):
        src=(ROOT/"scripts/plasma_vivado_host_build.py").read_text()
        self.assertIn("resolve_board_repository(task, workspace=workspace",src)
        self.assertIn('"GIT_TERMINAL_PROMPT": "0"',src)
        self.assertIn('board_sha == task["board_repo_sha"], "BUILD_BOARD_SHA_MISMATCH"',src)
        self.assertIn('BUILD_BOARD_REPO_DIRTY',src)
        self.assertNotIn("git clone",src)
        self.assertIn("BUILD_BOARD_PREPARE_FAILED",src)
        self.assertEqual(self.task["capability"],"vivado-host-build")
        wf=WORKFLOW.read_text()
        self.assertIn("  development-execute:",wf)
        self.assertIn("runs-on: [self-hosted, linux, x64, plasma-codex]",wf)





class GenericWorkOrderContracts(unittest.TestCase):
    """Offline: one Work Order format, both Paths; no device/Runner access."""

    @classmethod
    def setUpClass(cls):
        cls.registry = json.loads(REGISTRY.read_text())

    def _order(self, path="path3-codex", **kwargs):
        order = {
            "schema": dev.WORK_ORDER_SCHEMA,
            "execution_path": path,
            "capability": "codex-workspace" if path == "path3-codex"
                          else "cpu-only",
            "objective": "Perform the owner approved bounded engineering task.",
            "acceptance": "Record actual test commands and observed results.",
        }
        if path == "path2-cli" and kwargs.get("capability") != "workflow-dispatch":
            order["scope"] = "host-only"
            baseline = dev.task_by_id(self.registry, "nine-nine-path2")
            order.update({key: baseline[key] for key in (
                "script", "argv", "expected_stdout_sha256")})
        order.update(kwargs)
        return order

    def _event(self, order):
        return {
            "action": "created", "issue": {"number": 981},
            "comment": {"id": 246801, "user": {"login": "physicslu"},
                        "body": dev.WORK_ORDER_PREFIX +
                        json.dumps(order, ensure_ascii=False)},
            "sender": {"login": "physicslu"},
            "repository": {"full_name": "physicslu/plasma"},
        }

    def _context(self):
        return {
            "GITHUB_EVENT_NAME": "issue_comment",
            "GITHUB_ACTOR": "physicslu",
            "GITHUB_REPOSITORY": "physicslu/plasma",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_SHA": "a" * 40,
            "GITHUB_RUN_ATTEMPT": "1",
        }

    def test_both_paths_share_one_dynamic_protocol_no_registry_entry(self):
        self.assertNotIn("path2-work-order", self.registry["tasks"])
        self.assertNotIn("path3-work-order", self.registry["tasks"])
        for path, expected in (("path2-cli", "path2-work-order"),
                               ("path3-codex", "path3-work-order")):
            order = self._order(path)
            event = self._event(order)
            req = dev.request(event, self._context())
            self.assertEqual(req["task_id"], expected)
            self.assertEqual(req["work_order_sha256"],
                             dev.work_order_digest(order))
            approval = dev.authorize(event, self._context(), self.registry)
            self.assertEqual(approval["task_id"], expected)
            self.assertEqual(approval["execution_path"], path)
            self.assertEqual(approval["pinned_sha"], "a" * 40)
            self.assertEqual(approval["work_order_sha256"],
                             req["work_order_sha256"])
            task = dev.task_for_request(self.registry, req, event)
            self.assertEqual(task["objective"], order["objective"])
            self.assertEqual(task["acceptance"], order["acceptance"])


    def test_hosted_route_authorization_and_replay(self):
        order = self._order("path2-cli", capability="workflow-dispatch",
                            scope="hosted", pr_number=0, source_sha="a" * 40,
                            workflow_dispatch={"workflow": "ppu-bootstrap.yml", "ref": "main", "inputs": {}})
        event = self._event(order)
        req = dev.request(event, self._context())
        task = dev.task_for_request(self.registry, req, event)
        self.assertEqual(task["workflow_dispatch"], order["workflow_dispatch"])
        approval = dev.authorize(event, self._context(), self.registry)
        self.assertEqual(approval["execution_path"], "path2-cli")
        self.assertEqual(approval["task_id"], dev.DYNAMIC_TASKS["path2-cli"])
        self.assertEqual(approval["execution_capability"], "workflow-dispatch")
        self.assertIn("/workflow-246801-", approval["claim_ref"])
        with self.assertRaisesRegex(dev.Denied, "REPLAY"):
            dev.authorize(event, self._context() | {"GITHUB_RUN_ATTEMPT": "2"}, self.registry)
        with self.assertRaisesRegex(dev.Denied, "SOURCE_MISMATCH"):
            dev.request(self._event(order | {"source_sha": "b" * 40}), self._context())
        for change in ({"pr_number": 1}, {"scope": "host-only"},
                       {"workflow_dispatch": {"workflow": "ppu-bootstrap.yml", "ref": "main", "inputs": {"x": "y"}}}):
            with self.subTest(change=change), self.assertRaises(dev.Denied):
                dev.parse_dynamic_work_order(self._event(order | change))

    def test_simple_host_queries_use_existing_path2_without_codex(self):
        """Host-only CLI: owner event, exact script, bwrap, real output evidence."""
        self.assertEqual(host_observe.observe("hostname"), os.uname().nodename)
        self.assertEqual(host_observe.observe("kernel-release"), os.uname().release)
        self.assertTrue(host_observe.observe("python-version").startswith(
            f"{sys.version_info.major}.{sys.version_info.minor}."))
        self.assertEqual(host_observe.main(["hostname"]), 0)
        for argv in ([], ["hostname", "extra"], ["sudo"], ["bash"], ["../etc/passwd"]):
            with self.subTest(argv=argv):
                self.assertEqual(host_observe.main(argv), 2)

        order = self._order(
            "path2-cli", script="scripts/plasma_host_observe.py",
            argv=["hostname"], verification="exit-code",
            timeout_seconds=20)
        order.pop("expected_stdout_sha256")
        event = self._event(order)
        req = dev.request(event, self._context())
        self.assertEqual(req["task_id"], "path2-work-order")
        task = dev.task_for_request(self.registry, req, event)
        self.assertEqual(task["capability"], "cpu-only")
        self.assertEqual(task["work_order_scope"], "host-only")
        self.assertEqual(task["verification"], "exit-code")
        self.assertNotIn("codex_profile", task)
        calls = []
        def stub(command, **kwargs):
            calls.append((command, kwargs))
            return subprocess.CompletedProcess(command, 0, b"SWPC\n", b"")
        with tempfile.TemporaryDirectory() as td:
            evidence = Path(td)
            # Offline argument-contract only; no SWPC, bwrap or Codex executes.
            with patch.object(dev.shutil, "which", return_value="/usr/bin/python3"), \
                    patch.object(dev.sys, "executable", "/usr/bin/python3"):
                result = dev.run_task(
                    task, workspace=ROOT, sandbox=True, evidence_dir=evidence,
                    executor=stub)
            self.assertEqual(result["status"], "PASS")
            self.assertEqual(result["verification"], "exit-code")
            self.assertEqual(result["stdout_sha256"],
                             hashlib.sha256(b"SWPC\n").hexdigest())
            self.assertEqual(
                (evidence / "plasma-path2-stdout.txt").read_bytes(), b"SWPC\n")
            self.assertEqual(json.loads(
                (evidence / "plasma-path2-process.json").read_text())["exit_code"], 0)
        self.assertEqual(len(calls), 1)
        argv, kwargs = calls[0]
        self.assertIn("--unshare-all", argv)
        self.assertIn("--clearenv", argv)
        self.assertIn("--ro-bind", argv)
        self.assertIn("--dev", argv)
        self.assertIn("/work/scripts/plasma_host_observe.py", argv)
        self.assertEqual(argv[-1], "hostname")
        self.assertFalse(any(Path(arg).name == "codex" for arg in argv))
        self.assertEqual(kwargs["timeout"], 20)

    def test_quick_cost_status_does_not_mask_real_codex_failure(self):
        quick = self._order("path3-codex", codex_profile="quick-observe",
                            scope="host-only")
        event = self._event(quick)
        task = dev.task_for_request(
            self.registry, dev.request(event, self._context()), event)
        thread = "0199a213-81c0-7800-8aa1-bbab2a035a53"
        for tokens, rc, expected_cost, expected_status in (
            (5_000, 0, "WITHIN_LIMIT", "EVIDENCE_READY_REVIEW_REQUIRED"),
            (35_000, 0, "EXCEEDED", "EVIDENCE_READY_REVIEW_REQUIRED"),
            (35_000, 7, "EXCEEDED", "CODEX_EXECUTION_FAILED_REVIEW_REQUIRED"),
        ):
            with self.subTest(tokens=tokens, rc=rc):
                stream = (
                    json.dumps({"type": "thread.started", "thread_id": thread})
                    + "\n" + json.dumps({"type": "turn.completed", "usage": {
                        "input_tokens": tokens, "cached_input_tokens": tokens-100,
                        "output_tokens": 3}}) + "\n"
                ).encode()
                with tempfile.TemporaryDirectory() as td:
                    proc = lambda argv, **kw: subprocess.CompletedProcess(
                        argv, rc, stream, b"")
                    report = dev.run_codex_task(
                        task, workspace=Path(td), executor=proc,
                        task_id="path3-work-order")
                self.assertEqual(report["cost_budget_status"], expected_cost)
                self.assertEqual(report["status"], expected_status)
                self.assertEqual(report["functional_acceptance"], "UNVERIFIED")
                self.assertEqual(report["codex_exit_code"], rc)
                self.assertEqual(
                    report["codex_context_audit"]["model_request_count_status"],
                    "NOT_AVAILABLE")

    def test_quick_cost_unknown_is_distinct_from_execution_status(self):
        quick = self._order("path3-codex", codex_profile="quick-observe",
                            scope="host-only")
        event = self._event(quick)
        task = dev.task_for_request(
            self.registry, dev.request(event, self._context()), event)
        with tempfile.TemporaryDirectory() as td:
            report = dev.run_codex_task(
                task, workspace=Path(td),
                executor=lambda argv, **kw: subprocess.CompletedProcess(
                    argv, 0, b'{"type":"turn.started"}\n', b""),
                task_id="path3-work-order")
        self.assertEqual(report["status"], "EVIDENCE_READY_REVIEW_REQUIRED")
        self.assertEqual(report["cost_budget_status"], "NOT_AVAILABLE")
        self.assertIsNone(
            report["codex_activity_metrics"]["non_cached_input_tokens"])
        self.assertEqual(
            report["codex_context_audit"]["model_request_count_source"],
            "CODEX_EXEC_JSONL_NO_REQUEST_EVENTS")

    def test_z2_ci_artifact_source_requires_exact_owner_hardware_main_request(self):
        source = {
            "source_sha": "e949d1bcbf0941eb034c76e842bd90cc943152dc",
            "run_id": 42064496761,
        }
        authorized = self._order(
            "path3-codex", artifact_source=source,
            codex_execution="guarded-hardware-no-sandbox")
        event = self._event(authorized)
        request = dev.request(event, self._context())
        approval = dev.authorize(event, self._context(), self.registry)
        task = dev.task_for_request(self.registry, request, event)
        self.assertEqual(approval["artifact_run_id"], str(source["run_id"]))
        self.assertEqual(approval["artifact_source_sha"], source["source_sha"])
        self.assertEqual(task["artifact_source"], source)
        self.assertNotIn("artifact_run_id", dev.authorize(
            self._event(self._order()), self._context(), self.registry))
        negatives = (
            {"artifact_source": {"source_sha": source["source_sha"], "run_id": True},
             "codex_execution": "guarded-hardware-no-sandbox"},
            {"artifact_source": {"source_sha": source["source_sha"], "run_id": -1},
             "codex_execution": "guarded-hardware-no-sandbox"},
            {"artifact_source": {"source_sha": "a" * 12, "run_id": source["run_id"]},
             "codex_execution": "guarded-hardware-no-sandbox"},
            {"artifact_source": {**source, "download_url": "https://attacker.invalid"},
             "codex_execution": "guarded-hardware-no-sandbox"},
            {"artifact_source": source},
            {"artifact_source": source, "codex_profile": "quick-observe",
             "scope": "host-only"},
            {"artifact_source": source,
             "codex_execution": "guarded-hardware-no-sandbox",
             "pr_number": 123, "source_sha": "a" * 40},
        )
        for change in negatives:
            with self.subTest(change=change), self.assertRaises(dev.Denied):
                dev.request(self._event(self._order("path3-codex", **change)),
                            self._context())
        yaml = (ROOT / ".github/workflows/plasma-engineering-runtime-dispatch.yml").read_text()
        self.assertIn("artifact_run_id != ''", yaml)
        self.assertIn("PLASMA_Z2_CI_ARTIFACTS_VERIFIED", yaml)
        self.assertIn("plasma_trusted_z2_ci_artifact.py verify", yaml)
        self.assertNotIn("opf-site2-c7502a3", yaml)
        self.assertIn("actions: read  # fetch only owner-pinned", yaml)
        codex_step = yaml.split(
            "      - name: Codex develops, builds and tests candidate; preserve real evidence", 1
        )[1].split("      - name: Collect Path 3 evidence", 1)[0]
        self.assertNotIn("GH_TOKEN:", codex_step)
        self.assertNotIn("GITHUB_TOKEN:", codex_step)

    def test_path2_artifact_source_uses_only_canonical_ppu_update(self):
        source = {"source_sha": "a" * 40, "run_id": 42064496761}
        order = self._order(
            "path2-cli", capability="operator-cli", scope="guarded-hardware",
            script="scripts/plasmactl",
            argv=["ppu", "update", "--ppu", "z2", "--source-sha", source["source_sha"]],
            artifact_source=source)
        order.pop("expected_stdout_sha256")
        assert dev.request(self._event(order), self._context())["task_id"] == "path2-work-order"
        for script, argv in (
            ("scripts/plasma_program.py", order["argv"]),
            ("scripts/plasmactl", ["ppu", "bundle", "--source-sha", source["source_sha"]]),
            ("scripts/plasmactl", ["ppu", "update", "--source-sha", "b" * 40]),
        ):
            with self.subTest(script=script, argv=argv), self.assertRaises(dev.Denied):
                dev.request(self._event({**order, "script": script, "argv": argv}), self._context())

    def test_explicit_quick_profile_requires_owner_bound_host_only(self):
        quick = self._order(
            "path3-codex", codex_profile=dev.QUICK_PROFILE,
            scope="host-only")
        event = self._event(quick)
        req = dev.request(event, self._context())
        task = dev.task_for_request(self.registry, req, event)
        self.assertEqual(task["codex_profile"], "quick-observe")
        self.assertEqual(task["work_order_scope"], "host-only")
        self.assertEqual(task["work_order_sha256"], req["work_order_sha256"])
        self.assertNotIn(
            "codex_profile", dev.task_for_request(
                self.registry,
                dev.request(self._event(self._order()), self._context()),
                self._event(self._order())))
        invalid = (
            {"codex_profile": "automatic", "scope": "host-only"},
            {"codex_profile": "quick-observe"},
            {"codex_profile": "quick-observe", "scope": "guarded-hardware"},
            {"codex_profile": "quick-observe", "scope": "host-only",
             "codex_execution": "guarded-hardware-no-sandbox"},
            {"codex_profile": "quick-observe", "scope": "host-only",
             "pr_number": 11, "source_sha": "a"*40},
        )
        for changes in invalid:
            with self.subTest(changes=changes), self.assertRaisesRegex(
                    dev.Denied, "WORK_ORDER_PATH3_FIELDS_DENIED"):
                dev.parse_dynamic_work_order(
                    self._event(self._order("path3-codex", **changes)))

    def test_quick_budget_metrics_are_redacted_and_post_turn_not_preemptive(self):
        quick = self._order(
            "path3-codex", codex_profile=dev.QUICK_PROFILE,
            scope="host-only")
        event = self._event(quick)
        task = dev.task_for_request(
            self.registry, dev.request(event, self._context()), event)
        secret = "SENSITIVE_COMMAND_ARGUMENT_SHOULD_NOT_APPEAR"
        stream = [
            {"type": "thread.started",
             "thread_id": "0199a213-81c0-7800-8aa1-bbab2a035a53"},
            {"type": "item.started", "item": {
                "type": "command_execution", "id": "a",
                "command": "bash -lc '" + secret + "'"}},
            {"type": "item.completed", "item": {
                "type": "command_execution", "id": "a",
                "command": "bash -lc '" + secret + "'", "exit_code": 2}},
            {"type": "turn.completed", "usage": {
                "input_tokens": 33000, "cached_input_tokens": 30000,
                "output_tokens": 40}},
        ]
        data = ("\n".join(json.dumps(event) for event in stream) + "\n").encode()
        calls = []
        def executor(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, data, b"")
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            receipt = dev.run_codex_task(
                task, task_id="path3-work-order", workspace=work,
                executor=executor)
            usage_text = (work / receipt["codex_usage_path"]).read_text()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["timeout"], dev.QUICK_MAX_SECONDS)
        self.assertEqual(calls[0][1]["env"],
                         dev._codex_owner_git_env(dict(os.environ)))
        self.assertEqual(calls[0][0],
            ["codex", "-c", "model_reasoning_effort=low",
             "exec", "--json", "--sandbox", "workspace-write", "-"])
        self.assertIn("QUICK OBSERVATION", calls[0][1]["input"].decode())
        self.assertEqual(receipt["status"], "EVIDENCE_READY_REVIEW_REQUIRED")
        self.assertNotIn("failure_reason", receipt)
        self.assertEqual(receipt["cost_budget_status"], "EXCEEDED")
        self.assertEqual(receipt["codex_execution_status"], "EXIT_ZERO")
        self.assertEqual(receipt["functional_acceptance"], "UNVERIFIED")
        self.assertEqual(receipt["codex_usage"]["input_tokens"], 33000)
        self.assertEqual(receipt["codex_usage"]["cached_input_tokens"], 30000)
        counts = receipt["codex_activity_metrics"]
        self.assertEqual(counts["execution_profile"], "quick-observe")
        self.assertEqual(counts["tool_items_started"], 1)
        self.assertEqual(counts["commands_failed"], 1)
        self.assertEqual(counts["items_completed"], 1)
        self.assertEqual(counts["turns_completed"], 1)
        self.assertEqual(counts["input_tokens_soft_limit"], 30000)
        self.assertEqual(counts["cost_budget_status"], "EXCEEDED")
        self.assertEqual(counts["cost_budget_alert"], "INPUT_BUDGET_POST_TURN")
        self.assertIsNone(counts["budget_reason"])
        self.assertEqual(counts["non_cached_input_tokens"], 3000)
        self.assertGreater(counts["cache_share_basis_points"], 9000)
        self.assertEqual(counts["model_request_count_status"], "NOT_AVAILABLE")
        self.assertEqual(receipt["codex_context_audit"]["model_request_count_source"],
                         "CODEX_EXEC_JSONL_NO_REQUEST_EVENTS")
        self.assertEqual(receipt["codex_context_audit"]["observed_turns_completed"], 1)
        self.assertIsNone(counts["model_request_count"])
        self.assertGreaterEqual(counts["elapsed_ms"], 0)
        self.assertNotIn(secret, json.dumps(receipt) + usage_text)
        self.assertEqual(receipt["codex_model_selection"]["model"]["source"],
                         "NOT_AVAILABLE")

    def test_codex_owner_git_environment_preserves_existing_settings(self):
        owner = str(dev.LOCAL_CS_OWNER_REPO)
        parent = {"PATH": "/usr/bin", "GIT_CONFIG_COUNT": "2",
                  "GIT_CONFIG_KEY_0": "core.quotepath",
                  "GIT_CONFIG_VALUE_0": "false",
                  "GIT_CONFIG_KEY_1": "safe.directory",
                  "GIT_CONFIG_VALUE_1": "/other/approved"}
        before = dict(parent)
        child = dev._codex_owner_git_env(parent)
        self.assertEqual(parent, before)
        self.assertEqual(child, before | {
            "GIT_CONFIG_COUNT": "3",
            "GIT_CONFIG_KEY_2": "safe.directory",
            "GIT_CONFIG_VALUE_2": owner})
        self.assertEqual(dev._codex_owner_git_env({}), {
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": owner})
        for bad in ({"GIT_CONFIG_COUNT": "-1"},
                    {"GIT_CONFIG_COUNT": "abc"},
                    {"GIT_CONFIG_COUNT": "999999999999999999"},
                    {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory"},
                    {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "",
                     "GIT_CONFIG_VALUE_0": "ignored"}):
            with self.subTest(bad=bad), self.assertRaises(dev.Denied):
                dev._codex_owner_git_env(bad)

    def test_codex_owner_git_environment_is_real_git_command_scope(self):
        # No global configuration access or writes; real Git reads only
        # process-local values, including the inherited pair.
        parent = {"PATH": os.environ.get("PATH", "/usr/bin"),
                  "GIT_CONFIG_NOSYSTEM": "1",
                  "GIT_CONFIG_GLOBAL": os.devnull,
                  "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory",
                  "GIT_CONFIG_VALUE_0": "/other/approved"}
        result = subprocess.run(
            ["git", "config", "--show-scope", "--get-all", "safe.directory"],
            env=dev._codex_owner_git_env(parent), cwd=ROOT,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
            text=True)
        self.assertEqual(result.stdout.splitlines(), [
            "command\t/other/approved",
            "command\t" + str(dev.LOCAL_CS_OWNER_REPO)])
        self.assertEqual(parent["GIT_CONFIG_COUNT"], "1")

    def test_codex_owner_git_env_all_launcher_paths(self):
        order = self._order("path3-codex")
        event = self._event(order)
        task = dev.task_for_request(
            self.registry, dev.request(event, self._context()), event)
        parent = {"PATH": "/usr/bin", "GIT_CONFIG_COUNT": "1",
                  "GIT_CONFIG_KEY_0": "core.quotepath",
                  "GIT_CONFIG_VALUE_0": "false"}
        runner = {"RUNNER_NAME": dev.EXPECTED_RUNNER,
                  "RUNNER_ENVIRONMENT": "self-hosted",
                  "PLASMA_ENGINEERING_MONITOR_LIVE_LOG":
                      "/run/plasma-codex/engineering-monitor/path3.log"}
        for route in ("ordinary", "stream", "fallback"):
            with self.subTest(route=route), tempfile.TemporaryDirectory() as td:
                env = parent | (runner if route != "ordinary" else {})
                expected = dev._codex_owner_git_env(env)
                calls = []
                def stub(argv, **kwargs):
                    calls.append(kwargs["env"])
                    return subprocess.CompletedProcess(argv, 0, b"", b"")
                def stream(*args, **kwargs):
                    calls.append(kwargs["env"])
                    if route == "fallback":
                        raise dev.LiveMonitorUnavailable("MONITOR_LOG_UNAVAILABLE")
                    # Model the existing streaming contract, including evidence.
                    args[3].write_bytes(b"=== Synthetic stream evidence ===\n")
                    return 0
                with patch.dict(os.environ, env, clear=True), \
                        patch.object(dev.subprocess, "run", side_effect=stub) as run, \
                        patch.object(dev, "_run_codex_with_live_log", side_effect=stream):
                    dev.run_codex_task(
                        task, workspace=Path(td), executor=run,
                        task_id="path3-work-order")
                    self.assertEqual(dict(os.environ), env)
                self.assertEqual(calls, [expected] * (2 if route == "fallback" else 1))

    def test_codex_stream_passes_git_env_to_actual_subprocess(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            live = work / "path3.log"
            evidence = work / "codex.log"
            live.touch()
            env = dev._codex_owner_git_env({})
            probe = ("import os,sys; sys.exit(0 if "
                     "os.environ.get('GIT_CONFIG_COUNT') == '1' and "
                     "os.environ.get('GIT_CONFIG_KEY_0') == 'safe.directory' and "
                     "os.environ.get('GIT_CONFIG_VALUE_0') == "
                     + repr(str(dev.LOCAL_CS_OWNER_REPO)) + " else 1)")
            self.assertEqual(dev._run_codex_with_live_log(
                [sys.executable, "-c", probe], b"", work, evidence,
                str(live), env=env), 0)

    def test_quick_requires_streaming_monitor_on_real_executor(self):
        quick = self._order(
            "path3-codex", codex_profile=dev.QUICK_PROFILE,
            scope="host-only")
        event = self._event(quick)
        task = dev.task_for_request(
            self.registry, dev.request(event, self._context()), event)
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaisesRegex(
                        dev.Denied, "QUICK_MONITOR_REQUIRED"):
                    dev.run_codex_task(
                        task, workspace=Path(td), executor=subprocess.run,
                        task_id="path3-work-order")
        for mutant in (
            task | {"work_order_scope": "guarded-hardware"},
            task | {"codex_execution": "guarded-hardware-no-sandbox"},
            task | {"work_order_sha256": "invalid"},
        ):
            with tempfile.TemporaryDirectory() as td:
                with self.assertRaisesRegex(
                        dev.Denied, "CODEX_QUICK_ADMISSION_DENIED"):
                    dev.run_codex_task(
                        mutant, workspace=Path(td),
                        executor=lambda *_a, **_kw: self.fail("invoked Codex"),
                        task_id="path3-work-order")

    def test_quick_streamed_limits_kill_process_group_without_secrets(self):
        secret = "PRIVATE_DATA_NEVER_PERSIST"
        script = (
            "import json,sys,time\n"
            "for i in range(3):\n"
            " print(json.dumps({'type':'item.started','item':"
            "{'id':str(i),'type':'command_execution',"
            "'command':'git status "+secret+"'}}),flush=True)\n"
            "time.sleep(3)\n"
        )
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            live = work / "path3.log"
            evidence = work / "codex.log"
            live.touch()
            usage = dev.CodexUsageCollector()
            rc = dev._run_codex_with_live_log(
                [sys.executable, "-u", "-c", script], b"smoke",
                work, evidence, str(live), usage=usage,
                max_seconds=3, max_tool_items=1)
            self.assertEqual(usage.budget_reason, "TOOL_ITEMS_LIMIT")
            self.assertNotEqual(rc, 0)
            self.assertGreater(usage.tool_items_started, 1)
            self.assertNotIn(secret, live.read_text() + evidence.read_text())
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            live = work / "path3.log"
            evidence = work / "codex.log"
            live.touch()
            usage = dev.CodexUsageCollector()
            rc = dev._run_codex_with_live_log(
                [sys.executable, "-u", "-c", "import time;time.sleep(3)"],
                b"smoke", work, evidence, str(live), usage=usage,
                max_seconds=0.3, max_tool_items=10)
            self.assertEqual(usage.budget_reason, "WALL_TIMEOUT")
            self.assertNotEqual(rc, 0)

    def test_path3_owner_hardware_no_sandbox_is_one_invocation(self):
        """Host-only stub; no Codex process, USB, Z2, FPGA or DUT."""
        ordinary = self._order("path3-codex")
        order = self._order("path3-codex",
                            codex_execution="guarded-hardware-no-sandbox")
        event = self._event(order)
        req = dev.request(event, self._context())
        approved = dev.authorize(event, self._context(), self.registry)
        task = dev.task_for_request(self.registry, req, event)
        self.assertEqual(approved["execution_capability"], "codex-workspace")
        self.assertEqual(task["codex_execution"],
                         "guarded-hardware-no-sandbox")
        ordinary_event = self._event(ordinary)
        ordinary_req = dev.request(ordinary_event, self._context())
        self.assertNotIn("codex_execution", dev.task_for_request(
            self.registry, ordinary_req, ordinary_event))
        self.assertNotEqual(req["work_order_sha256"],
                            dev.work_order_digest(ordinary))
        commands = []

        def stub(argv, **kw):
            commands.append(argv)
            self.assertIsNone(kw["env"])
            (Path(kw["cwd"]) / ".plasma-path3-evidence" /
             "engineering-report.md").write_text(
                "Offline stub; no physical execution.\n", encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        with tempfile.TemporaryDirectory() as td:
            receipt = dev.run_codex_task(
                task, workspace=Path(td), executor=stub,
                task_id="path3-work-order")
        self.assertEqual(commands, [[
            "codex", "exec", "--json", "--sandbox", "danger-full-access", "-"]])
        self.assertEqual(receipt["codex_sandbox_request"], "danger-full-access")
        self.assertTrue(receipt["evidence_complete"])
        self.assertEqual(receipt["status"], "EVIDENCE_READY_REVIEW_REQUIRED")

    def test_path3_non_sandbox_admission_fail_closed(self):
        approved = self._order("path3-codex",
                               codex_execution="guarded-hardware-no-sandbox")
        for value in ("danger-full-access", "unsandboxed", "host-only",
                      None, False, True, [], {}, 1):
            with self.subTest(value=value), self.assertRaisesRegex(
                    dev.Denied, "WORK_ORDER_PATH3_FIELDS_DENIED"):
                dev.request(self._event(approved | {"codex_execution": value}),
                            self._context())
        for order in (
            self._order("path2-cli",
                        codex_execution="guarded-hardware-no-sandbox"),
            self._order("path3-codex", scope="guarded-hardware",
                        codex_execution="guarded-hardware-no-sandbox"),
            self._order("path3-codex",
                        session_resume="page-boundary-off-by-one",
                        scope="host-only", pr_number=123,
                        source_sha="b" * 40,
                        codex_execution="guarded-hardware-no-sandbox"),
        ):
            with self.subTest(order=order), self.assertRaises(dev.Denied):
                dev.request(self._event(order), self._context())
        forged = self._event(approved)
        forged["sender"]["login"] = "not-owner"
        with self.assertRaisesRegex(dev.Denied, "EVENT_OWNER_DENIED"):
            dev.request(forged, self._context())
        event = self._event(approved)
        req = dev.request(event, self._context())
        tampered = self._event(approved | {
            "objective": "Changed after Work Order Digest pin; no launch."})
        with self.assertRaisesRegex(dev.Denied, "WORK_ORDER_DIGEST_MISMATCH"):
            dev.task_for_request(self.registry, req, tampered)
        task = dev.task_for_request(self.registry, req, event)
        for altered, task_id in (
            (task, None),
            (task, "nine-nine-path3"),
            (task | {"capability": "other"}, "path3-work-order"),
            (task | {"work_order_sha256": "invalid"}, "path3-work-order"),
        ):
            with tempfile.TemporaryDirectory() as td:
                with self.subTest(task_id=task_id, altered=altered):
                    with self.assertRaisesRegex(
                            dev.Denied, "CODEX_NON_SANDBOX_ADMISSION_DENIED"):
                        dev.run_codex_task(
                            altered, workspace=Path(td),
                            executor=lambda *_a, **_kw: self.fail("Codex launched"),
                            task_id=task_id)

    def test_dynamic_vivado_host_build_uses_project_contract(self):
        import plasma_vivado_host_build as build
        fixed = HOST_BUILD_PROJECT
        order = self._order("path2-cli",
                            capability="vivado-host-build",
                            project="pl/projects/z2-identity",
                            toolchain=fixed["toolchain"],
                            board_repo_sha=fixed["board_repo_sha"],
                            pr_number=1100, source_sha="b" * 40)
        for key in ("scope", "script", "argv", "expected_stdout_sha256"):
            order.pop(key, None)
        event = self._event(order)
        req = dev.request(event, self._context())
        approval = dev.authorize(event, self._context(), self.registry,
                                 pr_info=DevelopmentBranchDispatchContracts().valid_pr())
        task = dev.task_for_request(self.registry, req, event)
        self.assertNotIn("path2-work-order", self.registry["tasks"])
        self.assertEqual(task["work_order_scope"], "host-only")
        self.assertEqual(task["board_repo_sha"], fixed["board_repo_sha"])
        self.assertEqual(approval["execution_capability"], "vivado-host-build")
        self.assertEqual(approval["task_id"], "path2-work-order")
        self.assertIsNone(approval.get("authorized_stage"))
        self.assertFalse(approval["auto_download_after_build_success"])
        self.assertFalse(approval["auto_test_after_download_success"])
        projected = {k: task[k] for k in (
            "execution_path", "capability", "project", "toolchain",
            "board_repo_sha")}
        self.assertEqual(set(projected), {
            "execution_path", "capability", "project", "toolchain",
            "board_repo_sha"})
        plan = build.generic_project_contract(
            projected, workspace=ROOT, approval=approval)
        self.assertEqual(plan["vivado_project"], "z2_identity")
        self.assertEqual(plan["build_env"], "PLASMA_IDENTITY_BUILD")
        with patch.object(dev, "reviewed_host_build_driver") as candidate:
            candidate.return_value.run.return_value = {"status": "MOCK_HOST_BUILD"}
            result = dev.run_task(task, workspace=ROOT, approval=approval)
            self.assertEqual(result["status"], "MOCK_HOST_BUILD")
            candidate.assert_called_once()
            self.assertEqual(candidate.return_value.run.call_args.args[0], projected)

    def test_dynamic_vivado_host_build_uses_trusted_main_contract(self):
        import plasma_vivado_host_build as build
        fixed = HOST_BUILD_PROJECT
        order = self._order("path2-cli", capability="vivado-host-build",
                            project="pl/projects/z2-identity",
                            toolchain=fixed["toolchain"],
                            board_repo_sha=fixed["board_repo_sha"])
        for key in ("scope", "script", "argv", "expected_stdout_sha256"):
            order.pop(key, None)
        event = self._event(order)
        req = dev.request(event, self._context())
        approval = dev.authorize(event, self._context(), self.registry)
        task = dev.task_for_request(self.registry, req, event)
        self.assertEqual(approval["pr_number"], 0)
        self.assertEqual(approval["pinned_sha"], approval["trusted_sha"])
        projected = {key: task[key] for key in (
            "execution_path", "capability", "project", "toolchain",
            "board_repo_sha")}
        self.assertEqual(build.generic_project_contract(
            projected, workspace=ROOT, approval=approval)["vivado_project"],
                         "z2_identity")
        self.assertIs(dev.reviewed_host_build_driver(
            workspace=ROOT, approval=approval), build)
        with self.assertRaisesRegex(build.BuildDenied,
                                    "BUILD_GENERIC_PROJECT_DENIED"):
            build.generic_project_contract(
                projected | {"project": "pl/projects/not-qualified"},
                workspace=ROOT, approval=approval)
        with patch.object(dev, "reviewed_host_build_driver") as driver:
            driver.return_value.run.return_value = {"status": "MOCK_HOST_BUILD"}
            self.assertEqual(dev.run_task(task, workspace=ROOT,
                                          approval=approval)["status"],
                             "MOCK_HOST_BUILD")
            driver.assert_called_once()

    def test_dynamic_vivado_host_build_negative_contracts(self):
        fixed = HOST_BUILD_PROJECT
        order = self._order("path2-cli",
                            capability="vivado-host-build",
                            project="pl/projects/z2-identity",
                            toolchain=fixed["toolchain"],
                            board_repo_sha=fixed["board_repo_sha"],
                            pr_number=1100, source_sha="b" * 40)
        for key in ("scope", "script", "argv", "expected_stdout_sha256"):
            order.pop(key, None)
        for change in (
            {"project": "../danger"},
            {"toolchain": "2025.2"},
            {"board_repo_sha": "invalid"},
            {"scope": "guarded-hardware"},
            {"scope": "hardware"},
            {"argv": ["--program"]},
            {"script": "scripts/experiments/plasma_dynamic.py"},
            {"expected_stdout_sha256": "0" * 64},
            {"timeout_seconds": 120},
        ):
            with self.subTest(change=change), self.assertRaisesRegex(
                    dev.Denied, "WORK_ORDER_VIVADO_HOST_BUILD_DENIED"):
                dev.request(self._event(order | change), self._context())
        # A syntactically valid project is admitted by the Dispatcher, then
        # fails closed before Vivado if it has no reviewed project contract.
        missing = order | {"project": "pl/projects/other-platform"}
        event = self._event(missing)
        req = dev.request(event, self._context())
        approval = dev.authorize(event, self._context(), self.registry,
                                 pr_info=DevelopmentBranchDispatchContracts().valid_pr())
        task = dev.task_for_request(self.registry, req, event)
        projected = {k: task[k] for k in (
            "execution_path", "capability", "project", "toolchain",
            "board_repo_sha")}
        import plasma_vivado_host_build as build
        with self.assertRaisesRegex(build.BuildDenied, "BUILD_GENERIC_PROJECT_DENIED"):
            build.generic_project_contract(projected, workspace=ROOT,
                                           approval=approval)
        # A main-only Work Order is valid, but cannot supply a spoofed SHA.
        with self.assertRaisesRegex(dev.Denied,
                                    "WORK_ORDER_MAIN_SHA_NOT_EVENT_PINNED"):
            dev.request(self._event({k: v for k, v in order.items()
                                     if k != "pr_number"}), self._context())
        # Stage field was retired at the Work Order schema boundary.
        with self.assertRaisesRegex(dev.Denied, "WORK_ORDER_FIELDS_DENIED"):
            dev.request(self._event(order | {"stage": "download"}), self._context())
        missing = dict(order)
        missing.pop("board_repo_sha")
        with self.assertRaisesRegex(
                dev.Denied, "WORK_ORDER_VIVADO_HOST_BUILD_DENIED"):
            dev.request(self._event(missing), self._context())

        event = self._event(order)
        req = dev.request(event, self._context())
        task = dev.task_for_request(self.registry, req, event)
        approval = dev.authorize(event, self._context(), self.registry,
                                 pr_info=DevelopmentBranchDispatchContracts().valid_pr())
        import plasma_vivado_host_build as build
        for change in (
            {"work_order_sha256": "0" * 64},
            {"authorized_stage": "download"},
            {"auto_download_after_build_success": True},
            {"auto_test_after_download_success": True},
        ):
            with self.subTest(change=change), patch.object(
                    build, "run") as builder:
                with self.assertRaisesRegex(
                        dev.Denied, "HOST_BUILD_DYNAMIC_WORK_ORDER_DENIED"):
                    dev.run_task(task, workspace=ROOT,
                                 approval=approval | change)
                builder.assert_not_called()
        with patch.object(build, "run") as builder:
            with self.assertRaisesRegex(dev.Denied,
                                        "HOST_BUILD_APPROVAL_REQUIRED"):
                dev.run_task(task, workspace=ROOT, approval=None)
            builder.assert_not_called()
        with self.assertRaisesRegex(
                dev.Denied, "WORK_ORDER_DIGEST_MISMATCH"):
            dev.task_for_request(self.registry, req, self._event(
                order | {"acceptance": "A different unauthorized requirement."}))

    def test_dynamic_vivado_candidate_head_requires_exact_pr_and_driver(self):
        fixed = HOST_BUILD_PROJECT
        order = self._order("path2-cli", capability="vivado-host-build",
                            project=fixed["project"],
                            toolchain=fixed["toolchain"],
                            board_repo_sha=fixed["board_repo_sha"],
                            pr_number=1100, source_sha="b" * 40)
        for key in ("scope", "script", "argv", "expected_stdout_sha256"):
            order.pop(key, None)
        event = self._event(order)
        fixture = DevelopmentBranchDispatchContracts()
        pr = fixture.valid_pr()
        approval = dev.authorize(
            event, self._context(), self.registry, pr_info=pr)
        req = dev.request(event, self._context())
        task = dev.task_for_request(self.registry, req, event)
        self.assertEqual(approval["pinned_sha"], "b" * 40)
        self.assertEqual(approval["trusted_sha"], "a" * 40)
        for tamper in ("sha", "repo", "owner", "base", "state"):
            altered = copy.deepcopy(pr)
            if tamper == "sha":
                altered["head"]["sha"] = "c" * 40
            elif tamper == "repo":
                altered["head"]["repo"]["full_name"] = "untrusted/repo"
            elif tamper == "owner":
                altered["user"]["login"] = "attacker"
            elif tamper == "base":
                altered["base"]["ref"] = "another"
            else:
                altered["state"] = "closed"
            with self.subTest(tamper=tamper), self.assertRaises(dev.Denied):
                dev.authorize(event, self._context(), self.registry,
                              pr_info=altered)
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            with patch("plasma_vivado_host_build.run") as builder:
                with self.assertRaisesRegex(
                        dev.Denied, "HOST_BUILD_CANDIDATE_DRIVER_DENIED"):
                    dev.run_task(task, workspace=work, approval=approval)
                builder.assert_not_called()

    def test_dynamic_cpu_optional_scope_modes_utf8_and_timeout(self):
        order = self._order("path2-cli")
        order.pop("scope")
        event = self._event(order)
        req = dev.request(event, self._context())
        task = dev.task_for_request(self.registry, req, event)
        self.assertEqual(task["work_order_scope"], "host-only")
        self.assertEqual(task["verification"], "stdout-sha256")
        self.assertEqual(task["timeout_seconds"], 120)
        self.assertEqual(dev.authorize(
            event, self._context(), self.registry)["execution_capability"],
            "cpu-only")
        # The old SHA256 contract remains the default if verification is omitted.
        self.assertEqual(dev.run_task(task)["verification"], "stdout-sha256")

        order.pop("expected_stdout_sha256")
        order.update(verification="exit-code", timeout_seconds=180,
                     argv=["--mode=diagnostic", "z2-site1"])
        event = self._event(order)
        task = dev.task_for_request(
            self.registry, dev.request(event, self._context()), event)
        self.assertEqual(task["timeout_seconds"], 180)
        self.assertNotIn("expected_stdout_sha256", task)
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            script = work / task["script"]
            script.parent.mkdir(parents=True)
            script.write_text(
                "import sys\nprint('header')\nprint('診斷：正常', sys.argv[1])\n",
                encoding="utf-8")
            result = dev.run_task(task, workspace=work, evidence_dir=work)
            self.assertEqual(result["status"], "PASS")
            self.assertEqual(result["verification"], "exit-code")
            self.assertEqual(result["exit_code"], 0)
            self.assertIn("診斷：正常", result["first_row"])
            self.assertEqual(
                (work / "plasma-path2-stdout.txt").read_text(encoding="utf-8"),
                "header\n診斷：正常 --mode=diagnostic\n")
            observed = {}
            def stub(command, **kwargs):
                observed["timeout"] = kwargs["timeout"]
                return subprocess.CompletedProcess(command, 0, "通過\n".encode(), b"")
            receipt = dev.run_task(task, workspace=work, executor=stub)
            self.assertEqual(observed["timeout"], 180)
            self.assertEqual(receipt["verification"], "exit-code")

    def test_cpu_only_accepts_nested_reviewed_scripts_without_device_access(self):
        order = self._order("path2-cli",
                            script="scripts/tools/offline_probe.py",
                            verification="exit-code")
        order.pop("expected_stdout_sha256")
        event = self._event(order)
        req = dev.request(event, self._context())
        task = dev.task_for_request(self.registry, req, event)
        self.assertEqual(task["script"], "scripts/tools/offline_probe.py")
        self.assertEqual(task["work_order_scope"], "host-only")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / task["script"]
            source.parent.mkdir(parents=True)
            source.write_text("print('safe')\\n", encoding="utf-8")
            observed = {}
            def stub(command, **kwargs):
                observed["argv"] = command
                return subprocess.CompletedProcess(command, 0, b"safe\\n", b"")
            with patch.object(dev.shutil, "which", return_value="/usr/bin/python3"), \
                    patch.object(dev.sys, "executable", "/usr/bin/python3"):
                result = dev.run_task(task, workspace=root, sandbox=True,
                                      executor=stub)
            self.assertEqual(result["status"], "PASS")
            self.assertIn("--unshare-all", observed["argv"])
            self.assertIn("--ro-bind", observed["argv"])
            self.assertIn("--clearenv", observed["argv"])
            self.assertIn("scripts/tools/offline_probe.py",
                          " ".join(observed["argv"]))
        for script in (
            "scripts/../offline.py", "scripts/.private/run.py",
            "scripts/tools/../offline.py", "/tmp/offline.py",
            "pl/hil/one_shot.py", "scripts/tools/probe.sh",
            "scripts/tools//probe.py", "scripts/tools/hidden.name.py",
        ):
            with self.subTest(script=script), self.assertRaisesRegex(
                    dev.Denied, "SCRIPT_PATH_DENIED"):
                dev.request(self._event(order | {"script": script}),
                            self._context())

    def test_retired_root_route_never_reaches_transport(self):
        # Old fixed operation is not an authorized Path 2 Work Order.
        import plasma_development_stage_transport as transport
        self.assertFalse((ROOT / "scripts/plasma_path2_runtime_integration.py").exists())
        with patch.object(transport, "execute_operation") as protected:
            with self.assertRaisesRegex(dev.Denied, "RETIRED_PATH2_ROOT_OPERATION"):
                dev.run_task(
                    {"capability": "z2-root-operation", "operation": "download"},
                    approval={"execution_capability": "z2-root-operation"},
                    sandbox=True,
                )
        protected.assert_not_called()

    def test_path2_documentation_does_not_restore_retired_root_work_order(self):
        dispatcher = (ROOT / "scripts/plasma_development_dispatch.py").read_text()
        loader = (ROOT / "docs/development/path2-generic-fpga-image-loader.md").read_text()
        policy = (ROOT / "docs/development/development-blocking-policy.md").read_text()
        index = (ROOT / "docs/README.md").read_text()
        self.assertNotIn("direct_root_operation(", dispatcher)
        self.assertIn('raise Denied("RETIRED_PATH2_ROOT_OPERATION")', dispatcher)
        self.assertIn("HISTORICAL WORK ORDER ONLY", loader)
        self.assertIn("**Current Path 2:**", loader)
        self.assertNotIn("admission accept Path 2 hardware requests", loader)
        self.assertIn("**Retired Path 2 Work Order:**", policy)
        self.assertIn("**Current Path 3:**", policy)
        self.assertNotIn("Both Paths use the same fixed\nstage allowlist", policy)
        self.assertIn("**Current** — [Path 2 SWPC CLI Contract — guarded-hardware operator-cli", index)
        self.assertIn("**Historical** · `retired z2-root-operation Work Order`", index)

    def test_dynamic_cpu_rejects_scope_and_unverified_fallbacks(self):
        base = self._order("path2-cli")
        base.pop("scope")
        for change, error in [
            ({"scope": "guarded-hardware"}, "WORK_ORDER_PATH2_FIELDS_DENIED"),
            ({"verification": "unchecked"}, "WORK_ORDER_VERIFICATION_DENIED"),
            ({"verification": "exit-code"}, "WORK_ORDER_EXIT_CODE_DIGEST_CONFLICT"),
            ({"timeout_seconds": 0}, "WORK_ORDER_TIMEOUT_DENIED"),
            ({"timeout_seconds": 181}, "WORK_ORDER_TIMEOUT_DENIED"),
            ({"timeout_seconds": True}, "WORK_ORDER_TIMEOUT_DENIED"),
            ({"argv": ["../secrets"]}, "TASK_ARGS_DENIED"),
            ({"argv": ["bad;command"]}, "TASK_ARGS_DENIED"),
            ({"argv": ["x"] * 17}, "TASK_ARGS_DENIED"),
            ({"script": "../../path.py"}, "SCRIPT_PATH_DENIED"),
        ]:
            with self.subTest(change=change), self.assertRaisesRegex(
                    dev.Denied, error):
                dev.request(self._event(base | change), self._context())
        no_digest = dict(base)
        no_digest.pop("expected_stdout_sha256")
        with self.assertRaisesRegex(
                dev.Denied, "WORK_ORDER_OUTPUT_DIGEST_DENIED"):
            dev.request(self._event(no_digest), self._context())

        # Path 3 remains unchanged; scope cannot be smuggled into normal Codex.
        with self.assertRaisesRegex(
                dev.Denied, "WORK_ORDER_PATH3_FIELDS_DENIED"):
            dev.request(self._event(self._order("path3-codex",
                                             scope="host-only")), self._context())

    def test_dynamic_exit_code_cannot_hide_failed_process(self):
        order = self._order("path2-cli", verification="exit-code")
        order.pop("expected_stdout_sha256")
        event = self._event(order)
        task = dev.task_for_request(
            self.registry, dev.request(event, self._context()), event)
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            script = work / task["script"]
            script.parent.mkdir(parents=True)
            script.write_text("import sys\nsys.exit(7)\n", encoding="utf-8")
            with self.assertRaisesRegex(dev.Denied, "COMMAND_FAILED"):
                dev.run_task(task, workspace=work, evidence_dir=work)
            observed = json.loads(
                (work / "plasma-path2-process.json").read_text(encoding="utf-8"))
            self.assertEqual(observed["exit_code"], 7)
            self.assertEqual(observed["verification"], "exit-code")
            self.assertTrue((work / "plasma-path2-stdout.txt").is_file())
            self.assertTrue((work / "plasma-path2-stderr.txt").is_file())
            with patch.object(dev.shutil, "which", return_value=None):
                with self.assertRaisesRegex(
                        dev.Denied, "CPU_ONLY_SANDBOX_UNAVAILABLE"):
                    dev.run_task(task, workspace=work, sandbox=True)

    def test_path3_explicit_monitor_summary_is_authorized_and_digest_bound(self):
        # The objective and acceptance are free-form and must never be copied
        # into the public monitor metadata or GitHub step output.
        order = self._order(
            objective="TOP_SECRET_1234 internal task with private command.",
            acceptance="Never print PRIVATE_ACCEPTANCE_1234 outside the agent.",
            monitor_summary="STM32F103 Low-density L1-L2 provider audit")
        event = self._event(order)
        req = dev.request(event, self._context())
        approval = dev.authorize(event, self._context(), self.registry)
        task = dev.task_for_request(self.registry, req, event)
        self.assertEqual(
            approval["monitor_summary"], order["monitor_summary"])
        self.assertEqual(
            task["monitor_summary"], order["monitor_summary"])
        self.assertEqual(
            approval["work_order_sha256"], dev.work_order_digest(order))
        for private in ("TOP_SECRET_1234", "PRIVATE_ACCEPTANCE_1234"):
            self.assertNotIn(private, approval["monitor_summary"])
        mutated = self._event(order | {
            "monitor_summary": "STM32F103 Medium-density L1-L2 provider audit"})
        with self.assertRaisesRegex(dev.Denied, "WORK_ORDER_DIGEST_MISMATCH"):
            dev.task_for_request(self.registry, req, mutated)

        # Backward-compatible historical Work Orders have no public title.
        old = self._event(self._order())
        self.assertEqual(
            dev.authorize(old, self._context(), self.registry)["monitor_summary"],
            "")
        self.assertNotIn(
            "monitor_summary",
            dev.task_for_request(
                self.registry, dev.request(old, self._context()), old))

    def test_monitor_summary_denies_secret_multiline_shell_and_path2_injection(self):
        invalid = (
            "short", "word" * 100, "Fix\nprivate run",
            "Fix\rsecret run", "Fix\x1b[31mcontrol",
            "Run $HOME shell command", "https://example.com/private/key",
            "token sent to monitor", "Password leaked to operator",
            "ABCD" * 12, "Fix: secret step", "=malicious=output",
            "STM32 firmware work \u202eevil", None, 123, [],
        )
        for value in invalid:
            with self.subTest(value=repr(value)):
                event = self._event(self._order(monitor_summary=value))
                with self.assertRaises(dev.Denied):
                    dev.request(event, self._context())
        # Both Paths share the same strictly validated public summary.
        # Neither Path may publish unsafe payloads or actual commands.
        for path in ("path2-cli", "path3-codex"):
            event = self._event(self._order(
                path, monitor_summary="token sent to monitor"))
            with self.assertRaises(dev.Denied):
                dev.request(event, self._context())

    def test_monitor_summary_is_unicode_one_line_operator_metadata(self):
        order = self._order(
            monitor_summary="STM32F103 小容量 L1-L2 Provider Audit")
        self.assertEqual(
            dev.authorize(
                self._event(order), self._context(),
                self.registry)["monitor_summary"], order["monitor_summary"])

    def test_path3_monitor_summary_allows_benign_comma_without_commands(self):
        # Run 40468107474 was rejected solely by the former punctuation
        # whitelist, before an otherwise authorized Path 3 job could start.
        summary = "LA2016 CH3 confirmed, 10ms passive capture"
        event = self._event(self._order(monitor_summary=summary))
        self.assertEqual(
            dev.authorize(event, self._context(), self.registry)["monitor_summary"],
            summary)

    def test_path2_public_goal_and_safe_stage_from_authorized_contract(self):
        summary = "PATH2 Host-only CLI regression"
        case = self._order("path2-cli", monitor_summary=summary)
        event = self._event(case)
        req = dev.request(event, self._context())
        approval = dev.authorize(event, self._context(), self.registry)
        self.assertEqual(approval["monitor_summary"], summary)
        self.assertEqual(approval["monitor_stage"], "CPU-only CLI")
        self.assertEqual(
            approval["work_order_sha256"], dev.work_order_digest(case))
        tampered = self._event(case | {
            "monitor_summary": "PATH2 Unauthorized changed objective"})
        with self.assertRaisesRegex(dev.Denied, "WORK_ORDER_DIGEST_MISMATCH"):
            dev.task_for_request(self.registry, req, tampered)
        # Old Work Orders remain admitted and display no invented goal.
        old = self._event(self._order("path2-cli"))
        old_approval = dev.authorize(old, self._context(), self.registry)
        self.assertEqual(old_approval["monitor_summary"], "")
        self.assertEqual(old_approval["monitor_stage"], "CPU-only CLI")

    def test_path3_monitor_phase_is_owner_bound_display_only(self):
        for phase in ("HOST_ONLY", "INSTALL", "RUNTIME",
                      "PROGRAMMING_PROFILE", "FLASH_TEST"):
            with self.subTest(phase=phase):
                order = self._order(monitor_phase=phase)
                event = self._event(order)
                request = dev.request(event, self._context())
                approved = dev.authorize(event, self._context(), self.registry)
                task = dev.task_for_request(self.registry, request, event)
                self.assertEqual(approved["monitor_phase"], phase)
                self.assertEqual(task["monitor_phase"], phase)
                self.assertEqual(approved["execution_path"], "path3-codex")
                self.assertEqual(approved["execution_capability"],
                                 "codex-workspace")
                self.assertNotIn("hardware_stages", approved)
                changed = self._event(order | {"monitor_phase": "HOST_ONLY"
                                              if phase != "HOST_ONLY" else "INSTALL"})
                with self.assertRaisesRegex(
                        dev.Denied, "WORK_ORDER_DIGEST_MISMATCH"):
                    dev.task_for_request(self.registry, request, changed)
        for phase in ("FLASH_PASS", "INSTALL\nsecret", "hostname;sudo",
                      "", None, 1, True):
            with self.subTest(phase=phase):
                with self.assertRaisesRegex(
                        dev.Denied, "WORK_ORDER_MONITOR_PHASE_DENIED"):
                    dev.request(self._event(self._order(monitor_phase=phase)),
                                self._context())
        with self.assertRaises(dev.Denied):
            dev.request(self._event(self._order(
                "path2-cli", monitor_phase="INSTALL")), self._context())
        legacy = dev.authorize(self._event(self._order()), self._context(),
                               self.registry)
        self.assertEqual(legacy["monitor_phase"], "")

    def test_path3_does_not_report_path2_cli_stage(self):
        a = dev.authorize(
            self._event(self._order()), self._context(), self.registry)
        self.assertEqual(a["monitor_stage"], "")
        static = dev.authorize(
            DevelopmentPath2Contracts().event(),
            DevelopmentPath2Contracts().context(), self.registry)
        self.assertEqual(static["monitor_stage"], "CPU-only CLI")

    def test_path2_cpu_only_uses_existing_checked_script(self):
        event = self._event(self._order("path2-cli"))
        req = dev.request(event, self._context())
        task = dev.task_for_request(self.registry, req, event)
        self.assertEqual(task["capability"], "cpu-only")
        result = dev.run_task(task)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["rows"], 81)
        with patch.object(dev.shutil, "which", return_value=None):
            with self.assertRaisesRegex(dev.Denied, "CPU_ONLY_SANDBOX_UNAVAILABLE"):
                dev.run_task(task, sandbox=True)

    def test_work_order_tamper_and_replay_denied_before_execution(self):
        order = self._order()
        event = self._event(order)
        req = dev.request(event, self._context())
        changed = copy.deepcopy(event)
        changed["comment"]["body"] = dev.WORK_ORDER_PREFIX + json.dumps(
            order | {"objective": "Changed objective after authorization."})
        with self.assertRaisesRegex(dev.Denied, "DIGEST_MISMATCH"):
            dev.task_for_request(self.registry, req, changed)
        repeated = dev.authorize(event, self._context() |
                                 {"GITHUB_RUN_ATTEMPT": "2"}, self.registry)
        self.assertEqual(repeated["work_order_sha256"], req["work_order_sha256"])
        class Args:
            action = "execute-codex"
            trusted_sha = "a" * 40
            pinned_sha = "a" * 40
            pr_number = 0
            execution_capability = "codex-workspace"
            work_order_sha256 = "0" * 64
        with tempfile.TemporaryDirectory() as td:
            args = Args()
            args.workspace = Path(td)
            args.registry = Path(td) / "tasks.json"
            args.registry.write_text(json.dumps(self.registry))
            args.registry_sha256 = hashlib.sha256(
                args.registry.read_bytes()).hexdigest()
            with patch.dict(os.environ, {
                "RUNNER_ENVIRONMENT": "self-hosted",
                "RUNNER_NAME": "SWPC-plasma-codex",
                "GITHUB_RUN_ATTEMPT": "1",
            }), patch.object(dev.os, "geteuid", return_value=1000):
                with self.assertRaisesRegex(dev.Denied, "WORKER_BINDING_DENIED"):
                    dev.worker_admission(req, args, self.registry, event)

    def test_reject_arbitrary_shell_and_path3_unbounded_hardware(self):
        bad_orders = [
            self._order("path2-cli", script="/bin/sh"),
            self._order("path2-cli", argv=["-c", "rm;sudo"]),
            self._order("path2-cli", capability="vivado-host-build"),
            self._order("path3-codex", scope="guarded-hardware"),
            self._order("path3-codex", capability="path2-stage-contract"),
            self._order("path3-codex", hardware_stages=["download"]),
            self._order("path2-cli", stage="restore"),
        ]
        for order in bad_orders:
            with self.subTest(order=order), self.assertRaises(dev.Denied):
                dev.request(self._event(order), self._context())
        duplicate = self._event(self._order())
        duplicate["comment"]["body"] = dev.WORK_ORDER_PREFIX + (
            '{"schema":"a","schema":"b"}')
        with self.assertRaises(dev.Denied):
            dev.request(duplicate, self._context())
        forged = self._event(self._order())
        forged["sender"]["login"] = "attacker"
        with self.assertRaisesRegex(dev.Denied, "EVENT_OWNER_DENIED"):
            dev.request(forged, self._context())

    def test_goal_order_has_no_mode_builder_or_stage_list(self):
        order = self._order(pr_number=1234, source_sha="b" * 40)
        event = self._event(order)
        pr = {
            "number": 1234, "state": "open", "merged_at": None,
            "user": {"login": "physicslu"},
            "head": {"ref": "agent/candidate", "sha": "b" * 40,
                     "repo": {"full_name": "physicslu/plasma"}},
            "base": {"ref": "main", "repo": {"full_name": "physicslu/plasma"}},
        }
        approval = dev.authorize(event, self._context(), self.registry, pr_info=pr)
        self.assertEqual(approval["execution_capability"], "codex-workspace")
        task = dev.task_for_request(self.registry,
                                   dev.request(event, self._context()), event)
        self.assertNotIn("work_order_scope", task)
        self.assertNotIn("hardware_stages", task)
        with self.assertRaisesRegex(dev.Denied, "PR_HEAD_SHA_MISMATCH"):
            dev.authorize(event, self._context(), self.registry,
                          pr_info=pr | {"head": pr["head"] | {"sha": "c" * 40}})

    def test_deleted_automatic_hardware_progression_is_absent(self):
        # The whole retired Path 2 runtime integration module is deleted.
        self.assertFalse((ROOT / "scripts/plasma_path2_runtime_integration.py").exists())
        execute = WORKFLOW.read_text().split("  development-execute:", 1)[1].split(
            "  development-codex:", 1)[0]
        self.assertNotIn("codex-guarded-hardware", execute)
        job = WORKFLOW.read_text().split("  development-codex:", 1)[1].split(
            "  authorize:", 1)[0]
        self.assertNotIn("Prefetch exact F1-B", job)
        self.assertNotIn("PLASMA_FPGA_PATH3_APPROVED", job)

    def test_existing_workflow_and_two_runner_routes(self):
        content = WORKFLOW.read_text()
        self.assertIn("'/plasma-dispatch work-order 981'", content)
        self.assertNotIn('"z2-root-operation"', content)
        self.assertIn('"operator-cli"', content)
        self.assertIn('work-order-sha256 "$WORK_ORDER_SHA256"', content)
        self.assertEqual(content.count(
            "runs-on: [self-hosted, linux, x64, plasma-codex]"), 2)
        self.assertIn("needs.development-authorize.outputs.execution_path == 'path3-codex'",
                      content)
        self.assertIn('--execution-capability "$EXECUTION_CAPABILITY"', content)

    def test_path3_has_single_generic_runner_and_no_special_probe_adapter(self):
        workflow = WORKFLOW.read_text()
        dispatcher = (ROOT / "scripts/plasma_development_dispatch.py").read_text()
        self.assertIn("  development-codex:", workflow)
        self.assertNotIn("  development-codex-resume:", workflow)
        self.assertNotIn("SESSION_RESUME", workflow)
        self.assertNotIn("--resume-phase", workflow)
        self.assertNotIn("session_resume", dispatcher)
        self.assertNotIn("plasma_path3_cross_job_resume", dispatcher)
        self.assertNotIn("plasma_path3_session_resume_probe", dispatcher)
        self.assertNotIn("plasma_path3_session_resume_probe", workflow)
        self.assertNotIn("hardware_stages", dispatcher)
        self.assertNotIn("agent-request.json", dispatcher)
        self.assertNotIn("plasma_development_stage_transport", dispatcher)
        self.assertNotIn("plasma_development_codex_sandbox", dispatcher)
        contract = (ROOT / "AGENTS.md").read_text()
        self.assertIn("Ordinary Path 3 explicitly pins `--sandbox workspace-write`", contract)
        self.assertIn("Choosing a Path never grants additional authority", contract)
        self.assertIn("only an Owner-authenticated, SHA/digest-pinned dynamic hardware Work Order",
                      (ROOT / "docs/development/plasma-path3-codex.md").read_text())
        self.assertNotIn("Path 3 inherits operator Codex Approval/Sandbox", contract)
        path3_contract = (ROOT / "docs/development/plasma-path3-codex.md").read_text()
        self.assertIn("Ordinary Path 3 explicitly pins `--sandbox workspace-write`", path3_contract)
        self.assertIn("`codex_execution: guarded-hardware-no-sandbox`", path3_contract)
        self.assertNotIn("Codex inherits the operator's effective configuration", path3_contract)
        # Legacy and arbitrary fixed adapter/probe routes are denied on the
        # live Owner/SHA Work Order path, regardless of device model.
        for name, value in (("session_resume", "page-boundary-off-by-one"),
                            ("hardware_stages", ["read"]),
                            ("profile", "la2016"),
                            ("adapter", "z2-ssh"),
                            ("probe", "preflight")):
            with self.subTest(name=name), self.assertRaises(dev.Denied):
                dev.request(self._event(self._order("path3-codex", **{name: value})),
                            self._context())

    def test_path3_invokes_once_and_records_result(self):
        order = self._order()
        event = self._event(order)
        task = dev.task_for_request(
            self.registry, dev.request(event, self._context()), event)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            calls = []
            captured_commands = []
            class Fake:
                returncode = 0
                stdout = b"offline agent output"
                stderr = b""
            def run(command, **kw):
                captured_commands.append(command)
                calls.append(kw["input"].decode())
                (root / ".plasma-path3-evidence" /
                 "engineering-report.md").write_text("Host-only test evidence.\n")
                return Fake()
            result = dev.run_codex_task(
                task, workspace=root, executor=run,
                task_id="path3-work-order")
            self.assertEqual(result["status"], "EVIDENCE_READY_REVIEW_REQUIRED")
            self.assertEqual(len(calls), 1)
            self.assertEqual(captured_commands[0],
                             ["codex", "exec", "--json", "--sandbox", "workspace-write", "-"])


class Path3SessionResumeHostOnlyProbe(unittest.TestCase):
    """Synthetic two-process proof: no real Codex, SWPC or device calls."""

    PIN = "b" * 40
    SID = "0190deaf-babe-47cd-9e00-a1b2c3d4e5f6"
    NONCE = "a" * 32

    @staticmethod
    def module():
        import plasma_path3_session_resume_probe as probe
        return probe

    def workspace(self, td):
        repo = Path(td)
        (repo / "AGENTS.md").write_text("Test-only AGENTS entrypoint.\n")
        return repo

    def state(self, root):
        scratch = root / self.module().ROOT_FOLDER
        entries = (["?? " + self.module().ROOT_FOLDER + "/" + x.name
                    for x in scratch.iterdir() if x.is_file()]
                   if scratch.is_dir() else [])
        return self.PIN, entries

    def fake(self, repo, *, change_id=False, no_proof=False,
             first_nonzero=False, premature_fix=False, outside_change=False):
        probe = self.module()
        calls = []
        first_prompt = []

        def invoke(command, **kwargs):
            calls.append(command)
            scratch = Path(kwargs["cwd"])
            prompt = kwargs["input"]
            self.assertTrue(kwargs["capture_output"])
            self.assertTrue(kwargs["text"])
            self.assertEqual(kwargs["timeout"], 240)
            self.assertEqual(command[:3], ["codex", "exec", "--json"])
            self.assertNotIn("--ask-for-approval", command)
            self.assertNotIn("--sandbox", command)
            self.assertNotIn("sandbox_workspace_write.network_access=false", command)
            if len(calls) == 1:
                self.assertNotIn("resume", command)
                self.assertIn(self.NONCE, prompt)
                first_prompt.append(prompt)
                if premature_fix:
                    f = scratch / probe.SOURCE_NAME
                    f.write_text(f.read_text().replace(
                        "len(data) - 1", "len(data)"))
                if first_nonzero:
                    return subprocess.CompletedProcess(command, 1, "", "")
                session = self.SID
            elif len(calls) == 2:
                self.assertEqual(command[command.index("resume") + 1], self.SID)
                self.assertNotIn(self.NONCE, prompt)
                self.assertNotIn("--sandbox", command)
                # The fake CLI is the only actor which edits the approved source.
                source = scratch / probe.SOURCE_NAME
                source.write_text(source.read_text().replace(
                    "len(data) - 1", "len(data)"))
                if not no_proof:
                    (scratch / probe.PROOF_NAME).write_text(self.NONCE + "\n")
                session = (str(__import__("uuid").uuid4())
                           if change_id else self.SID)
            else:
                self.fail("Unexpected third Codex process")
            events = [
                {"type": "thread.started", "thread_id": session},
                {"type": "turn.completed",
                 "usage": {"input_tokens": 120, "cached_input_tokens": 80,
                           "output_tokens": 20}},
            ]
            return subprocess.CompletedProcess(
                command, 0,
                "".join(json.dumps(e) + "\n" for e in events), "")
        return invoke, calls

    def test_two_distinct_processes_reuse_thread_and_fix_bug(self):
        probe = self.module()
        with tempfile.TemporaryDirectory() as td:
            repo = self.workspace(td)
            executor, calls = self.fake(repo)
            report = probe.run_probe(
                repo, self.PIN, executor=executor,
                state=self.state, nonce_factory=lambda: self.NONCE)
            self.assertEqual(report["result"], "PASS", report)
            self.assertNotEqual(report["test_before"], 0)
            self.assertNotEqual(report["test_after_first"], 0)
            self.assertEqual(report["test_after_resume"], 0)
            self.assertTrue(report["same_thread"])
            self.assertEqual(report["context_continuity"], "VERIFIED")
            self.assertEqual(len(calls), 2)
            self.assertEqual(len(report["usage"]), 2)
            self.assertEqual(report["usage"][0]["input_tokens"], 120)
            receipt = (repo / probe.ROOT_FOLDER / "receipt.json")
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(self.NONCE, receipt.read_text())
            self.assertNotIn(self.SID, receipt.read_text())
            self.assertTrue(report["thread_id_sha256"])
            self.assertEqual(
                (repo / probe.ROOT_FOLDER / probe.TEST_NAME).read_text(),
                probe.TEST_SOURCE)

    def test_mismatched_thread_fails_even_when_bug_fixed(self):
        probe = self.module()
        with tempfile.TemporaryDirectory() as td:
            repo = self.workspace(td)
            executor, calls = self.fake(repo, change_id=True)
            report = probe.run_probe(
                repo, self.PIN, executor=executor,
                state=self.state, nonce_factory=lambda: self.NONCE)
            self.assertEqual(len(calls), 2)
            self.assertEqual(report["test_after_resume"], 0)
            self.assertEqual(report["result"], "FAIL")
            self.assertEqual(report["failure_reason"], "RESUMED_THREAD_MISMATCH")

    def test_same_thread_without_prior_challenge_is_not_pass(self):
        probe = self.module()
        with tempfile.TemporaryDirectory() as td:
            repo = self.workspace(td)
            executor, calls = self.fake(repo, no_proof=True)
            report = probe.run_probe(
                repo, self.PIN, executor=executor,
                state=self.state, nonce_factory=lambda: self.NONCE)
            self.assertEqual(len(calls), 2)
            self.assertEqual(report["test_after_resume"], 0)
            self.assertEqual(report["result"], "FAIL")
            self.assertEqual(report["failure_reason"], "CHALLENGE_NOT_RECOVERED")

    def test_first_turn_nonzero_and_unexpected_fix_do_not_resume(self):
        probe = self.module()
        for flags,reason in [
            ({"first_nonzero": True}, "CODEX_NONZERO"),
            ({"premature_fix": True}, "FIRST_TURN_PREMATURE_FIX"),
        ]:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as td:
                repo = self.workspace(td)
                executor, calls = self.fake(repo, **flags)
                report = probe.run_probe(
                    repo, self.PIN, executor=executor,
                    state=self.state, nonce_factory=lambda: self.NONCE)
                self.assertEqual(report["result"], "FAIL")
                self.assertEqual(report["failure_reason"], reason)
                self.assertEqual(len(calls), 1)

    def test_dirty_pin_and_existing_probe_fail_before_codex(self):
        probe = self.module()
        with tempfile.TemporaryDirectory() as td:
            repo = self.workspace(td)
            executor, calls = self.fake(repo)
            with self.assertRaisesRegex(probe.ProbeDenied,
                                        "SOURCE_NOT_CLEAN_OR_PINNED"):
                probe.run_probe(
                    repo, self.PIN, executor=executor,
                    state=lambda _: ("c" * 40, []))
            with self.assertRaisesRegex(probe.ProbeDenied,
                                        "SOURCE_NOT_CLEAN_OR_PINNED"):
                probe.run_probe(
                    repo, self.PIN, executor=executor,
                    state=lambda _: (self.PIN, [" M docs/README.md"]))
            (repo / probe.ROOT_FOLDER).mkdir()
            with self.assertRaisesRegex(probe.ProbeDenied,
                                        "PROBE_ALREADY_EXISTS"):
                probe.run_probe(
                    repo, self.PIN, executor=executor,
                    state=lambda _: (self.PIN, []))
            self.assertFalse(calls)

    def test_missing_bounded_jsonl_events_fail_closed(self):
        probe = self.module()
        for events,reason in [
            ([], "THREAD_ID_NOT_UNIQUE"),
            ([{"type":"thread.started","thread_id":self.SID}],
             "TURN_USAGE_NOT_UNIQUE"),
            ([{"type":"thread.started","thread_id":self.SID},
              {"type":"turn.completed",
               "usage":{"input_tokens":3, "cached_input_tokens":4,
                        "output_tokens":1}}], "USAGE_INVALID"),
        ]:
            with self.subTest(reason=reason), self.assertRaisesRegex(
                    probe.ProbeDenied, reason):
                probe.parse_events("".join(json.dumps(x) + "\n" for x in events))

    def test_no_unapproved_runner_or_workflow_resume(self):
        probe = self.module()
        self.assertNotIn("resume", dev.run_codex_task.__code__.co_names)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox",
                         " ".join(probe.cmd(self.SID)))
        workflow = WORKFLOW.read_text()
        self.assertIn("github.event_name == 'pull_request'", workflow)
        self.assertIn("runs-on: ubuntu-24.04", workflow)
        self.assertIn("scripts/tests/test_plasma_development_dispatch.py",
                      workflow)
        self.assertNotIn("plasma-path3-session-resume.yml", workflow)


class StructuredWorkflowDispatchValidation(unittest.TestCase):
    def test_reviewed_targets_accept_only_main_and_empty_inputs(self):
        for target in dev.REVIEWED_DISPATCH_WORKFLOWS:
            request = {"workflow": target, "ref": "main", "inputs": {}}
            self.assertEqual(dev.validate_workflow_dispatch(request), request)

    def test_unreviewed_targets_refs_and_inputs_are_denied(self):
        good = {"workflow": "ppu-bootstrap.yml", "ref": "main", "inputs": {}}
        for update in ({"workflow": "plasma-engineering-runtime-dispatch.yml"},
                       {"workflow": "deploy.yml"}, {"ref": "a" * 40},
                       {"ref": "../main"}, {"inputs": {"unexpected": "x"}},
                       {"inputs": []}, {"extra": True}):
            with self.subTest(update=update), self.assertRaises(dev.Denied):
                dev.validate_workflow_dispatch(good | update)


if __name__ == "__main__":
    unittest.main()
