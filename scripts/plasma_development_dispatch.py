#!/usr/bin/env python3
"""Owner-triggered PLASMA Development Mode dispatcher, shared Workflow/Runner.

Trusted dispatcher code stays on main; a reviewed development PR SHA may
supply a candidate task registry/workspace. No shell-based dispatch.
The product/qualification Runtime dispatcher remains independently disabled.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import select
import signal
import time
import tempfile
import sys
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import plasma_engineering_activity as engineering_activity

REPO = "physicslu/plasma"
OWNER = "physicslu"
ISSUE = 981
ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "specs/engineering-dispatch/development-tasks-v1.json"
VERSION = "plasma.engineering.development_tasks.v1"
COMMAND_PREFIX = "/plasma-dispatch run "
DYNAMIC_TASKS = {"path2-cli": "path2-work-order", "path3-codex": "path3-work-order"}
WORK_ORDER_PREFIX = "/plasma-dispatch work-order 981\n"
WORK_ORDER_SCHEMA = "plasma.development.work_order.v1"
# Explicit opt-in for a host-only observation. Engineering work stays unbounded.
QUICK_PROFILE = "quick-observe"
QUICK_MAX_SECONDS = 75
QUICK_MAX_TOOL_ITEMS = 12
QUICK_INPUT_TOKEN_BUDGET = 30000  # Post-turn alert; not a live hard cap.
# Owner-declared display phase, not a live stage, hardware permission or PASS.
MONITOR_PHASES = frozenset({
    "HOST_ONLY", "INSTALL", "RUNTIME", "PROGRAMMING_PROFILE", "FLASH_TEST",
})
# Explicit operator-public metadata; never derived from objective/acceptance.
# Single-line restricted vocabulary prevents control sequences, URLs, quotes,
# shell syntax and raw JSON from crossing the GitHub output/monitor boundary.
MONITOR_SUMMARY = re.compile(
    r"[A-Za-z0-9\u4e00-\u9fff]"
    r"[A-Za-z0-9\u4e00-\u9fff ,._()/+-]{6,78}"
    r"[A-Za-z0-9\u4e00-\u9fff)]\Z"
)
MONITOR_SENSITIVE = re.compile(
    r"\b(?:password|passwd|secret|credential|token|bearer|"
    r"private.key|api.key|authorization)\b|[a-fA-F0-9]{32,}",
    re.IGNORECASE,
)
# Fixed trusted-main Path 2 observation; NOT an arbitrary-script capability.
NATIVE_PREFLIGHT = "codex-native-install-v1"
EXPECTED_RUNNER = "SWPC-plasma-codex"
LOCAL_CS_OWNER_REPO = Path("/storage/projects/plasma/repo")
LOCAL_CS_DEPLOY_WORKTREE = Path("/storage/projects/plasma/worktrees/deploy")
OWNER_OPERATOR_WORKTREE = LOCAL_CS_DEPLOY_WORKTREE.with_name("operator")
OWNER_USER = "gordon"
TASK_ID = re.compile(r"[a-z][a-z0-9-]{2,63}\Z")
SHA40 = re.compile(r"[a-f0-9]{40}\Z")
SHA256 = re.compile(r"[a-f0-9]{64}\Z")

BRANCH_COMMAND = re.compile(
    r"/plasma-dispatch run (?P<task>[a-z][a-z0-9-]{2,63}) "
    r"--pr (?P<pr>[1-9][0-9]{0,7}) --sha (?P<sha>[a-f0-9]{40})"
    r"(?P<flags>(?: --auto-download)?(?: --auto-testing)?) 981\Z"
)
LEGACY_COMMAND = re.compile(
    r"/plasma-dispatch run (?P<task>[a-z][a-z0-9-]{2,63})"
    r"(?P<flags>(?: --auto-download)?(?: --auto-testing)?) 981\Z"
)


class Denied(ValueError):
    pass


def require(test: bool, code: str) -> None:
    if not test:
        raise Denied(code)


def parse_json(path: Path) -> object:
    require(path.is_file() and not path.is_symlink()
            and path.stat().st_size <= 65536, "JSON_FILE_DENIED")
    def unique(pairs: list[tuple[str, object]]) -> dict:
        value = {}
        for key, item in pairs:
            require(key not in value, "JSON_DUPLICATE_FIELD")
            value[key] = item
        return value
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


def task_by_id(registry: object, task_id: str) -> dict:
    require(type(registry) is dict and set(registry) == {
        "schema_version", "mode", "tasks",
    }, "REGISTRY_FIELDS_DENIED")
    require(registry["schema_version"] == VERSION
            and registry["mode"] == "development", "REGISTRY_MODE_DENIED")
    tasks = registry["tasks"]
    require(type(tasks) is dict and 1 <= len(tasks) <= 64,
            "REGISTRY_TASKS_DENIED")
    require(type(task_id) is str and TASK_ID.fullmatch(task_id) is not None
            and task_id in tasks, "TASK_ID_DENIED")
    task = tasks[task_id]
    require(type(task) is dict and "execution_path" in task,
            "TASK_FIELDS_DENIED")
    execution_path = task["execution_path"]
    require(execution_path in ("path2-cli", "path3-codex"),
            "PATH_NOT_SUPPORTED")
    if task_id == "hil-a2-cpu-only":
        require(execution_path == "path2-cli" and set(task) == {
            "execution_path", "capability", "work_order",
        }, "A2_TASK_FIELDS_DENIED")
        require(task["capability"] == "z2-cpu-only" and
                task["work_order"] ==
                "specs/engineering-dispatch/work-orders/hil-a2-cpu-only-r1.json",
                "A2_TASK_BINDING_DENIED")
        return task
    if execution_path == "path2-cli" and task.get("capability") == "vivado-host-build":
        # A candidate registry may not revive a fixed Site 1 build route.
        raise Denied("RETIRED_PATH2_FIXED_BUILD_TASK")
    if execution_path == "path2-cli":
        # Legacy CPU-only CLI fixtures keep their independent sandbox.
        require(set(task) >= {
            "execution_path", "script", "argv", "expected_stdout_sha256",
        } and set(task) <= {
            "execution_path", "script", "argv", "expected_stdout_sha256",
            "verification", "capability",
        }, "TASK_FIELDS_DENIED")
        require(task.get("capability", "cpu-only") == "cpu-only",
                "DEV_CAPABILITY_DENIED")
        require(task.get("verification", "sha256-only") == "sha256-only",
                "TASK_VERIFICATION_DENIED")
        path = task["script"]
        require(type(path) is str and re.fullmatch(
            r"scripts/experiments/[a-zA-Z0-9_-]+\.py", path
        ) is not None, "SCRIPT_PATH_DENIED")
        argv = task["argv"]
        require(type(argv) is list and len(argv) <= 8 and all(
            type(x) is str and re.fullmatch(r"[A-Za-z0-9._=/:-]{1,80}", x)
            and not x.startswith("-") and ".." not in x for x in argv
        ), "TASK_ARGS_DENIED")
    else:
        # Development Path 3 is a general engineering agent, not a
        # generated-Python-file-only fixture. The objective names the work;
        # the authorized candidate workspace may contain RTL, Tcl, docs, etc.
        require({"execution_path", "objective"} <= set(task)
                and set(task) <= {
                    "execution_path", "objective", "output_path",
                    "expected_stdout_sha256", "output_format",
                }, "TASK_FIELDS_DENIED")
        objective = task["objective"]
        require(type(objective) is str and 20 <= len(objective) <= 8192
                and not any(ord(c) < 32 and c not in "\n\r\t"
                            for c in objective),
                "CODEX_OBJECTIVE_DENIED")
        if "output_path" in task:
            path = task["output_path"]
            require(type(path) is str and re.fullmatch(
                r"scripts/experiments/plasma_[a-z0-9_]+_generated\.py",
                path,
            ) is not None, "CODEX_OUTPUT_PATH_DENIED")
        require(task.get("output_format", "text") in ("csv", "text"),
                "CODEX_EVIDENCE_FORMAT_DENIED")
    if execution_path == "path2-cli" or "expected_stdout_sha256" in task:
        require(type(task["expected_stdout_sha256"]) is str
                and SHA256.fullmatch(task["expected_stdout_sha256"]) is not None,
                "OUTPUT_DIGEST_INVALID")
    return task


# Only reviewed build/package workflows are candidates for structured dispatch.
# Their current workflow_dispatch declarations accept no inputs.
REVIEWED_DISPATCH_WORKFLOWS = frozenset({
    "ppu-bootstrap.yml", "z2-ps-release.yml", "control-station-runtime.yml",
    "windows-control-station-installer.yml", "macos-control-station-installer.yml",
})


def validate_workflow_dispatch(value: object) -> dict:
    """Validate the bounded request without executing or contacting GitHub."""
    require(type(value) is dict and set(value) == {"workflow", "ref", "inputs"},
            "WORKFLOW_DISPATCH_FIELDS_DENIED")
    require(type(value["workflow"]) is str and
            value["workflow"] in REVIEWED_DISPATCH_WORKFLOWS,
            "WORKFLOW_DISPATCH_TARGET_DENIED")
    # GitHub dispatch accepts branch/tag names. Only main is reviewed here;
    # its SHA is checked immediately before POST, but may move afterward.
    require(value["ref"] == "main",
            "WORKFLOW_DISPATCH_REF_DENIED")
    require(type(value["inputs"]) is dict and not value["inputs"],
            "WORKFLOW_DISPATCH_INPUTS_DENIED")
    return value


def parse_dynamic_work_order(event: object) -> dict:
    """Owner's single Issue comment is the Work Order; no registry edit.

    The JSON must be exact and immutable within this created event. Stage
    names bound physical effects; they do not override the installed hardware
    Runtime Guard or grant OS privileges to the Codex worker.
    """
    require(type(event) is dict and type(event.get("comment")) is dict,
            "WORK_ORDER_EVENT_DENIED")
    body = event["comment"].get("body")
    require(type(body) is str and body.startswith(WORK_ORDER_PREFIX)
            and len(body.encode("utf-8")) <= 12288,
            "WORK_ORDER_FORMAT_DENIED")

    def unique(pairs):
        data = {}
        for key, val in pairs:
            require(key not in data, "WORK_ORDER_DUPLICATE_FIELD")
            data[key] = val
        return data

    try:
        order = json.loads(body[len(WORK_ORDER_PREFIX):],
                           object_pairs_hook=unique)
    except (ValueError, TypeError):
        raise Denied("WORK_ORDER_JSON_DENIED") from None
    require(type(order) is dict and
            set(order) >= {"schema", "objective", "acceptance",
                           "execution_path", "capability"}
            and set(order) <= {"schema", "objective", "acceptance", "scope",
                               "execution_path", "capability",
                               "pr_number", "source_sha", "native_preflight", "script", "argv",
                               "expected_stdout_sha256", "verification",
                               "timeout_seconds", "project", "operation",
                               "toolchain", "board_repo_sha",
                                "monitor_summary", "codex_execution",
                               "codex_profile", "artifact_source", "monitor_phase",
                               "workflow_dispatch", "execution_identity", "owner_ppu"},
            "WORK_ORDER_FIELDS_DENIED")
    require(order["schema"] == WORK_ORDER_SCHEMA,
            "WORK_ORDER_SCHEMA_DENIED")
    for key in ("objective", "acceptance"):
        val = order[key]
        require(type(val) is str and 20 <= len(val) <= 8192
                and not any(ord(ch) < 32 and ch not in "\n\r\t"
                            for ch in val), "WORK_ORDER_TEXT_DENIED")
    require(len(order["objective"]) + len(order["acceptance"]) <= 10000,
            "WORK_ORDER_TOO_LARGE")
    if "monitor_summary" in order:
        summary = order["monitor_summary"]
        require(type(summary) is str and
                MONITOR_SUMMARY.fullmatch(summary) is not None and
                MONITOR_SENSITIVE.search(summary) is None,
                "WORK_ORDER_MONITOR_SUMMARY_DENIED")
    if "monitor_phase" in order:
        require(type(order["monitor_phase"]) is str and
                order["monitor_phase"] in MONITOR_PHASES,
                "WORK_ORDER_MONITOR_PHASE_DENIED")
    path, capability, scope = (order["execution_path"],
                               order["capability"], order.get("scope"))
    if "owner_ppu" in order:
        op = order["owner_ppu"]
        require(path == "path3-codex" and type(op) is dict and
                not {"codex_profile", "codex_execution", "artifact_source"}.intersection(order)
                and (op == {"action": "status"} or
                     (set(op) == {"action", "release", "sha256"} and
                      op["action"] == "update" and type(op["release"]) is str and
                      re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+-[a-f0-9]{12}", op["release"])
                      and type(op["sha256"]) is str and SHA256.fullmatch(op["sha256"]))),
                "PATH3_OWNER_PPU_DENIED")
    identity = order.get("execution_identity", "runner")
    require(identity in ("runner", "owner") and
            (identity != "owner" or
             (path == "path2-cli" and capability == "operator-cli")),
            "WORK_ORDER_EXECUTION_IDENTITY_DENIED")
    require(type(path) is str and path in DYNAMIC_TASKS and
            type(capability) is str,
            "WORK_ORDER_PATH_DENIED")
    base = {"schema", "objective", "acceptance", "scope",
            "execution_path", "capability"}
    optional_ref = {"pr_number", "source_sha"}
    if capability == "workflow-dispatch":
        require(path == "path2-cli" and
                set(order) == base | {"pr_number", "source_sha", "workflow_dispatch"} and
                scope == "hosted" and order["pr_number"] == 0 and
                type(order["pr_number"]) is int and
                type(order["source_sha"]) is str and
                SHA40.fullmatch(order["source_sha"]) is not None,
                "WORKFLOW_DISPATCH_SCOPE_DENIED")
        validate_workflow_dispatch(order["workflow_dispatch"])
    elif path == "path3-codex":
        quick = order.get("codex_profile") == QUICK_PROFILE
        allowed = (base - {"scope"}) | optional_ref | {
            "monitor_summary", "codex_execution", "codex_profile", "owner_ppu",
            "artifact_source", "monitor_phase", "execution_identity"}
        if quick:
            allowed |= {"scope"}
        require(capability == "codex-workspace" and identity == "runner" and
                set(order) <= allowed and
                ("codex_execution" not in order or
                 order["codex_execution"] == "guarded-hardware-no-sandbox") and
                ("codex_profile" not in order or quick) and
                (not quick or (order.get("scope") == "host-only"
                 and "codex_execution" not in order
                 and order.get("pr_number", 0) == 0)),
                "WORK_ORDER_PATH3_FIELDS_DENIED")
        if "artifact_source" in order:
            source = order["artifact_source"]
            require(type(source) is dict and
                    set(source) == {"run_id", "source_sha"} and
                    type(source["run_id"]) is int and
                    1 <= source["run_id"] <= 999_999_999_999_999 and
                    type(source["source_sha"]) is str and
                    SHA40.fullmatch(source["source_sha"]) is not None and
                    not quick and order.get("pr_number", 0) == 0 and
                    order.get("codex_execution") == "guarded-hardware-no-sandbox",
                    "WORK_ORDER_ARTIFACT_SOURCE_DENIED")
    elif capability == "cpu-only" and "native_preflight" in order:
        # Existing Path 2 task_id and Runner. No candidate scripts, shell,
        # path parameters, model or hardware under this one main-only route.
        require(path == "path2-cli" and scope == "host-only" and
                order["native_preflight"] == NATIVE_PREFLIGHT and
                set(order) == base | optional_ref | {"native_preflight"} |
                 ({"monitor_summary"} if "monitor_summary" in order else set()) and
                order.get("pr_number") == 0 and
                type(order.get("pr_number")) is int and
                type(order.get("source_sha")) is str,
                "WORK_ORDER_NATIVE_PREFLIGHT_SCOPE_DENIED")
    elif capability == "cpu-only":
        # The generic CPU-only route is not a fixed experiment registry.
        # Scope defaults to host-only; the existing Bubblewrap sandbox is
        # mandatory at execution regardless of this optional metadata.
        require(path == "path2-cli" and scope in (None, "host-only") and
                {"script", "argv"} <= set(order)
                and set(order) <= base | optional_ref |
                {"script", "argv", "expected_stdout_sha256", "verification",
                 "timeout_seconds", "monitor_summary"},
                "WORK_ORDER_PATH2_FIELDS_DENIED")
        mode = order.get("verification", "stdout-sha256")
        require(type(mode) is str and
                mode in ("stdout-sha256", "exit-code"),
                "WORK_ORDER_VERIFICATION_DENIED")
        if mode == "stdout-sha256":
            require("expected_stdout_sha256" in order and
                    type(order["expected_stdout_sha256"]) is str and
                    SHA256.fullmatch(order["expected_stdout_sha256"]) is not None,
                    "WORK_ORDER_OUTPUT_DIGEST_DENIED")
        else:
            require("expected_stdout_sha256" not in order,
                    "WORK_ORDER_EXIT_CODE_DIGEST_CONFLICT")
        script = order["script"]
        # Host-only Bubblewrap still prevents network/device access, so
        # source-pinned CLI scripts can live anywhere under scripts/.
        # No path traversal, dot component, absolute path or shell entry.
        require(type(script) is str and re.fullmatch(
            r"scripts/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.py", script
        ) is not None, "SCRIPT_PATH_DENIED")
        argv = order["argv"]
        require(type(argv) is list and len(argv) <= 16 and all(
            type(x) is str and re.fullmatch(
                r"[A-Za-z0-9._=/,:@+%~-]{1,256}", x
            ) is not None and ".." not in x for x in argv
        ), "TASK_ARGS_DENIED")
        timeout_seconds = order.get("timeout_seconds", 120)
        require(type(timeout_seconds) is int and
                1 <= timeout_seconds <= 180, "WORK_ORDER_TIMEOUT_DENIED")
    elif capability == "operator-cli":
        # Owner-reviewed deterministic CLI. No operation/Project/F1-B allowlist.
        # The exact pinned repo script runs as the existing NON-root SWPC worker;
        # any Z2/DUT authority remains subject to actual OS and hardware guards.
        trusted_accept = (order.get("script") ==
                          "scripts/plasma_trusted_z2_ci_artifact.py" and
                          order.get("argv") == ["accept"])
        require(path == "path2-cli" and
                scope == ("host-only" if trusted_accept else "guarded-hardware") and
                (not trusted_accept or "artifact_source" in order) and
                (not trusted_accept or identity == "owner") and
                {"script", "argv"} <= set(order) and
                set(order) <= base | optional_ref |
                {"script", "argv", "timeout_seconds", "monitor_summary",
                 "artifact_source", "execution_identity"},
                "WORK_ORDER_OPERATOR_CLI_FIELDS_DENIED")
        script = order["script"]
        # Keep the canonical Bash entrypoint without permitting arbitrary
        # shell scripts or command strings; its subcommands are not allowlisted.
        require(type(script) is str and
                (script == "scripts/plasmactl" or re.fullmatch(
                    r"(?:scripts|pl|software)/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.py",
                    script) is not None),
                "WORK_ORDER_OPERATOR_CLI_SCRIPT_DENIED")
        argv = order["argv"]
        require(type(argv) is list and len(argv) <= 32 and all(
            type(arg) is str and len(arg) <= 2048 and
            not any(ord(ch) < 32 or ord(ch) == 127 for ch in arg)
            for arg in argv), "WORK_ORDER_OPERATOR_CLI_ARGS_DENIED")
        timeout_seconds = order.get("timeout_seconds", 600)
        require(type(timeout_seconds) is int and
                1 <= timeout_seconds <= 1800,
                "WORK_ORDER_OPERATOR_CLI_TIMEOUT_DENIED")
        # Path 2 may request only the already-qualified CI Kit handoff used
        # by Path 3. No candidate GitHub token, arbitrary URL, or PR artifact.
        if "artifact_source" in order:
            source = order["artifact_source"]
            require(order.get("pr_number", 0) == 0
                    and type(source) is dict
                    and set(source) == {"run_id", "source_sha"}
                    and type(source["run_id"]) is int
                    and 1 <= source["run_id"] <= 999_999_999_999_999
                    and type(source["source_sha"]) is str
                    and SHA40.fullmatch(source["source_sha"]) is not None
                    and (trusted_accept or
                         (order["script"] == "scripts/plasmactl"
                          and order["argv"][0:2] == ["ppu", "update"]
                          and "--source-sha" in order["argv"]
                          and order["argv"][order["argv"].index("--source-sha") + 1:
                                            order["argv"].index("--source-sha") + 2] ==
                              [source["source_sha"]])),
                    "PATH2_RUNTIME_ARTIFACT_SOURCE_DENIED")
    elif capability == "vivado-host-build":
        # Admission accepts a pinned project path from trusted main or an
        # exact PR HEAD. The selected driver still proves its project contract.
        require(path == "path2-cli" and scope in (None, "host-only")
                and {"project", "toolchain", "board_repo_sha"} <= set(order)
                and set(order) <= base | optional_ref |
                {"project", "toolchain", "board_repo_sha", "monitor_summary"}
                and type(order["project"]) is str
                and re.fullmatch(r"pl/projects/[a-z0-9-]{3,70}",
                                 order["project"]) is not None
                and order["toolchain"] == "2026.1"
                and type(order["board_repo_sha"]) is str
                and SHA40.fullmatch(order["board_repo_sha"]) is not None,
                "WORK_ORDER_VIVADO_HOST_BUILD_DENIED")
    else:
        raise Denied("WORK_ORDER_CAPABILITY_DENIED")
    number = order.get("pr_number", 0)
    require(type(number) is int and 0 <= number <= 99999999,
            "WORK_ORDER_PR_DENIED")
    if number:
        require(type(order.get("source_sha")) is str and
                SHA40.fullmatch(order["source_sha"]) is not None,
                "WORK_ORDER_SOURCE_DENIED")
    elif capability == "workflow-dispatch":
        pass  # Exact main source is bound to the event in request().
    elif order.get("native_preflight") == NATIVE_PREFLIGHT:
        # Separate owner-scoped bootstrap: exact event main, Path 2 only.
        require(type(order.get("source_sha")) is str and
                SHA40.fullmatch(order["source_sha"]) is not None,
                "WORK_ORDER_NATIVE_MAIN_SHA_REQUIRED")
    else:
        require("source_sha" not in order,
                "WORK_ORDER_MAIN_SHA_NOT_EVENT_PINNED")
    return order


def work_order_digest(order: dict) -> str:
    data = json.dumps(order, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def task_for_request(registry: object, req: dict, event: object) -> dict:
    if req["task_id"] not in DYNAMIC_TASKS.values():
        return task_by_id(registry, req["task_id"])
    # Keep the existing registry identity check, but the generic Work Order
    # is never listed in its per-task catalogue.
    require(type(registry) is dict and
            set(registry) == {"schema_version", "mode", "tasks"} and
            registry["schema_version"] == VERSION and
            registry["mode"] == "development" and
            type(registry["tasks"]) is dict,
            "REGISTRY_FIELDS_DENIED")
    order = parse_dynamic_work_order(event)
    require(req["task_id"] == DYNAMIC_TASKS[order["execution_path"]] and
            req.get("work_order_sha256") == work_order_digest(order),
            "WORK_ORDER_DIGEST_MISMATCH")
    task = {
        "execution_path": order["execution_path"],
        "capability": order["capability"],
        "objective": order["objective"],
        "acceptance": order["acceptance"],
        "work_order_sha256": req["work_order_sha256"],
    }
    if "owner_ppu" in order:
        task["owner_ppu"] = order["owner_ppu"]
    if "workflow_dispatch" in order:
        task["workflow_dispatch"] = order["workflow_dispatch"]
    if "monitor_summary" in order:
        task["monitor_summary"] = order["monitor_summary"]
    if "monitor_phase" in order:
        task["monitor_phase"] = order["monitor_phase"]
    if "codex_execution" in order:
        task["codex_execution"] = order["codex_execution"]
    if "artifact_source" in order:
        task["artifact_source"] = order["artifact_source"]
    if "execution_identity" in order:
        task["execution_identity"] = order["execution_identity"]
    if "codex_profile" in order:
        task["codex_profile"] = order["codex_profile"]
        task["work_order_scope"] = "host-only"
    if order["execution_path"] == "path2-cli":
        task["work_order_scope"] = order.get("scope", "host-only")
        if order["capability"] == "cpu-only":
            task["verification"] = order.get("verification", "stdout-sha256")
            task["timeout_seconds"] = order.get("timeout_seconds", 120)
        elif order["capability"] == "operator-cli":
            task["verification"] = "exit-code"
            task["timeout_seconds"] = order.get("timeout_seconds", 600)
    if "native_preflight" in order:
        task["native_preflight"] = order["native_preflight"]
    for key in ("script", "argv", "expected_stdout_sha256",
                "project", "operation", "toolchain", "board_repo_sha"):
        if key in order:
            task[key] = order[key]
    return task


def candidate_handoff_inputs(order: dict) -> tuple[str, dict] | None:
    argv = order.get("argv")
    if type(argv) is not list or not argv or argv[0] not in (
            "candidate-handoff-audit", "candidate-handoff-deliver"):
        return None
    deliver = argv[0] == "candidate-handoff-deliver"
    require(order["execution_path"] == "path2-cli" and
            order.get("script") == "scripts/plasma_trusted_z2_ci_artifact.py" and
            (order["capability"], order.get("scope"), order.get("execution_identity", "runner"))
            == (("operator-cli", "guarded-hardware", "owner") if deliver
                else ("cpu-only", "host-only", "runner")) and
            ((order["pr_number"] == 0 and len(argv) == 15) if deliver
             else (order["pr_number"] > 0 and len(argv) == 10)),
            "CANDIDATE_HANDOFF_SCOPE_DENIED")
    _, target, base, build, run, item, digest, proof_run, proof_item, proof_digest = argv[:10]
    ids = re.compile(r"[1-9][0-9]{0,14}")
    require(all(ids.fullmatch(value) for value in (run, item, proof_run, proof_item)) and
            SHA40.fullmatch(base) is not None and SHA40.fullmatch(build) is not None and
            SHA256.fullmatch(digest) is not None and SHA256.fullmatch(proof_digest) is not None,
            "CANDIDATE_AUDIT_PIN_DENIED")
    pins = dict(target=target, base=base, build=build, run=int(run), item=int(item),
                digest=digest, proof_run=int(proof_run), proof_item=int(proof_item),
                proof_digest=proof_digest)
    if not deliver:
        return "candidate_audit", pins
    pr, head, device, archive, expires = argv[10:]
    require(target == "z2" and ids.fullmatch(pr) and SHA40.fullmatch(head) and
            re.fullmatch(r"ppu-device-[0-9a-f]{24}", device) and
            SHA256.fullmatch(archive) and re.fullmatch(r"[1-9][0-9]{9}", expires),
            "CANDIDATE_DELIVERY_PIN_DENIED")
    return "candidate_delivery", {**pins, "pr_number": int(pr), "head_sha": head,
                                   "device_id": device, "archive": archive, "expires": int(expires)}


def require_candidate_fresh(comment: dict, expires: int) -> None:
    try:
        created = datetime.fromisoformat(comment["created_at"].replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError, TypeError, AttributeError):
        raise Denied("CANDIDATE_AUTHORIZATION_TIME_DENIED") from None
    require(created <= time.time() < expires <= created + 3600,
            "CANDIDATE_AUTHORIZATION_EXPIRED")


def request(event: object, context: dict) -> dict:
    """Verify owner, issue and exact command before any candidate checkout."""
    require(type(event) is dict and event.get("action") == "created",
            "EVENT_ACTION_DENIED")
    require(context.get("GITHUB_EVENT_NAME") == "issue_comment"
            and context.get("GITHUB_ACTOR") == OWNER
            and context.get("GITHUB_REPOSITORY") == REPO
            and context.get("GITHUB_REF") == "refs/heads/main",
            "EVENT_CONTEXT_DENIED")
    sha = context.get("GITHUB_SHA")
    require(type(sha) is str and SHA40.fullmatch(sha) is not None,
            "REVIEWED_SHA_INVALID")
    issue, comment, sender, repository = (
        event.get("issue"), event.get("comment"),
        event.get("sender"), event.get("repository"),
    )
    require(all(type(x) is dict for x in (
        issue, comment, sender, repository,
    )), "EVENT_SHAPE_DENIED")
    require(type(issue.get("number")) is int and issue["number"] == ISSUE
            and "pull_request" not in issue, "EVENT_ISSUE_DENIED")
    require(sender.get("login") == OWNER
            and type(comment.get("user")) is dict
            and comment["user"].get("login") == OWNER
            and repository.get("full_name") == REPO,
            "EVENT_OWNER_DENIED")
    require(type(comment.get("id")) is int and comment["id"] > 0,
            "EVENT_COMMENT_ID_DENIED")
    body = comment.get("body")
    require(type(body) is str and 0 < len(body) <= 12288,
            "COMMAND_DENIED")
    if body.startswith(WORK_ORDER_PREFIX):
        order = parse_dynamic_work_order(event)
        if order["capability"] == "workflow-dispatch":
            require(order["source_sha"] == sha, "WORKFLOW_DISPATCH_SOURCE_MISMATCH")
        if (order.get("native_preflight") == NATIVE_PREFLIGHT and
                order["pr_number"] == 0):
            require(order["source_sha"] == sha,
                    "WORK_ORDER_NATIVE_MAIN_SHA_MISMATCH")
        if order.get("argv", [None])[:1] == ["candidate-kit-build"]:
            argv = order["argv"]
            require(context.get("GITHUB_RUN_ATTEMPT") == "1" and
                    order["execution_path"] == "path2-cli" and
                    order["capability"] == "cpu-only" and order.get("scope") == "host-only" and
                    order.get("script") == "scripts/plasma_trusted_z2_ci_artifact.py" and
                    order["pr_number"] > 0 and len(argv) == 2 and SHA40.fullmatch(argv[1]),
                    "CANDIDATE_BUILD_SCOPE_DENIED")
            candidate_build = argv[1]
        else:
            candidate_build = None
        handoff = candidate_handoff_inputs(order)
        scoped = dict([handoff]) if handoff else {}
        if handoff is not None:
            require(context.get("GITHUB_RUN_ATTEMPT") == "1", "CANDIDATE_AUDIT_SCOPE_DENIED")
        if "candidate_delivery" in scoped:
            delivery = scoped["candidate_delivery"]
            require(delivery["base"] == sha and
                    "artifact_source" not in order, "CANDIDATE_DELIVERY_MAIN_REQUIRED")
            require_candidate_fresh(comment, delivery["expires"])
            scoped["claim_ref"] = (f"refs/heads/plasma-engineering-claims/{ISSUE}/"
                                  f"candidate-{comment['id']}-{work_order_digest(order)[:16]}-r1")
        return {
            **scoped,
            **({"candidate_build": candidate_build} if candidate_build else {}),
            "task_id": DYNAMIC_TASKS[order["execution_path"]],
            "auto_download_after_build_success": False,
            "auto_test_after_download_success": False,
            "pr_number": order.get("pr_number", 0),
            "source_sha": order.get("source_sha", sha),
            "trusted_sha": sha,
            "comment_id": comment["id"],
            "issue_number": ISSUE,
            "work_order_sha256": work_order_digest(order),
        }
    require(len(body) <= 200, "COMMAND_DENIED")
    branch_match = BRANCH_COMMAND.fullmatch(body)
    legacy_match = LEGACY_COMMAND.fullmatch(body)
    require(branch_match is not None or legacy_match is not None,
            "EXACT_COMMAND_DENIED")
    match = branch_match or legacy_match
    task_id = match.group("task")
    flags = match.group("flags") or ""
    auto_download = " --auto-download" in flags
    auto_testing = " --auto-testing" in flags
    require(not auto_download and not auto_testing,
            "RETIRED_PATH2_AUTO_STAGE_FLAGS")
    return {
        "task_id": task_id,
        "auto_download_after_build_success": auto_download,
        "auto_test_after_download_success": auto_testing,
        "pr_number": int(branch_match.group("pr")) if branch_match else 0,
        "source_sha": branch_match.group("sha") if branch_match else sha,
        "trusted_sha": sha,
        "comment_id": comment["id"],
        "issue_number": ISSUE,
    }


def verify_pr(pr: object, req: dict) -> None:
    """Authorize exact, open, same-repository, owner-created PR HEAD."""
    require(type(pr) is dict and req["pr_number"] > 0,
            "PR_METADATA_DENIED")
    require(type(pr.get("number")) is int and
            pr["number"] == req["pr_number"], "PR_NUMBER_MISMATCH")
    require(pr.get("state") == "open" and
            pr.get("merged_at") is None, "PR_NOT_OPEN")
    head, base, author = pr.get("head"), pr.get("base"), pr.get("user")
    require(all(type(x) is dict for x in (head, base, author)),
            "PR_SHAPE_DENIED")
    require(type(head.get("repo")) is dict and
            head["repo"].get("full_name") == REPO and
            type(base.get("repo")) is dict and
            base["repo"].get("full_name") == REPO and
            base.get("ref") == "main", "PR_REPOSITORY_OR_BASE_DENIED")
    require(author.get("login") == OWNER and
            type(head.get("ref")) is str and
            bool(head["ref"]) and head["ref"] != "main",
            "PR_OWNER_OR_BRANCH_DENIED")
    require(head.get("sha") == req["source_sha"],
            "PR_HEAD_SHA_MISMATCH")


def authorize(event: object, context: dict, registry: object,
              pr_info: object = None) -> dict:
    req = request(event, context)
    if req["pr_number"]:
        verify_pr(pr_info, req)
    else:
        require(pr_info is None, "UNEXPECTED_PR_METADATA")
    task = task_for_request(registry, req, event)
    if "owner_ppu" in task:
        require(context.get("GITHUB_RUN_ATTEMPT") == "1", "PATH3_OWNER_REPLAY_DENIED")
    a2_claim = {}
    if req["task_id"] == "hil-a2-cpu-only":
        # A hardware-capable task cannot use untrusted PR-candidate code.
        # The main-only Issue command must pin trusted == source exactly.
        require(req["pr_number"] == 0 and
                req["source_sha"] == req["trusted_sha"],
                "A2_TRUSTED_MAIN_ONLY")
        require(context.get("GITHUB_RUN_ATTEMPT") == "1",
                "A2_REPLAY_RUN_ATTEMPT_DENIED")
        work_order = parse_json(ROOT / task["work_order"])
        policy = parse_json(ROOT / "specs/engineering-dispatch/capabilities-v1.json")
        import plasma_engineering_dispatch_v1 as contracts
        try:
            contracts.validate_work_order(work_order, policy)
        except contracts.ContractDenied:
            raise Denied("A2_WORK_ORDER_CONTRACT_DENIED") from None
        require(work_order["work_order_id"] == req["task_id"] and
                work_order["issue_number"] == ISSUE and
                work_order["authorization_kind"] == "hardware-one-shot" and
                work_order["capability"] == "z2-cpu-only" and
                work_order["entrypoint"] == "z2-cpu-only",
                "A2_WORK_ORDER_SCOPE_DENIED")
        work_sha = contracts.digest(work_order)
        a2_claim = {
            "work_order_sha256": work_sha,
            "claim_ref": (f"refs/heads/plasma-engineering-claims/{ISSUE}/"
                          f"a2-{req['comment_id']}-{work_sha[:16]}-r1"),
        }
    if task.get("capability") == "workflow-dispatch":
        require(context.get("GITHUB_RUN_ATTEMPT") == "1", "WORKFLOW_DISPATCH_REPLAY_DENIED")
        a2_claim = {"claim_ref": (f"refs/heads/plasma-engineering-claims/{ISSUE}/"
                     f"workflow-{req['comment_id']}-{req['work_order_sha256'][:16]}-r1")}
    if task.get("capability") in ("vivado-host-build", "operator-cli"):
        # Owner-approved immutable PR SHA is admissible before merge.
        # verify_pr() above has already checked the live same-repo owner PR,
        # exact current HEAD and main base; do not equate merge with trust.
        require(
            (req["pr_number"] == 0 and
             req["source_sha"] == req["trusted_sha"]) or
            (req["pr_number"] > 0 and
             req["source_sha"] != req["trusted_sha"]),
            "HOST_BUILD_SOURCE_BINDING_DENIED")
    # Display-only category derived from the validated task capability/stage.
    # No freeform Work Order command, stdout or candidate data enters the pane.
    monitor_stage = ""
    if task["execution_path"] == "path2-cli":
        if task.get("capability") == "workflow-dispatch":
            monitor_stage = "Hosted workflow dispatch"
        elif task.get("native_preflight") == NATIVE_PREFLIGHT:
            monitor_stage = "Native preflight"
        elif task.get("capability") == "operator-cli":
            monitor_stage = "Guarded CLI"
        elif task.get("capability") == "vivado-host-build":
            monitor_stage = "Vivado host build"
        else:
            monitor_stage = "CPU-only CLI"
    return {
        "status": "AUTHORIZED_DEV_TASK",
        "monitor_stage": monitor_stage,
        "authorized_operation": None,
        **req,
        "pinned_sha": req["source_sha"],
        "execution_path": task["execution_path"],
        "execution_identity": task.get("execution_identity", "runner"),
        **({"workflow_dispatch": task["workflow_dispatch"]} if "workflow_dispatch" in task else {}),
        "execution_capability": (
            "z2-cpu-only" if req["task_id"] == "hil-a2-cpu-only"
            else task.get("capability", "cpu-only")
                 if task["execution_path"] == "path2-cli"
            else "codex-workspace"
        ),
        # Only explicit, checksum-bound, operator-public Path 2/3 metadata.
        # No objective, acceptance, prompt, or Work Order JSON in this field.
        "monitor_summary": task.get("monitor_summary", ""),
        # Only owner-authenticated, hash-bound Path 3 display metadata.
        "monitor_phase": task.get("monitor_phase", ""),
        **({"artifact_run_id": str(task["artifact_source"]["run_id"]),
            "artifact_source_sha": task["artifact_source"]["source_sha"]}
          if "artifact_source" in task else {}),
        **a2_claim,
    }



def reviewed_host_build_driver(*, workspace: Path, approval: dict):
    """Use trusted main for main builds, an exact owner-pinned PR driver otherwise.

    The trusted dispatcher owns all authorization; the exact PR candidate
    driver must independently qualify its project contract and host artifacts.
    """
    if approval["pr_number"] == 0:
        import plasma_vivado_host_build as build
        return build
    root = workspace.resolve(strict=True)
    candidate = root / "scripts/plasma_vivado_host_build.py"
    require(candidate.is_file() and not candidate.is_symlink() and
            candidate.resolve(strict=True).is_relative_to(root) and
            candidate.stat().st_size <= 65536,
            "HOST_BUILD_CANDIDATE_DRIVER_DENIED")
    spec = importlib.util.spec_from_file_location(
        "plasma_reviewed_candidate_vivado_host_build", candidate)
    require(spec is not None and spec.loader is not None,
            "HOST_BUILD_CANDIDATE_DRIVER_INVALID")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    return build

def sync_owner_source(owner_repo: Path, deploy_tree: Path, pinned_sha: str, *,
                      deploy: bool, workspace_root: Path, executor,
                      operator: bool = False, pr_number: int = 0) -> None:
    """Prepare a fixed Owner worktree, never the owner's interactive checkout.

    Control Station maintenance retains main-only fast-forward semantics.
    The separate operator worktree can select an authenticated exact PR HEAD.
    The canonical repository is the Git object/ref source only.
    """
    require(type(pr_number) is int and 0 <= pr_number <= 99999999
            and (pr_number == 0 or operator),
            "OWNER_OPERATOR_SOURCE_DENIED")
    require(SHA40.fullmatch(pinned_sha) is not None, "LOCAL_CS_OWNER_SOURCE_SHA_DENIED")
    pinned = pinned_sha.encode("ascii")

    def git(root, args, reason, expected=None, timeout=15):
        command = ["sudo", "-n", "-u", OWNER_USER, "git", "-C", str(root), *args]
        try:
            checked = executor(command, cwd=workspace_root,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise Denied(reason) from None
        value = checked.stdout.strip()
        require(checked.returncode == 0 and
                (expected is None or value == expected), reason)
        return value

    def clean():
        git(deploy_tree, ["status", "--porcelain", "--untracked-files=normal"],
            "LOCAL_CS_DEPLOY_SOURCE_DIRTY", b"")

    def identity():
        # Only the fixed linked worktree of the canonical Git repository is
        # eligible. Never execute an unrelated repository or a symlink.
        require(deploy_tree.is_dir() and not deploy_tree.is_symlink()
                and deploy_tree.resolve() == deploy_tree
                and (deploy_tree / ".git").is_file()
                and not (deploy_tree / ".git").is_symlink(),
                "LOCAL_CS_DEPLOY_WORKTREE_DENIED")
        common = git(owner_repo, ["rev-parse", "--path-format=absolute", "--git-common-dir"],
                     "LOCAL_CS_OWNER_REPO_DENIED")
        git(deploy_tree, ["rev-parse", "--path-format=absolute", "--git-common-dir"],
            "LOCAL_CS_DEPLOY_WORKTREE_DENIED", common)
        git(deploy_tree, ["rev-parse", "--show-toplevel"],
            "LOCAL_CS_DEPLOY_WORKTREE_DENIED", str(deploy_tree).encode())
        git(deploy_tree, ["rev-parse", "--abbrev-ref", "HEAD"],
            "LOCAL_CS_DEPLOY_BRANCH_DENIED", b"HEAD")

    def head():
        return git(deploy_tree, ["rev-parse", "HEAD"], "LOCAL_CS_OWNER_SOURCE_SHA_DENIED")

    require(deploy_tree.parent.is_dir() and
            deploy_tree.parent.resolve() == deploy_tree.parent and
            not deploy_tree.is_symlink(), "LOCAL_CS_DEPLOY_WORKTREE_DENIED")
    present = deploy_tree.exists()
    if present:
        identity()
        clean()
    if not deploy:
        require(present and head() == pinned, "LOCAL_CS_OWNER_SOURCE_SHA_DENIED")
        return

    remote = git(owner_repo, ["remote", "get-url", "origin"], "LOCAL_CS_OWNER_REMOTE_DENIED")
    require(remote in {
        b"https://github.com/physicslu/plasma",
        b"https://github.com/physicslu/plasma.git",
        b"git@github.com:physicslu/plasma",
        b"git@github.com:physicslu/plasma.git",
        b"ssh://git@github.com/physicslu/plasma",
        b"ssh://git@github.com/physicslu/plasma.git",
    }, "LOCAL_CS_OWNER_REMOTE_DENIED")
    if pr_number:
        git(owner_repo, ["fetch", "--no-tags", "--no-recurse-submodules", "origin",
                         f"refs/pull/{pr_number}/head"],
            "OWNER_OPERATOR_PR_FETCH_DENIED", timeout=120)
        git(owner_repo, ["rev-parse", "FETCH_HEAD"], "OWNER_OPERATOR_PR_SHA_DENIED", pinned)
    else:
        git(owner_repo, ["fetch", "--no-tags", "--no-recurse-submodules", "origin",
                         "refs/heads/main:refs/remotes/origin/main"],
            "LOCAL_CS_OWNER_FETCH_DENIED", timeout=120)
        git(owner_repo, ["merge-base", "--is-ancestor", pinned_sha, "refs/remotes/origin/main"],
            "LOCAL_CS_OWNER_PIN_NOT_MAIN")

    if not present:
        git(owner_repo, ["-c", "core.hooksPath=/dev/null", "worktree", "add",
                         "--detach", str(deploy_tree), pinned_sha],
            "LOCAL_CS_DEPLOY_WORKTREE_CREATE_DENIED", timeout=120)
    else:
        previous = head()
        require(re.fullmatch(rb"[a-f0-9]{40}", previous) is not None,
                "LOCAL_CS_OWNER_SOURCE_SHA_DENIED")
        if previous != pinned:
            if not operator:
                git(deploy_tree, ["merge-base", "--is-ancestor", previous.decode("ascii"), pinned_sha],
                    "LOCAL_CS_OWNER_NON_FAST_FORWARD")
            identity()
            clean()
            require(head() == previous, "LOCAL_CS_OWNER_SOURCE_CHANGED")
            git(deploy_tree, ["-c", "core.hooksPath=/dev/null", "switch", "--detach",
                              "--no-recurse-submodules", pinned_sha],
                "LOCAL_CS_DEPLOY_CHECKOUT_DENIED", timeout=120)
    identity()
    clean()
    require(head() == pinned, "LOCAL_CS_OWNER_SOURCE_SHA_DENIED")


def execution_identity(task: dict, approval: dict | None) -> str:
    """Select the Work Order identity; Linux enforces its actual permissions."""
    identity = task.get("execution_identity", "runner")
    require(identity in ("runner", "owner"), "EXECUTION_IDENTITY_DENIED")
    if identity == "runner":
        return identity
    require(type(approval) is dict and
            task.get("execution_path") == "path2-cli" and
            task.get("capability") == "operator-cli" and
            approval.get("work_order_sha256") == task.get("work_order_sha256") and
            approval.get("execution_identity") == identity and
            type(approval.get("pr_number")) is int and
            type(approval.get("pinned_sha")) is str and
            SHA40.fullmatch(approval["pinned_sha"]) is not None and
            type(approval.get("trusted_sha")) is str and
            SHA40.fullmatch(approval["trusted_sha"]) is not None and
            ((approval["pr_number"] == 0 and
              approval["pinned_sha"] == approval["trusted_sha"]) or
             (approval["pr_number"] > 0 and
              approval["pinned_sha"] != approval["trusted_sha"])) and
            approval.get("source_sha") == approval.get("pinned_sha") and
            approval.get("execution_path") == task.get("execution_path"),
            "OWNER_IDENTITY_APPROVAL_DENIED")
    return identity


def verify_trusted_source(approval: dict, paths: tuple[str, ...]) -> None:
    """Reject staged and unstaged changes before loading trusted code."""
    require(subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
        text=True).strip() == approval["trusted_sha"],
        "OWNER_TRUSTED_SOURCE_DENIED")
    for mode in ("--cached", None):
        command = ["git", "-C", str(ROOT), "diff"]
        if mode:
            command.append(mode)
        command += ["--quiet"]
        require(subprocess.run(command, check=False).returncode == 0,
                "OWNER_TRUSTED_SOURCE_DENIED")
    require(all((ROOT / path).is_file() and
                not (ROOT / path).is_symlink() for path in paths),
            "OWNER_TRUSTED_SOURCE_DENIED")


def owner_operator_command(approval, workspace_root, executor, script_name, argv):
    verify_trusted_source(approval, ("scripts/plasma_development_dispatch.py",))
    owner_tree = OWNER_OPERATOR_WORKTREE
    sync_owner_source(LOCAL_CS_OWNER_REPO, owner_tree, approval["pinned_sha"],
                      deploy=True, workspace_root=workspace_root,
                      executor=executor, operator=True,
                      pr_number=approval["pr_number"])
    owner_script = owner_tree / script_name
    require(owner_script.is_file() and not owner_script.is_symlink()
            and owner_script.resolve().is_relative_to(owner_tree),
            "OWNER_OPERATOR_SCRIPT_DENIED")
    is_plasmactl = script_name == "scripts/plasmactl"
    command = ["sudo", "-n", "-u", OWNER_USER, "/usr/bin/env",
               "-i", "HOME=/home/gordon", "PATH=/usr/bin:/bin",
               "PYTHONDONTWRITEBYTECODE=1",
               "/bin/bash" if is_plasmactl else sys.executable,
               str(owner_script), *argv]
    return owner_tree, command


def path3_owner_ppu(task, approval, workspace):
    """One immutable Owner operation before the editable Runner session."""
    op = task["owner_ppu"]
    require(approval["execution_path"] == "path3-codex" and
            approval["execution_identity"] == "runner" and
            approval["work_order_sha256"] == task["work_order_sha256"] and
            os.environ.get("GITHUB_RUN_ATTEMPT") == "1", "PATH3_OWNER_BINDING_DENIED")
    cwd, command = owner_operator_command(
        approval, workspace.resolve(), subprocess.run, "scripts/plasmactl", [])
    if op["action"] == "status":
        return observe_ppu(command, cwd, op, approval)
    before = observe_ppu(command, cwd, {"action": "status"}, approval)
    if not before["verified"]:
        return {"verified": False, "before": before}
    update = observe_ppu(command, cwd, op, approval)
    report = {"verified": False, "before": before, "update": update}
    if not update["verified"]:
        return report
    after = observe_ppu(command, cwd, {"action": "status"}, approval)
    report["after"] = after
    report["verified"] = (after["verified"] and
        after["transaction_id"] == update["transaction_id"] != before["transaction_id"] and
        after["release"] == after["bootstrap_release"] == op["release"] and
        after["observed_at"] > before["observed_at"])
    return report


def observe_ppu(command, cwd, op, approval):
    argv = ["ppu", op["action"], "--ppu", "z2", "--manager-config",
            "/home/gordon/.config/plasma/local-control-station/manager.yaml"]
    result = {"action": op["action"], "identity": OWNER_USER}
    if op["action"] == "update":
        release, digest = op["release"], op["sha256"]
        kit = (f"/storage/projects/plasma/deploy/releases/{release}/pynq-z2/runtime/"
               f"{digest}/plasma-z2-ps-kit-{release}.tar.gz")
        journal = f"/home/gordon/dep1817-path3-{int(approval['comment_id'])}.json"
        if "device_id" in op:
            kit, journal = op["kit"], op["journal"]
            argv += ["--source-sha", op["source_sha"], "--expect-device-id", op["device_id"]]
        argv += ["--kit", kit, "--sha256", digest, "--journal", journal]
        result.update(sha256=digest, journal=journal, release=release)
    result["verified"] = False
    try:
        proc = subprocess.run(command + argv, cwd=cwd, capture_output=True, timeout=1200, check=False)
        result.update(exit_code=proc.returncode, stdout_sha256=hashlib.sha256(proc.stdout).hexdigest(),
                      stderr_sha256=hashlib.sha256(proc.stderr).hexdigest())
        if proc.returncode:
            if op["action"] == "update" and "device_id" in op and proc.stdout:
                failed = json.loads(proc.stdout)
                result.update({key: failed.get(key) for key in
                               ("submission", "transaction_id", "deployment_post_count")})
            return result
        data = json.loads(proc.stdout)
        if op["action"] == "status":
            boot = data["bootstrap"]
            state = boot["operation"]
            result.update(authentication=data["pairing"]["authentication"],
                          operation_state=state["operation_state"], post=state["post"]["result"],
                          release=boot["runtime"]["release_id"],
                          bootstrap_release=boot["bootstrap"]["running_software_release_id"],
                          transaction_id=(boot.get("deployment") or {}).get("transaction_id"),
                          observed_at=state["post"]["observed_at_epoch_s"])
            result["verified"] = (type(result["observed_at"]) in (int, float) and
                                  data["ppu_alias"] == "z2" and result["authentication"] == "PROVEN"
                                  and result["operation_state"] == "IDLE" and result["post"] == "PASS")
            if "device_id" in op:
                pairing = data["pairing"]
                result.update(
                    device_id=boot["identity"].get("device_id"),
                    runtime_archive_sha256=(boot.get("runtime_deployment") or {}).get("artifact_sha256"),
                    kit_sha256=((boot.get("deployment") or {}).get("result") or {}).get("kit_sha256"),
                    fpga_status=next((item for item in state["post"].get("checks", [])
                                      if item.get("check") == "fpga_status"), None))
                result["verified"] &= (result["device_id"] == pairing.get("device_id") ==
                                       op["device_id"] and pairing.get("ppu_class") == "physical")
        else:
            tx = data["transaction_id"]
            record = data["deployment"]
            result.update(transaction_id=tx, submission=data["submission"],
                          operation_state=data["operation_state"], posts=data["deployment_post_count"])
            result["verified"] = bool(tx and tx == record["transaction_id"] and
                data["ppu_alias"] == "z2" and data["artifact"]["sha256"] == digest and
                data["force"] is False and data["submission"] == "SUCCEEDED" and
                data["operation_state"] == "IDLE" and data["deployment_post_count"] == 1 and
                record["state"] == "succeeded" and
                record["result"]["coordinator_receipt"]["coordinator_release_id"] == release)
            if "device_id" in op:
                kit_result = record["result"]
                result.update(fpga_update=kit_result.get("fpga_update"),
                              installed_kit_sha256=kit_result.get("kit_sha256"))
                result["verified"] &= (kit_result.get("operation") == "deploy" and
                                       result["fpga_update"] is False and
                                       result["installed_kit_sha256"] == digest)
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError, AttributeError):
        result["error"] = "UNVERIFIED_RECONCILE_ONLY"
    return result


def run_task(task: dict, *, workspace: Path = ROOT,
             executor=subprocess.run, evidence_dir: Path | None = None,
             approval: dict | None = None, sandbox: bool = False) -> dict:
    if task.get("capability") == "vivado-host-build":
        require(type(approval) is dict and
                approval.get("execution_capability") == "vivado-host-build" and
                approval.get("execution_path") == "path2-cli" and
                approval.get("task_id") == DYNAMIC_TASKS["path2-cli"] and
                type(approval.get("pinned_sha")) is str and
                SHA40.fullmatch(approval["pinned_sha"]) is not None and
                type(approval.get("trusted_sha")) is str and
                SHA40.fullmatch(approval["trusted_sha"]) is not None and
                ((approval.get("pr_number") == 0 and
                  approval["pinned_sha"] == approval["trusted_sha"]) or
                 (type(approval.get("pr_number")) is int and
                  approval["pr_number"] > 0 and
                  approval["pinned_sha"] != approval["trusted_sha"])),
                "HOST_BUILD_APPROVAL_REQUIRED")
        if approval["task_id"] == DYNAMIC_TASKS["path2-cli"]:
            # Project the authenticated Work Order to the host build engine.
            require(type(task) is dict and
                    set(task) >= {"execution_path", "capability", "objective",
                                  "acceptance", "work_order_sha256",
                                  "work_order_scope", "project", "toolchain",
                                  "board_repo_sha"} and
                    set(task) <= {"execution_path", "capability", "objective",
                                  "acceptance", "work_order_sha256",
                                  "work_order_scope", "project", "toolchain",
                                  "board_repo_sha", "monitor_summary"} and
                    task["execution_path"] == "path2-cli" and
                    task["capability"] == "vivado-host-build" and
                    task["work_order_scope"] == "host-only" and
                    type(task["project"]) is str and
                    re.fullmatch(r"pl/projects/[a-z0-9-]{3,70}",
                                 task["project"]) is not None and
                    task["toolchain"] == "2026.1" and
                    type(task["board_repo_sha"]) is str and
                    SHA40.fullmatch(task["board_repo_sha"]) is not None and
                    type(task["work_order_sha256"]) is str and
                    SHA256.fullmatch(task["work_order_sha256"]) is not None and
                    approval.get("work_order_sha256") ==
                    task["work_order_sha256"] and
                    approval.get("authorized_stage") is None and
                    approval.get("auto_download_after_build_success") is False and
                    approval.get("auto_test_after_download_success") is False,
                    "HOST_BUILD_DYNAMIC_WORK_ORDER_DENIED")
            task = {key: task[key] for key in (
                "execution_path", "capability", "project", "toolchain",
                "board_repo_sha")}
        build = reviewed_host_build_driver(workspace=workspace,
                                           approval=approval)
        return build.run(task, workspace=workspace, approval=approval,
                         evidence_dir=evidence_dir, executor=executor)
    if task.get("capability") == "z2-root-operation":
        # Legacy fixed operations are no longer a Dispatcher capability.
        # Preserve separately installed root recovery code; no implicit route.
        raise Denied("RETIRED_PATH2_ROOT_OPERATION")
    if task.get("capability") == "operator-cli":
        # This is an approved, source-pinned SWPC user-space process, NOT a
        # privileged Root Entry or an assertion of actual DUT/LA/FPGA success.
        require(type(approval) is dict and type(task) is dict and
                task.get("execution_path") == "path2-cli" and
                task.get("work_order_scope") ==
                    ("host-only" if task.get("script") ==
                     "scripts/plasma_trusted_z2_ci_artifact.py" else
                     "guarded-hardware") and
                task.get("verification") == "exit-code" and
                type(task.get("argv")) is list and
                len(task["argv"]) <= 32 and all(
                    type(a) is str and len(a) <= 2048 and
                    not any(ord(c) < 32 or ord(c) == 127 for c in a)
                    for a in task["argv"]) and
                type(task.get("script")) is str and
                (task["script"] == "scripts/plasmactl" or re.fullmatch(
                    r"(?:scripts|pl|software)/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.py",
                    task["script"]) is not None) and
                type(task.get("work_order_sha256")) is str and
                SHA256.fullmatch(task["work_order_sha256"]) is not None and
                approval.get("task_id") == DYNAMIC_TASKS["path2-cli"] and
                approval.get("execution_path") == "path2-cli" and
                approval.get("execution_capability") == "operator-cli" and
                approval.get("work_order_sha256") == task["work_order_sha256"] and
                approval.get("pinned_sha") is not None and
                approval.get("source_sha") == approval.get("pinned_sha") and
                type(approval.get("trusted_sha")) is str and
                SHA40.fullmatch(approval["trusted_sha"]) is not None and
                type(approval.get("pinned_sha")) is str and
                SHA40.fullmatch(approval["pinned_sha"]) is not None and
                type(approval.get("pr_number")) is int and
                ((approval["pr_number"] == 0 and
                  approval["pinned_sha"] == approval["trusted_sha"]) or
                 (approval["pr_number"] > 0 and
                  approval["pinned_sha"] != approval["trusted_sha"])) and
                approval.get("auto_download_after_build_success") is False and
                approval.get("auto_test_after_download_success") is False,
                "OPERATOR_CLI_APPROVAL_DENIED")
    if task.get("capability") == "z2-cpu-only":
        require(type(approval) is dict and
                approval.get("task_id") == "hil-a2-cpu-only" and
                approval.get("pr_number") == 0 and
                approval.get("pinned_sha") == approval.get("trusted_sha") and
                approval.get("claim_ref") ==
                    os.environ.get("PLASMA_HIL_A2_CLAIM_REF") and
                approval.get("work_order_sha256") ==
                    os.environ.get("PLASMA_HIL_A2_WORK_ORDER_SHA256"),
                "A2_TRUSTED_CLAIM_REQUIRED")
        import plasma_hil_a2_cpu_only as a2
        work_order = parse_json(ROOT / task["work_order"])
        artifact_dir = Path(os.environ.get("PLASMA_HIL_A2_ARTIFACT_DIR", "/nonexistent"))
        return a2.run_once(work_order, artifact_dir, approval=approval)
    # Resolve before switching cwd: otherwise a relative candidate workspace
    # doubles the prefix (candidate/candidate/scripts/...).
    workspace_root = workspace.resolve()
    requested_script = workspace / task["script"]
    script = requested_script.resolve()
    require(script.is_relative_to(workspace_root) and
            requested_script.is_file() and not requested_script.is_symlink(),
            "SCRIPT_NOT_FOUND")
    if (task.get("capability") == "operator-cli" and
            task["script"] == "scripts/plasma_trusted_z2_ci_artifact.py"):
        require(not sandbox and approval["pr_number"] == 0 and
                execution_identity(task, approval) == "owner",
                "OWNER_IDENTITY_OPERATION_DENIED")
        verify_trusted_source(approval, (
            "scripts/plasma_development_dispatch.py",
            "scripts/plasma_trusted_z2_ci_artifact.py",
            "tools/engineering/runtime/plasma_trusted_z2_ci_artifact.py",
            "ps/bootstrap/ppu-bootstrap-kit.py",
            "software/python/tests/z2_kit_clean_install.py"))
        import plasma_trusted_z2_ci_artifact as artifact
        try:
            return artifact.accept_verified_kit(
                receipt_path=Path(os.environ.get(
                    "PLASMA_Z2_KIT_VERIFIED_RECEIPT", "/nonexistent")),
                receipt_sha=os.environ.get(
                    "PLASMA_Z2_KIT_VERIFIED_RECEIPT_SHA256", ""),
                source_sha=task["artifact_source"]["source_sha"],
                run_id=task["artifact_source"]["run_id"],
                fixture_root=ROOT,
                evidence_path=Path(os.environ["PLASMA_Z2_DOCKER_EVIDENCE"])
                    if "PLASMA_Z2_DOCKER_EVIDENCE" in os.environ else None,
                owner_prefix=["sudo", "-n", "-u", OWNER_USER,
                              "/usr/bin/env", "-i", "HOME=/home/gordon",
                              "PATH=/usr/bin:/bin"],
                executor=executor)
        except artifact.ArtifactDenied as exc:
            raise Denied(str(exc)) from None
    command_cwd = workspace_root
    if task.get("capability") == "operator-cli":
        # The authenticated Work Order selects identity; operation admission
        # remains with the CLI and OS, not a second Dispatcher allowlist.
        require(not sandbox, "OPERATOR_CLI_SANDBOX_DENIED")
        argv = task["argv"]
        is_plasmactl = task["script"] == "scripts/plasmactl"
        if is_plasmactl and len(argv) >= 2 and argv[1] == "local-control-station":
            # The existing SWPC Control Station belongs to gordon, not the
            # plasma-codex Runner. Reuse only the installed non-root sudo
            # delegation, the owner's user bus and the fixed clean deployment
            # worktree of authenticated main. Never execute a PR candidate or
            # the Runner's private checkout as gordon; neither arbitrary scripts
            # nor general CLI commands inherit this identity.
            require(argv[0] in ("status", "verify", "deploy", "logs", "restart"),
                    "LOCAL_CS_OWNER_OPERATION_DENIED")
            if "--dev-fresh-state" in argv[2:]:
                # Exact authenticated argv is the explicit opt-in. Never retry
                # an ordinary deploy as a state-replacing operation.
                require(argv == ["deploy", "local-control-station", "--dev-fresh-state"],
                        "LOCAL_CS_OWNER_OPERATION_DENIED")
            require(approval["pr_number"] == 0 and
                    execution_identity(task, approval) == "owner",
                    "LOCAL_CS_OWNER_MAIN_ONLY")
            owner_repo = LOCAL_CS_DEPLOY_WORKTREE
            sync_owner_source(LOCAL_CS_OWNER_REPO, owner_repo, approval["pinned_sha"],
                              deploy=argv[0] == "deploy",
                              workspace_root=workspace_root, executor=executor)
            command = ["sudo", "-n", "-u", OWNER_USER,
                       "HOME=/home/gordon", "XDG_RUNTIME_DIR=/run/user/1000",
                       "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus",
                       "/bin/bash", str(owner_repo / "scripts/plasmactl"), *argv]
        elif execution_identity(task, approval) == "owner":
            # Never run the inaccessible Runner checkout as Owner. Prepare
            # the exact source in the existing owner-managed worktree domain.
            command_cwd, command = owner_operator_command(
                approval, workspace_root, executor, task["script"], argv)
        else:
            command = ["/bin/bash" if is_plasmactl else sys.executable, str(script), *argv]
    else:
        command = [sys.executable, str(script), *task["argv"]]
    if sandbox:
        # Fail closed on SWPC if the OS-level CPU-only namespace sandbox
        # is missing/unavailable. Never execute untrusted candidate Python
        # with the host's original device or network privileges.
        wrapper = shutil.which("bwrap")
        require(wrapper is not None and Path(wrapper).is_file(),
                "CPU_ONLY_SANDBOX_UNAVAILABLE")
        executable = Path(sys.executable).resolve()
        require(executable.is_relative_to(Path("/usr")) or
                executable.is_relative_to(Path("/bin")),
                "CPU_ONLY_PYTHON_OUTSIDE_RO_BIND")
        binds = []
        for system_dir in ("/usr", "/bin", "/lib", "/lib64"):
            if Path(system_dir).exists():
                binds.extend(["--ro-bind", system_dir, system_dir])
        command = [
            wrapper, "--die-with-parent", "--new-session", "--unshare-all",
            "--clearenv", *binds,
            "--ro-bind", str(workspace_root), "/work",
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
            "--setenv", "HOME", "/tmp",
            "--setenv", "PATH", "/usr/bin:/bin",
            "--setenv", "PYTHONNOUSERSITE", "1",
            "--chdir", "/work", "--",
            sys.executable, "-I", "-S",
            str(Path("/work") / task["script"]), *task["argv"],
        ]
    timeout_seconds = task.get("timeout_seconds", 40)
    require(type(timeout_seconds) is int and
            1 <= timeout_seconds <= (1800 if task.get("capability") == "operator-cli"
                                     else 180), "PATH2_TIMEOUT_DENIED")
    mode = task.get("verification", "sha256-only")
    require(mode in ("sha256-only", "stdout-sha256", "exit-code"),
            "TASK_VERIFICATION_DENIED")
    proc = executor(
        command, cwd=command_cwd, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, timeout=timeout_seconds, check=False,
    )
    require(len(proc.stdout) <= 65536 and len(proc.stderr) <= 65536,
            "OUTPUT_EXCEEDS_LIMIT")
    if evidence_dir is not None:
        require(evidence_dir.is_dir(), "EVIDENCE_DIR_DENIED")
        (evidence_dir / "plasma-path2-stdout.txt").write_bytes(proc.stdout)
        (evidence_dir / "plasma-path2-stderr.txt").write_bytes(proc.stderr)
        # Keep the actual process status even when CLI validation fails.
        # This is a small supplement to existing stdout/stderr evidence.
        (evidence_dir / "plasma-path2-process.json").write_text(
            json.dumps({
                "exit_code": proc.returncode,
                "stdout_sha256": hashlib.sha256(proc.stdout).hexdigest(),
                "stderr_sha256": hashlib.sha256(proc.stderr).hexdigest(),
                "verification": mode,
                "execution_identity": (
                    execution_identity(task, approval)
                    if task.get("capability") == "operator-cli" else "runner"),
                "execution_classification": (
                    "NOT_RUN_RESOURCE_UNAVAILABLE"
                    if task.get("capability") == "operator-cli" and proc.returncode == 69
                    else "NOT_RUN_PERMISSION_DENIED"
                    if task.get("capability") == "operator-cli" and proc.returncode == 77
                    else "EXIT_ZERO" if proc.returncode == 0
                    else "COMMAND_FAILED"),
            }, sort_keys=True) + "\n", encoding="utf-8")
    digest = hashlib.sha256(proc.stdout).hexdigest()
    try:
        lines = proc.stdout.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        raise Denied("OUTPUT_NOT_UTF8") from None
    # Reviewed operator scripts may explicitly use standard sysexits codes:
    # EX_UNAVAILABLE=69 (missing authorized resource or enrollment),
    # EX_NOPERM=77 (real OS/credential permission denial).
    # A classified NOT_RUN remains a FAILED job, never an implicit PASS.
    if task.get("capability") == "operator-cli":
        if proc.returncode == 69:
            raise Denied("OPERATOR_CLI_NOT_RUN_RESOURCE_UNAVAILABLE")
        if proc.returncode == 77:
            raise Denied("OPERATOR_CLI_NOT_RUN_PERMISSION_DENIED")
    require(proc.returncode == 0, "COMMAND_FAILED")
    if mode != "exit-code":
        require(digest == task["expected_stdout_sha256"],
                "OUTPUT_SHA256_MISMATCH")
    return {
        "status": ("OPERATOR_CLI_EXIT_ZERO_EVIDENCE_REVIEW_REQUIRED"
                   if task.get("capability") == "operator-cli" else "PASS"),
        "physical_hil": ("NOT_VERIFIED" if task.get("capability") == "operator-cli"
                         else "NOT_APPLICABLE"),
        "execution_path": "path2-cli",
        "execution_identity": (
            execution_identity(task, approval)
            if task.get("capability") == "operator-cli" else "runner"),
        "runner": os.environ.get("RUNNER_NAME", "offline-stub"),
        "exit_code": proc.returncode,
        "verification": mode,
        "rows": max(0, len(lines) - 1),
        "stdout_bytes": len(proc.stdout),
        "stdout_sha256": digest,
        "first_row": lines[1] if len(lines) > 1 else "",
        "last_row": lines[-1] if lines else "",
    }


def worker_admission(req: dict, args, registry: object,
                     event: object = None) -> dict:
    """One worker-side admission receipt, independent of hosted authorization.

    The GitHub-hosted job authorizes the owner and pins main/candidate SHA;
    this function independently checks the event identity, runner account,
    registry bytes, route and task capability on the SWPC boundary.
    The receipt is NOT a hardware privilege or a third human approval.
    """
    # Runner labels describe scheduling; the effective privilege is the boundary.
    require(os.geteuid() != 0, "SWPC_RUNNER_DENIED")
    require(args.trusted_sha == req["trusted_sha"]
            and args.pinned_sha == req["source_sha"]
            and args.pr_number == req["pr_number"],
            "AUTHORIZED_SOURCE_MISMATCH")
    require(type(args.registry_sha256) is str
            and SHA256.fullmatch(args.registry_sha256) is not None
            and hashlib.sha256(args.registry.read_bytes()).hexdigest()
                == args.registry_sha256,
            "AUTHORIZED_REGISTRY_MISMATCH")
    require(args.workspace.is_dir()
            and args.workspace.resolve() != ROOT.resolve(), "WORKSPACE_DENIED")
    task = task_for_request(registry, req, event)
    require(task.get("capability") != "workflow-dispatch", "HOSTED_WORKFLOW_SWPC_DENIED")
    if req["task_id"] in DYNAMIC_TASKS.values():
        require(args.work_order_sha256 == req["work_order_sha256"],
                "WORK_ORDER_WORKER_BINDING_DENIED")
    capability = (
        "z2-cpu-only" if req["task_id"] == "hil-a2-cpu-only"
        else task.get("capability", "cpu-only")
             if task["execution_path"] == "path2-cli"
        else "codex-workspace"
    )
    require(args.execution_capability in (None, capability),
            "CAPABILITY_ROUTE_MISMATCH")
    require(task["execution_path"] == (
        "path3-codex" if args.action == "execute-codex" else "path2-cli"
    ), "WRONG_EXECUTION_PATH")
    return {
        "status": "WORKER_SOURCE_ADMITTED",
        "trusted_sha": args.trusted_sha,
        "pinned_sha": args.pinned_sha,
        "registry_sha256": args.registry_sha256,
        "execution_path": task["execution_path"],
        "execution_capability": capability,
        "task_id": req["task_id"],
    }


class LiveMonitorUnavailable(OSError):
    """Pre-execution monitor setup error; no Codex process has started."""


def codex_requested_model_settings(command: list[str]) -> dict:
    """Report only explicit CLI requests; do not guess Codex's effective model.

    The documented codex exec --json thread/turn events do not include
    effective Model/Reasoning Effort. In particular, extra JSONL keys,
    host config files and current SWPC defaults are NOT runtime evidence.
    'runtime_observed' is reserved for a future verified upstream contract.
    Do not store argv, environment or other -c values in the receipt.
    """
    candidates = {"model": [], "reasoning_effort": []}
    index = 0
    while index < len(command):
        arg = command[index]
        if arg == "--":
            break
        if arg in ("--model", "-m", "-c", "--config"):
            item = command[index + 1] if index + 1 < len(command) else ""
            index += 2
            if arg in ("--model", "-m"):
                candidates["model"].append(item)
                continue
        elif type(arg) is str and arg.startswith("--model="):
            candidates["model"].append(arg.partition("=")[2])
            index += 1
            continue
        elif type(arg) is str and arg.startswith("--config="):
            item = arg.partition("=")[2]
            index += 1
        else:
            index += 1
            continue
        if type(item) is not str or "=" not in item:
            continue
        name, value = item.split("=", 1)
        name = name.strip()
        if name not in ("model", "model_reasoning_effort"):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        candidates["model" if name == "model" else "reasoning_effort"].append(value)

    def evidence(key: str) -> dict:
        vals = candidates[key]
        valid = (bool(vals) and all(type(v) is str and
                 re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", v) for v in vals)
                 and len(set(vals)) == 1)
        if key == "reasoning_effort":
            valid = valid and vals[0] in (
                "minimal", "low", "medium", "high", "xhigh", "none")
        return {"value": vals[0] if valid else None,
                "source": "cli_requested" if valid else "NOT_AVAILABLE"}

    return {"schema_version": 1,
            "model": evidence("model"),
            "reasoning_effort": evidence("reasoning_effort")}


class CodexUsageCollector:
    """Read Codex JSONL, retaining only audited usage and event names.

    Other JSON events may contain commands, source code, prompts or secrets.
    Neither raw JSONL nor unstructured stderr is persisted or monitored.
    """

    MAX_LINE = 262144
    EVENTS = frozenset({
        "thread.started", "turn.started", "turn.completed", "turn.failed",
        "item.started", "item.updated", "item.completed", "error",
    })
    MAX_TOKENS = 2**63 - 1
    # Only fixed Codex item categories may reach the operator pane.
    # Never log freeform command, text, path, prompt or other item properties.
    MONITOR_ITEM_TYPES = frozenset({
        "command_execution", "agent_message", "reasoning", "file_change",
        "mcp_tool_call", "web_search", "collab_tool_call",
    })

    def __init__(self, *, monitor_only: bool = False,
                 workspace: Path | None = None):
        self.monitor_only = monitor_only
        self.activity = (engineering_activity.Path3Activity(workspace)
                         if monitor_only and workspace is not None else None)
        self.pending = bytearray()
        self.dropping = False
        self.session_id = None
        self.totals = {"input_tokens": 0, "cached_input_tokens": 0,
                       "output_tokens": 0}
        self.turns = 0
        self.invalid = False
        # Metadata-only observations; commands, stdout and model text excluded.
        self.items_started = 0
        self.items_completed = 0
        self.commands_started = 0
        self.commands_failed = 0
        self.tool_items_started = 0
        self.budget_reason = None

    def _line(self, raw: bytes) -> bytes:
        try:
            event = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return b"[codex unstructured output omitted]\n"
        if type(event) is not dict:
            return b"[codex unrecognized event]\n"
        kind = event.get("type")
        item = event.get("item")
        category = item.get("type") if type(item) is dict else None
        if kind == "item.started":
            self.items_started += 1
            if category == "command_execution":
                self.commands_started += 1
            if category in ("command_execution", "mcp_tool_call",
                            "web_search", "collab_tool_call"):
                self.tool_items_started += 1
        elif kind == "item.completed":
            self.items_completed += 1
            if category == "command_execution":
                code = item.get("exit_code")
                if type(code) is int and code != 0:
                    self.commands_failed += 1
        if kind == "thread.started":
            thread_id = event.get("thread_id")
            try:
                parsed = str(uuid.UUID(thread_id)) if type(thread_id) is str else None
            except ValueError:
                parsed = None
            if parsed is None or (self.session_id and self.session_id != parsed):
                self.invalid = True
            else:
                self.session_id = parsed
        elif kind == "turn.completed":
            usage = event.get("usage")
            keys = tuple(self.totals)
            if (type(usage) is not dict or any(
                    type(usage.get(key)) is not int or
                    not 0 <= usage[key] <= self.MAX_TOKENS for key in keys)
                    or (type(usage) is dict and
                        type(usage.get("cached_input_tokens")) is int and
                        type(usage.get("input_tokens")) is int and
                        usage["cached_input_tokens"] > usage["input_tokens"])):
                self.invalid = True
            else:
                for key in keys:
                    self.totals[key] += usage[key]
                    if self.totals[key] > self.MAX_TOKENS:
                        self.invalid = True
                self.turns += 1
        label = kind if type(kind) is str and kind in self.EVENTS else "unrecognized event"
        if self.monitor_only and kind in ("item.started", "item.updated", "item.completed"):
            if self.activity is not None:
                return self.activity.project(event)
            item = event.get("item")
            category = item.get("type") if type(item) is dict else None
            if type(category) is str and category in self.MONITOR_ITEM_TYPES:
                label = category + "." + kind.split(".", 1)[1]
        return f"[codex {label}]\n".encode("ascii")

    def feed(self, data: bytes) -> bytes:
        safe = bytearray()
        parts = data.split(b"\n")
        for index, part in enumerate(parts):
            if not self.dropping:
                if len(self.pending) + len(part) > self.MAX_LINE:
                    self.pending.clear()
                    self.dropping = True
                else:
                    self.pending.extend(part)
            if index < len(parts) - 1:
                if self.dropping:
                    safe.extend(b"[codex oversized event omitted]\n")
                else:
                    safe.extend(self._line(bytes(self.pending)))
                self.pending.clear()
                self.dropping = False
        return bytes(safe)

    def finish(self) -> bytes:
        if self.dropping:
            self.dropping = False
            self.pending.clear()
            return b"[codex oversized event omitted]\n"
        if not self.pending:
            return b""
        result = self._line(bytes(self.pending))
        self.pending.clear()
        return result

    def activity_counts(self) -> dict:
        """Counters only: no stdout, commands, prompts or private paths."""
        return {
            "schema_version": 1,
            "source": "codex_exec_jsonl",
            "turns_completed": self.turns,
            "items_started": self.items_started,
            "items_completed": self.items_completed,
            "tool_items_started": self.tool_items_started,
            "commands_started": self.commands_started,
            "commands_failed": self.commands_failed,
            "model_request_count": None,
            "model_request_count_status": "NOT_AVAILABLE",
        }

    def snapshot(self) -> dict:
        complete = self.turns > 0 and not self.invalid
        return {
            "schema_version": 1,
            "source": "codex_exec_jsonl",
            "status": "invalid" if self.invalid else
                      "reported" if complete else "unavailable",
            "session_id": self.session_id,
            "input_tokens": self.totals["input_tokens"] if complete else None,
            "cached_input_tokens": (self.totals["cached_input_tokens"]
                                    if complete else None),
            "output_tokens": self.totals["output_tokens"] if complete else None,
        }


def _codex_owner_git_env(parent: dict[str, str]) -> dict[str, str]:
    """Trust only the canonical owner checkout for this Codex process tree.

    Do not modify os.environ, Git configuration files or shell-policy filters.
    Keep existing command-scope settings, including their order.
    """
    child = dict(parent)
    raw = child.get("GIT_CONFIG_COUNT", "0")
    # Bound the count by the number of possible pairs, not an arbitrary cap.
    require(raw.isascii() and raw.isdecimal(),
            "CODEX_GIT_CONFIG_COUNT_INVALID")
    try:
        count = int(raw)
    except ValueError:
        raise Denied("CODEX_GIT_CONFIG_COUNT_INVALID") from None
    require(count <= len(child) // 2, "CODEX_GIT_CONFIG_PAIRS_INVALID")
    for i in range(count):
        require(bool(child.get(f"GIT_CONFIG_KEY_{i}")) and
                f"GIT_CONFIG_VALUE_{i}" in child,
                "CODEX_GIT_CONFIG_PAIRS_INVALID")
    child[f"GIT_CONFIG_KEY_{count}"] = "safe.directory"
    child[f"GIT_CONFIG_VALUE_{count}"] = str(LOCAL_CS_OWNER_REPO)
    child["GIT_CONFIG_COUNT"] = str(count + 1)
    return child


def _run_codex_with_live_log(command: list[str], prompt: bytes, cwd: Path,
                             evidence: Path, live_log: str,
                             usage: CodexUsageCollector | None = None,
                             max_seconds: int | None = None,
                             max_tool_items: int | None = None,
                             env: dict[str, str] | None = None) -> int:
    """Stream existing type-only evidence and projected safe Monitor events.

    Only a trusted main worker supplies the fixed monitor path. Loss of the
    secondary monitor sink must never discard local engineering evidence.
    """
    try:
        live_fd = os.open(live_log, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
    except OSError as exc:
        raise LiveMonitorUnavailable("MONITOR_LOG_UNAVAILABLE") from exc
    try:
        info = os.fstat(live_fd)
        if (info.st_uid != os.geteuid() or
                (info.st_mode & 0o170000) != 0o100000):
            raise LiveMonitorUnavailable("MONITOR_LOG_OWNERSHIP_DENIED")
        usage = usage if usage is not None else CodexUsageCollector()
        monitor_events = CodexUsageCollector(monitor_only=True, workspace=cwd)
        with evidence.open("wb") as trace:
            trace.write(b"=== Codex JSONL event types (sensitive fields omitted) ===\n")
            with subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, env=env,
                                  start_new_session=max_seconds is not None) as worker:
                assert worker.stdin is not None and worker.stdout is not None
                try:
                    worker.stdin.write(prompt)
                except BrokenPipeError:
                    pass
                finally:
                    worker.stdin.close()
                deadline = (time.monotonic() + max_seconds
                            if max_seconds is not None else None)
                while True:
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            usage.budget_reason = "WALL_TIMEOUT"
                            try:
                                os.killpg(worker.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                            break
                        readable, _, _ = select.select(
                            [worker.stdout], [], [], min(remaining, 0.5))
                        if not readable:
                            continue
                    chunk = worker.stdout.read1(16384)
                    if not chunk:
                        break
                    safe = usage.feed(chunk)
                    monitor_safe = monitor_events.feed(chunk)
                    trace.write(safe)
                    trace.flush()
                    if (max_tool_items is not None and
                            usage.tool_items_started > max_tool_items):
                        usage.budget_reason = "TOOL_ITEMS_LIMIT"
                        try:
                            os.killpg(worker.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        break
                    if live_fd >= 0 and monitor_safe:
                        try:
                            pending = memoryview(monitor_safe)
                            while pending:
                                pending = pending[os.write(live_fd, pending):]
                        except OSError:
                            os.close(live_fd)
                            live_fd = -1
                tail = usage.finish()
                monitor_tail = monitor_events.finish()
                trace.write(tail)
                if live_fd >= 0 and monitor_tail:
                    try:
                        pending = memoryview(monitor_tail)
                        while pending:
                            pending = pending[os.write(live_fd, pending):]
                    except OSError:
                        os.close(live_fd)
                        live_fd = -1
                return worker.wait()
    finally:
        if live_fd >= 0:
            os.close(live_fd)


def run_codex_task(task: dict, *, workspace: Path = ROOT,
                   executor=subprocess.run,
                   task_id: str | None = None) -> dict:
    """Run the owner-authorized Development Mode engineer with real evidence.

    Path 3 may edit candidate engineering sources, Tcl, RTL and documents,
    and invoke approved Vivado builds on the SWPC host. This function does not
    grant physical device access. The fixed PR SHA remains the INPUT identity;
    the candidate Git diff and evidence are captured before review/commit.
    """
    require(execution_identity(task, None) == "runner",
            "CODEX_OWNER_IDENTITY_DENIED")
    # Only the authenticated dynamic Path 3 Owner Work Order can request
    # a single non-sandboxed Codex invocation. Worker admission revalidates
    # the owner event, SHA-pinned candidate and full Work Order digest.
    non_sandbox = task.get("codex_execution") is not None
    quick = task.get("codex_profile") is not None
    if quick:
        require(task.get("codex_profile") == QUICK_PROFILE and
                task_id == DYNAMIC_TASKS["path3-codex"] and
                task.get("execution_path") == "path3-codex" and
                task.get("capability") == "codex-workspace" and
                task.get("work_order_scope") == "host-only" and
                type(task.get("work_order_sha256")) is str and
                SHA256.fullmatch(task["work_order_sha256"]) is not None and
                not non_sandbox,
                "CODEX_QUICK_ADMISSION_DENIED")
    if non_sandbox:
        require(task_id == DYNAMIC_TASKS["path3-codex"] and
                task.get("execution_path") == "path3-codex" and
                task.get("capability") == "codex-workspace" and
                task["codex_execution"] == "guarded-hardware-no-sandbox" and
                type(task.get("work_order_sha256")) is str and
                SHA256.fullmatch(task["work_order_sha256"]) is not None,
                "CODEX_NON_SANDBOX_ADMISSION_DENIED")
    root = workspace.resolve(strict=True)
    evidence = root / ".plasma-path3-evidence"
    require(not evidence.exists() and not evidence.is_symlink(),
            "CODEX_EVIDENCE_PATH_ALREADY_EXISTS")
    evidence.mkdir(mode=0o700)
    report = evidence / "engineering-report.md"
    codex_log = evidence / "codex.log"
    output_path = task.get("output_path")
    source = root / output_path if output_path else None
    output = (source.with_suffix(
        ".txt" if task.get("output_format") == "text" else ".csv"
    ) if source is not None else None)
    test_log = source.with_suffix(".test.log") if source is not None else None
    # Path 3 is a handoff, not a plan for the model's individual steps.
    prompt = (
        ("PLASMA owner-authorized Path 3 quick host-only observation. "
         "Follow the mandatory constraints in AGENTS.md; do not expand "
         "the task or explore unrelated repository contents. Run only the "
         "requested observation and report the exit code and result.\n"
         if quick else
         "PLASMA Path 3 engineering assignment. Follow the repository AGENTS.md "
         "and the owner-approved Gate 1 Work Order at its pinned source SHA. "
         "Choose the implementation, tools, tests, and in-scope engineering "
         "sequence autonomously. Report observed results and remaining blockers "
         "accurately, including NOT_RUN when appropriate.\n")
        + "Goal:\n" + task["objective"] + "\n"
    )
    if task_id == DYNAMIC_TASKS["path3-codex"]:
        prompt += (
            "Owner Work Order SHA256: " + task["work_order_sha256"] + "\n"
            "Acceptance criteria:\n" + task["acceptance"] + "\n"
        )
    if quick:
        # Instructions guide the agent; the wrapper independently enforces
        # wall-clock/tool-item limits (not a live token budget).
        prompt += (
            "QUICK OBSERVATION: Host-only, no hardware, network, broad "
            "repository search, source edits, builds or repeated testing. "
            "Run the exact bounded observation once; report exit code and "
            "sanitized result. Do not expand scope.\n"
        )
    # Pin ordinary Path 3 inside a sandbox even if operator defaults change.
    # Only the Owner-bound hardware Work Order can request unsandboxed Codex
    # for this single child invocation; Root Guard and OS locks still apply.
    command = ["codex", "exec", "--json", "--sandbox", "workspace-write", "-"]
    if quick:
        # A bounded observation should not inherit potentially high effort.
        command = ["codex", "-c", "model_reasoning_effort=low",
                   "exec", "--json", "--sandbox", "workspace-write", "-"]
    if non_sandbox:
        command = ["codex", "exec", "--json",
                   "--sandbox", "danger-full-access", "-"]
    # Ordinary Path 3 only. Do not broaden the explicitly authorized
    # unsandboxed hardware invocation or any Path 2/parent process.
    child_env = (None if non_sandbox else _codex_owner_git_env(dict(os.environ)))
    usage = CodexUsageCollector()
    started_at = time.monotonic()
    # GitHub Actions job timeout is the operational limit; a fixed 480-second
    # Python timer would terminate normal Vivado implementation.
    # One autonomous Codex invocation owns scoped FIX -> RETEST iterations.
    # Do not launch extra SWPC jobs or grant new hardware permissions to retry.
    live_log = os.environ.get("PLASMA_ENGINEERING_MONITOR_LIVE_LOG")
    live_allowed = (
        executor is subprocess.run and
        live_log == "/run/plasma-codex/engineering-monitor/path3.log" and
        os.environ.get("RUNNER_NAME") == EXPECTED_RUNNER and
        os.environ.get("RUNNER_ENVIRONMENT") == "self-hosted"
    )
    if live_allowed:
        try:
            returncode = _run_codex_with_live_log(
                command, prompt.encode("utf-8"), root, codex_log, live_log,
                usage=usage,
                max_seconds=QUICK_MAX_SECONDS if quick else None,
                max_tool_items=QUICK_MAX_TOOL_ITEMS if quick else None,
                env=child_env)
            proc = subprocess.CompletedProcess(command, returncode, b"", b"")
        except LiveMonitorUnavailable:
            if quick:
                # No streaming observation => cannot enforce tool-item budget.
                raise Denied("QUICK_MONITOR_REQUIRED") from None
            # Only pre-execution setup can fall back. Never re-run a Codex
            # command after any part of its real execution has begun.
            # Monitor unavailable: preserve the original real execution path,
            # rather than blocking an authorized engineering task.
            proc = executor(
                command, input=prompt.encode("utf-8"), cwd=root,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=QUICK_MAX_SECONDS if quick else None,
                env=child_env, check=False,
            )
            codex_log.write_bytes(
                b"=== Codex JSONL event types (sensitive fields omitted) ===\n" +
                usage.feed(proc.stdout) + usage.finish() +
                (b"[codex stderr omitted]\n" if proc.stderr else b""))
    else:
        if quick and executor is subprocess.run:
            raise Denied("QUICK_MONITOR_REQUIRED")
        proc = executor(
            command, input=prompt.encode("utf-8"), cwd=root,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=QUICK_MAX_SECONDS if quick else None,
            env=child_env, check=False,
        )
        codex_log.write_bytes(
            b"=== Codex JSONL event types (sensitive fields omitted) ===\n" +
            usage.feed(proc.stdout) + usage.finish() +
            (b"[codex stderr omitted]\n" if proc.stderr else b""))
    def digest(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()
    usage_path = evidence / "codex-token-usage.json"
    usage_snapshot = usage.snapshot()
    metrics = usage.activity_counts()
    metrics.update({
        "elapsed_ms": max(0, int((time.monotonic() - started_at) * 1000)),
        "execution_profile": QUICK_PROFILE if quick else "engineering",
        "wall_seconds_limit": QUICK_MAX_SECONDS if quick else None,
        "tool_items_limit": QUICK_MAX_TOOL_ITEMS if quick else None,
        "input_tokens_soft_limit": QUICK_INPUT_TOKEN_BUDGET if quick else None,
    })
    # The input-token threshold is reported only after turn.completed.
    # It is a cost observation, never a runtime failure or functional verdict.
    if not quick:
        cost_budget_status = "NOT_APPLICABLE"
    elif usage_snapshot["status"] != "reported":
        cost_budget_status = "NOT_AVAILABLE"
    elif usage_snapshot["input_tokens"] > QUICK_INPUT_TOKEN_BUDGET:
        cost_budget_status = "EXCEEDED"
    else:
        cost_budget_status = "WITHIN_LIMIT"
    metrics["cost_budget_status"] = cost_budget_status
    metrics["cost_budget_alert"] = (
        "INPUT_BUDGET_POST_TURN" if cost_budget_status == "EXCEEDED" else None)
    # Only hard wall-clock or tool-item limits may stop a running Quick job.
    metrics["budget_reason"] = usage.budget_reason
    if usage_snapshot["status"] == "reported":
        metrics["non_cached_input_tokens"] = (
            usage_snapshot["input_tokens"] - usage_snapshot["cached_input_tokens"])
        metrics["cache_share_basis_points"] = (
            (10000 * usage_snapshot["cached_input_tokens"] //
             usage_snapshot["input_tokens"])
            if usage_snapshot["input_tokens"] else 0)
    else:
        metrics["non_cached_input_tokens"] = None
        metrics["cache_share_basis_points"] = None
    # Bounded numeric-only context diagnostics. The size of a repo file is
    # NOT proof of actual Codex instruction loading or a model request count.
    root_agents = root / "AGENTS.md"
    agents_size = None
    if root_agents.is_file() and not root_agents.is_symlink():
        candidate_size = root_agents.stat().st_size
        if 0 <= candidate_size <= 1024 * 1024:
            agents_size = candidate_size
    context_audit = {
        "schema_version": 1,
        "repo_root_agents_bytes": agents_size,
        "dispatched_prompt_bytes": len(prompt.encode("utf-8")),
        "model_request_count": None,
        "model_request_count_status": "NOT_AVAILABLE",
        "model_request_count_source": "CODEX_EXEC_JSONL_NO_REQUEST_EVENTS",
        "observed_turns_completed": usage.turns,
        "observed_tool_items_started": usage.tool_items_started,
        "actual_instruction_load_status": "NOT_VERIFIED",
    }
    usage_path.write_text(json.dumps(usage_snapshot, indent=2, sort_keys=True) + "\n")
    receipt = {
        "status": "EVIDENCE_READY_REVIEW_REQUIRED",
        "execution_path": "path3-codex",
        "runner": os.environ.get("RUNNER_NAME", "offline-stub"),
        "codex_exit_code": proc.returncode,
        "codex_log_path": str(codex_log.relative_to(root)),
        "codex_log_sha256": digest(codex_log),
        "codex_usage": usage_snapshot,
        "codex_activity_metrics": metrics,
        "codex_context_audit": context_audit,
        "cost_budget_status": cost_budget_status,
        "functional_acceptance": "UNVERIFIED",
        "codex_execution_status": (
            "EXIT_ZERO" if proc.returncode == 0 else "EXIT_NONZERO"),
        "codex_model_selection": codex_requested_model_settings(command),
        "codex_sandbox_request": ("danger-full-access" if non_sandbox
                                  else "workspace-write"),
        "codex_usage_path": str(usage_path.relative_to(root)),
        "codex_usage_sha256": digest(usage_path),
        "acceptance": "CHATGPT_REVIEW_OF_REAL_OUTPUT_AND_TEST_LOG",
    }
    if report.is_file() and not report.is_symlink():
        receipt.update({
            "engineering_report_path": str(report.relative_to(root)),
            "engineering_report_sha256": digest(report),
        })
    # Preserve backward compatibility with older generated-file tasks;
    # these artifacts are optional rather than a universal Path 3 allowlist.
    if source is not None and source.is_file() and not source.is_symlink():
        receipt.update({"source_path": output_path, "source_sha256": digest(source)})
    if output is not None and output.is_file() and not output.is_symlink():
        receipt.update({
            "output_path": str(output.relative_to(root)),
            "output_sha256": digest(output),
        })
    if test_log is not None and test_log.is_file() and not test_log.is_symlink():
        receipt.update({
            "test_log_path": str(test_log.relative_to(root)),
            "test_log_sha256": digest(test_log),
        })
    evidence_complete = ("engineering_report_sha256" in receipt or
                         all(k in receipt for k in (
                             "source_sha256", "output_sha256", "test_log_sha256")))
    # Cost-budget alerts do not change execution success or acceptance.
    # Preserve the real Codex exit code and evidence even when execution
    # fails. A JSON receipt is NOT acceptance; main() returns nonzero for
    # hard execution failure and Actions always collects source changes.
    if usage.budget_reason is not None:
        receipt["status"] = "CODEX_BUDGET_EXCEEDED_REVIEW_REQUIRED"
        receipt["failure_reason"] = usage.budget_reason
    elif proc.returncode != 0:
        receipt["status"] = "CODEX_EXECUTION_FAILED_REVIEW_REQUIRED"
        receipt["failure_reason"] = "CODEX_CLI_NONZERO"
    # Report completeness is review metadata for both Paths/scopes. Physical
    # progression still requires actual successful execution and root receipts.
    receipt["evidence_complete"] = evidence_complete
    return receipt


def safe_error_reason(exc: Exception) -> str:
    """Keep one trusted, constant build error code; never leak host paths."""
    if isinstance(exc, Denied):
        return str(exc)
    detail = str(exc)
    if type(exc).__name__ == "ArtifactDenied" and re.fullmatch(
            r"(?:CANDIDATE|ARTIFACT|KIT|PPU)_[A-Z0-9_]{3,80}", detail):
        return detail
    if (type(exc).__name__ == "CodexSandboxDenied" and
            re.fullmatch(r"CODEX_SANDBOX_[A-Z0-9_]{3,80}", detail) is not None):
        # Auditable fixed category, not the host path or exception traceback.
        return detail
    if type(exc).__name__ in ("RuntimeDenied", "QualificationDenied"):
        if re.fullmatch(r"PATH2_[A-Z0-9_]{3,80}|BUILD_[A-Z0-9_]{3,80}", detail):
            return detail
    if (type(exc).__name__ == "BuildDenied" and
            re.fullmatch(r"BUILD_[A-Z0-9_]{3,80}", detail) is not None):
        return detail
    return "EXECUTION_ERROR"


def live_repo_json(path: str, reason: str) -> dict:
    try:
        request = Request(f"https://api.github.com/repos/{REPO}/{path}", headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "PLASMA-SWPC-PR-Admission",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        with urlopen(request, timeout=15) as response:
            require(response.status == 200, reason)
            body = response.read(262145)
        require(len(body) <= 262144, reason)
        value = json.loads(body)
        require(type(value) is dict, reason)
        return value
    except (OSError, HTTPError, URLError, TimeoutError, ValueError):
        raise Denied(reason) from None


def live_pr_metadata(req: dict) -> dict | None:
    """Check public GitHub metadata without handing a token to SWPC candidates."""
    if not req["pr_number"]:
        return None
    reason = "LIVE_PR_VERIFICATION_FAILED"
    pr = live_repo_json(f"pulls/{req['pr_number']}", reason)
    try:
        verify_pr(pr, req)
    except Denied:
        raise Denied(reason) from None
    return pr


def candidate_handoff_audit(event: object, context: dict, *, evidence_dir: Path) -> dict:
    """Read-only end-to-end Path 2 acceptance; never starts the Runtime CLI.

    Only a trusted checkout may call this with GitHub-fetched metadata and
    a private evidence directory. The protected inspection and dispatcher
    must both run at the same reviewed main commit. This software receipt
    is never accepted by the runtime handoff or used as a deployment grant.
    """
    req = request(event, context)
    audit = req.get("candidate_audit")
    require(type(audit) is dict, "CANDIDATE_AUDIT_SCOPE_DENIED")
    kit, proof = verify_candidate_handoff(req, audit, evidence_dir)
    return {
        "status": "CANDIDATE_HANDOFF_SOFTWARE_VERIFIED", "delivery_authorized": False,
        **({"evidence_kind": "functional"} if proof["evidence_kind"] == "functional" else {}),
        "pr_number": req["pr_number"], "head_sha": req["source_sha"],
        "artifact_id": audit["item"], "kit_sha256": kit["kit_sha256"],
        "proof_run_id": audit["proof_run"], "target_ppu": audit["target"],
        "work_order_sha256": req["work_order_sha256"],
    }


def verify_candidate_handoff(req: dict, audit: dict, evidence_dir: Path,
                             *, destination: Path | None = None) -> tuple[dict, dict]:
    import plasma_trusted_z2_ci_artifact as artifact

    target, base, build, run, item, digest, proof_run, proof_item, proof_digest = (
        audit[key] for key in ("target", "base", "build", "run", "item", "digest",
                               "proof_run", "proof_item", "proof_digest"))
    pin = artifact.candidate_inspection_input({
        "pr_number": req["pr_number"], "head_sha": req["source_sha"],
        "base_sha": base, "build_sha": build, "run_id": run,
        "artifact_id": item, "zip_sha256": digest, "target_ppu": target,
    })

    def read(name):
        return artifact.read_json(evidence_dir / (name + ".json"))

    proof = artifact.read_protected_candidate_evidence(
        read("proof-run"), read("proof-jobs"), read("proof-artifact"),
        evidence_dir / "proof.zip", trusted_sha=req["trusted_sha"],
        run_id=proof_run, artifact_id=proof_item, zip_sha256=proof_digest)
    pr, commit = read("pr"), read("commit")
    verify_pr(pr, req)
    artifact_run = read("kit-run")
    jobs = read("kit-jobs") if artifact_run.get("event") == "issue_comment" else None
    admission, protected = artifact.verify_candidate_artifact(
        pin, pr, commit, artifact_run, read("kit-artifact"), jobs)
    require(protected == proof["protected_producer"], "CANDIDATE_PRODUCER_EVIDENCE_DENIED")
    if proof["evidence_kind"] == "functional":
        require(proof["release_id"] == admission["artifact_name"].removeprefix(
            "plasma-z2-ps-kit-"), "CANDIDATE_EVIDENCE_FUNCTIONAL_RELEASE_MISMATCH")
    if destination is not None:
        require(protected and proof["evidence_kind"] == "functional",
                "CANDIDATE_PROTECTED_FUNCTIONAL_EVIDENCE_REQUIRED")
    with tempfile.TemporaryDirectory(prefix="plasma-kit-audit-") as scratch:
        kit = artifact.verify_download(
            evidence_dir / "kit.zip", admission, destination or Path(scratch) / "kit",
            helper=ROOT / "ps/bootstrap/ppu-bootstrap-kit.py")
    if destination is not None:
        pr = live_pr_metadata(req)
    artifact.verify_candidate_delivery_binding(
        owner={**pin, "repository": REPO}, acceptance=proof,
        kit=kit, pr=pr, commit=commit, target_ppu=target)
    return kit, proof


def candidate_handoff_deliver(event: dict, context: dict, evidence_dir: Path) -> dict:
    req = request(event, context)
    pins = req.get("candidate_delivery")
    require(type(pins) is dict and context.get("GITHUB_JOB") == "development-execute" and
            context.get("RUNNER_NAME") == EXPECTED_RUNNER and
            context.get("RUNNER_ENVIRONMENT") == "self-hosted" and os.geteuid() != 0 and
            req["claim_ref"] == context.get("PLASMA_CANDIDATE_CLAIM_REF") and
            req["work_order_sha256"] == context.get("PLASMA_CANDIDATE_CLAIM_DIGEST"),
            "CANDIDATE_DELIVERY_WORKER_DENIED")
    approval = {**req, "pinned_sha": req["trusted_sha"]}
    verify_trusted_source(approval, (
        "scripts/plasma_development_dispatch.py", "scripts/plasmactl",
        "scripts/plasma_trusted_z2_ci_artifact.py", "tools/engineering/runtime/plasma_trusted_z2_ci_artifact.py",
        "ps/bootstrap/ppu-bootstrap-kit.py"))
    candidate = {**req, "pr_number": pins["pr_number"], "source_sha": pins["head_sha"]}
    journal = f"/home/gordon/atc01-runtime-{req['comment_id']}.json"
    report = {"status": "CANDIDATE_RUNTIME_NOT_RUN", "verified": False,
              "comment_id": req["comment_id"], "work_order_sha256": req["work_order_sha256"],
              "trusted_sha": req["trusted_sha"], "pr_number": pins["pr_number"],
              "head_sha": pins["head_sha"], "build_sha": pins["build"], "run_id": pins["run"],
              "artifact_id": pins["item"], "outer_sha256": pins["digest"], "kit_sha256": pins["archive"],
              "proof_run_id": pins["proof_run"], "proof_artifact_id": pins["proof_item"],
              "target_ppu": pins["target"], "journal": journal}
    # Share only the already-public, hash-pinned Kit across the two OS users.
    # Metadata, credentials and receipts stay in their existing private stores.
    with tempfile.TemporaryDirectory(prefix="plasma-atc-kit-", dir="/tmp") as delivered:
        directory = Path(delivered)
        kit, proof = verify_candidate_handoff(candidate, pins, evidence_dir,
                                              destination=directory / "kit")
        require(kit["kit_sha256"] == pins["archive"], "CANDIDATE_ARCHIVE_DIGEST_MISMATCH")
        directory.chmod(0o711)
        Path(kit["kit_path"]).parent.chmod(0o711)
        Path(kit["kit_path"]).chmod(0o444)
        cwd, command = owner_operator_command(
            approval, ROOT, subprocess.run, "scripts/plasmactl", [])
        status_op = {"action": "status", "device_id": pins["device_id"]}
        before = observe_ppu(command, cwd, status_op, approval)
        report["before"] = before
        if not before["verified"]:
            return report
        import plasma_trusted_z2_ci_artifact as artifact

        artifact.verify_candidate_build_input(
            live_pr_metadata(candidate), artifact.read_json(evidence_dir / "commit.json"),
            pr_number=pins["pr_number"], head_sha=pins["head_sha"],
            base_sha=pins["base"], build_sha=pins["build"])
        live = live_repo_json(f"issues/comments/{req['comment_id']}",
                              "CANDIDATE_OWNER_COMMENT_UNAVAILABLE")
        require(live.get("issue_url") == f"https://api.github.com/repos/{REPO}/issues/{ISSUE}" and
                live.get("user", {}).get("login") == OWNER and
                all(live.get(key) == event["comment"].get(key)
                    for key in ("id", "body", "created_at", "updated_at")),
                "CANDIDATE_OWNER_COMMENT_CHANGED")
        require_candidate_fresh(live, pins["expires"])
        update = observe_ppu(command, cwd, {
            "action": "update", "release": proof["release_id"], "sha256": pins["archive"],
            "kit": kit["kit_path"], "journal": journal, "source_sha": pins["build"],
            "device_id": pins["device_id"],
        }, approval)
        report.update(status="CANDIDATE_RUNTIME_RECONCILE_ONLY", update=update)
        if not update["verified"]:
            return report
        after = observe_ppu(command, cwd, status_op, approval)
        report["after"] = after
        verified = (after["verified"] and after["release"] == after["bootstrap_release"] ==
                    proof["release_id"] and after["observed_at"] > before["observed_at"] and
                    after["transaction_id"] == update["transaction_id"] != before["transaction_id"] and
                    after["kit_sha256"] == pins["archive"] and
                    after["runtime_archive_sha256"] == kit["runtime_archive_sha256"] and
                    type(after["fpga_status"]) is dict and
                    after["fpga_status"].get("required") is False and
                    after["fpga_status"] == before["fpga_status"])
        if verified:
            report.update(status="CANDIDATE_RUNTIME_VERIFIED", verified=True)
        return report


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=(
        "request", "authorize", "execute", "execute-codex", "candidate-handoff-audit", "candidate-kit-build", "candidate-handoff-deliver",
    ))
    parser.add_argument("--event", type=Path, required=True)
    parser.add_argument("--registry", type=Path, default=MANIFEST)
    parser.add_argument("--pr-info", type=Path)
    parser.add_argument("--pinned-sha")
    parser.add_argument("--trusted-sha")
    parser.add_argument("--pr-number", type=int)
    parser.add_argument("--registry-sha256")
    parser.add_argument("--work-order-sha256")
    parser.add_argument("--execution-capability")
    parser.add_argument("--workspace", type=Path, default=ROOT)
    parser.add_argument("--evidence-dir", type=Path)
    args = parser.parse_args()
    try:
        event = parse_json(args.event)
        req = request(event, os.environ)
        require("candidate_audit" not in req or args.action in ("request", "candidate-handoff-audit"),
                "CANDIDATE_AUDIT_HOSTED_ONLY")
        require(("candidate_build" in req) == (args.action == "candidate-kit-build") or
                args.action == "request", "CANDIDATE_BUILD_HOSTED_ONLY")
        require(("candidate_delivery" in req) == (args.action == "candidate-handoff-deliver") or
                args.action == "request", "CANDIDATE_DELIVERY_PROTECTED_ONLY")
        if args.action == "request":
            plan = {"status": "VALID_OWNER_REQUEST", **req}
        elif args.action == "candidate-kit-build":
            import plasma_trusted_z2_ci_artifact as artifact

            require(args.evidence_dir is not None, "CANDIDATE_BUILD_EVIDENCE_MISSING")
            pr = artifact.read_json(args.evidence_dir / "pr.json")
            verify_pr(pr, req)
            artifact.verify_candidate_build_input(
                pr, artifact.read_json(args.evidence_dir / "commit.json"),
                pr_number=req["pr_number"], head_sha=req["source_sha"],
                base_sha=req["trusted_sha"], build_sha=req["candidate_build"])
            plan = {"status": "CANDIDATE_BUILD_INPUT_VERIFIED", **req}
        elif args.action == "candidate-handoff-audit":
            require(args.evidence_dir is not None, "CANDIDATE_AUDIT_EVIDENCE_MISSING")
            plan = candidate_handoff_audit(event, os.environ, evidence_dir=args.evidence_dir)
        elif args.action == "candidate-handoff-deliver":
            require(args.evidence_dir is not None, "CANDIDATE_DELIVERY_EVIDENCE_MISSING")
            plan = candidate_handoff_deliver(event, os.environ, args.evidence_dir)
            print(json.dumps(plan, sort_keys=True))
            return 0 if plan["verified"] else 2
        else:
            registry = parse_json(args.registry)
            pr = parse_json(args.pr_info) if args.pr_info else None
            if args.action in ("execute", "execute-codex"):
                # Single worker admission path for Path 2/3; retains the
                # independent SWPC checks of trusted main SHA, candidate SHA
                # and registry SHA256 before any task executes.
                admission = worker_admission(req, args, registry, event)
                pr = live_pr_metadata(req)
                if args.action == "execute-codex":
                    # Keep the step-scoped live PR token out of Codex and Vivado.
                    os.environ.pop("GH_TOKEN", None)
                task = task_for_request(registry, req, event)
                task_approval = (authorize(event, os.environ, registry, pr_info=pr)
                                 if task.get("capability") in
                                    ("z2-cpu-only", "vivado-host-build",
                                     "operator-cli")
                                 else None)
                # One fixed main-only Path 2 observation. Executed by
                # trusted main, not candidate code and NEVER by Codex.
                if task.get("native_preflight") == NATIVE_PREFLIGHT:
                    require(args.action == "execute" and
                            req["task_id"] == DYNAMIC_TASKS["path2-cli"] and
                            req["pr_number"] == 0 and
                            req["source_sha"] == req["trusted_sha"] ==
                                os.environ.get("GITHUB_SHA") and
                            os.environ.get("GITHUB_JOB") == "development-execute" and
                            os.environ.get("GITHUB_RUN_ATTEMPT") == "1" and
                            os.environ.get("RUNNER_NAME") == EXPECTED_RUNNER and
                            os.environ.get("RUNNER_ENVIRONMENT") == "self-hosted" and
                            task["capability"] == "cpu-only" and
                            task["work_order_scope"] == "host-only",
                            "NATIVE_PREFLIGHT_WORKER_DENIED")
                    import plasma_codex_native_preflight as native
                    try:
                        receipt = native.inspect()
                    except native.PreflightDenied as exc:
                        if str(exc) != "NATIVE_PATH_PERMISSIONS_DENIED":
                            raise Denied(str(exc)) from None
                        # Only static, separately validated category fields.
                        # Never include any observed host path or uid/gid.
                        require(exc.stage in native.SAFE_PERMISSION_STAGES and
                                exc.cause in native.SAFE_PERMISSION_CAUSES and
                                type(exc.component_index) is int and
                                1 <= exc.component_index <= 24,
                                "NATIVE_DIAGNOSTIC_FIELDS_DENIED")
                        receipt = {
                            "schema": "plasma.codex.native_preflight.v1",
                            "status": "NOT_RUN_OR_FAIL",
                            "reason": "NATIVE_PATH_PERMISSIONS_DENIED",
                            "denial_stage": exc.stage,
                            "denial_cause": exc.cause,
                            "denial_component_index": exc.component_index,
                            "model_session": "NOT_RUN",
                            "hardware_access": "NOT_RUN",
                            "provenance": "NOT_INDEPENDENTLY_VERIFIED",
                            "sha256_pin_authorized": False,
                        }
                elif "owner_ppu" in task:
                    require(args.action == "execute-codex", "PATH3_OWNER_ACTION_DENIED")
                    approved = authorize(event, os.environ, registry, pr_info=pr)
                    observation = path3_owner_ppu(task, approved, args.workspace)
                    receipt = {"status": "OWNER_OPERATION_UNVERIFIED"}
                    if observation["verified"]:
                        task["objective"] += ("\nOwner operation already executed. Review only, "
                                              "never resubmit. Receipt: " + json.dumps(observation))
                        receipt = run_codex_task(task, workspace=args.workspace, task_id=req["task_id"])
                    receipt["owner_ppu"] = observation
                else:
                    receipt = (
                        run_codex_task(task, workspace=args.workspace,
                                       task_id=req["task_id"])
                        if args.action == "execute-codex"
                        else run_task(task, workspace=args.workspace,
                                      evidence_dir=args.evidence_dir,
                                      approval=task_approval,
                                      sandbox=task.get("capability", "cpu-only") == "cpu-only")
                    )
                plan = {
                    **receipt, **req,
                    "task_id": req["task_id"],
                    "pinned_sha": req["source_sha"],
                    "registry_sha256": args.registry_sha256,
                    "github_run_id": os.environ.get("GITHUB_RUN_ID", ""),
                    "worker_admission": admission,
                }
                task_failed = (
                    (args.action == "execute-codex"
                     and receipt.get("status") != "EVIDENCE_READY_REVIEW_REQUIRED")
                    or (task.get("native_preflight") == NATIVE_PREFLIGHT
                        and receipt.get("status") != "OBSERVED")
                )
            else:
                plan = authorize(event, os.environ, registry, pr)
                plan["registry_sha256"] = hashlib.sha256(
                    args.registry.read_bytes()
                ).hexdigest()
        print(json.dumps(plan, sort_keys=True))
        return 2 if args.action in ("execute", "execute-codex") and task_failed else 0
    except (Denied, OSError, UnicodeError, json.JSONDecodeError,
            subprocess.SubprocessError, ValueError) as exc:
        print(json.dumps({
            "status": "NOT_RUN_OR_FAIL",
            "reason": safe_error_reason(exc),
        }, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
