#!/usr/bin/env python3
"""Read-only RAO inventory contract; no import or execution of product code."""
import ast
import hashlib
import sys
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / ".github/component-ownership.json"

def require(condition, detail):
    if not condition:
        raise AssertionError(detail)

def text(path):
    return (ROOT / path).read_text(encoding="utf-8")

def literal(name, source):
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError("missing canonical inventory: " + name)

def bootstrap_sources():
    source = text("scripts/ppu-bootstrap-installer.py")
    # Read the existing constants without importing target code. Keep the
    # projection bound to the actual control_plane_files() implementation.
    function = next(node for node in ast.parse(source).body
                    if isinstance(node, ast.FunctionDef) and node.name == "control_plane_files")
    expected = ast.parse(
        'return (*REQUIRED_SCRIPTS, *B3_FILES, '
        '*(f"pl/hil/{name}" for name in ROOT_PARSER_FILES), *PRIVILEGED_SOURCE_INPUTS)'
    ).body[0]
    returns = [node for node in ast.walk(function) if isinstance(node, ast.Return)]
    require(len(returns) == 1 and ast.dump(returns[0]) == ast.dump(expected),
            "Bootstrap inventory implementation changed; review projection")
    relative = (*literal("REQUIRED_SCRIPTS", source), *literal("B3_FILES", source),
                *("pl/hil/" + name for name in literal("ROOT_PARSER_FILES", source)),
                *literal("PRIVILEGED_SOURCE_INPUTS", source))
    require(len(relative) == len(set(relative)), "duplicate Bootstrap inventory")
    return {p if p.startswith(("pl/", "software/")) else "scripts/" + p for p in relative}

def ps_kit_sources():
    source = text(".github/workflows/z2-ps-release.yml")
    # Exact current kit copy convention; fail closed if the step is rewritten.
    paths = set(re.findall(r'^\s+cp (scripts/[^\s]+) "\$root/scripts/[^"]+"$', source, re.M))
    require("scripts/plasmactl" in paths and "scripts/ppu-z2-installer.py" in paths,
            "PS kit source projection missing mandatory entries")
    return paths

def factory_sources():
    workflow = text(".github/workflows/ppu-bootstrap.yml")
    start = workflow.index("name: Build factory Bootstrap bundle")
    end = workflow.index("python - \"$root/manifest.json\"", start)
    section = workflow[start:end]
    # The canonical factory step copies the same sources as the installer.
    return set(re.findall(r"(?<![\w/])(?:scripts|pl/hil|software/python)/[\w./-]+\.(?:py|json)\b", section)) | (
        {"scripts/z2/plasma-path2-root-entry"} if "cp scripts/z2/plasma-path2-root-entry " in section else set()
    )

def controller_sources():
    source = text("scripts/control-station-runtime.py")
    paths = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "copyfile" or not node.args:
            continue
        expr = ast.unparse(node.args[0])
        match = re.fullmatch(r"repo_root / ['\"]scripts['\"] / ['\"]([^'\"]+)['\"]", expr)
        if match:
            paths.add("scripts/" + match.group(1))
    require("scripts/control-station-wheelhouse.py" in paths,
            "Controller installed wheelhouse helper not found")
    return paths

def check(data, tracked, required):
    require(data["schema"] == "plasma.repository.component-ownership.v1", "unknown schema")
    groups = data["components"]
    rows = data["inventory"]
    paths = [row["source"] for row in rows]
    require(len(paths) == len(set(paths)), "duplicate inventory path")
    require(set(paths) == tracked,
            f"inventory drift: missing={sorted(tracked-set(paths))}; stale={sorted(set(paths)-tracked)}")
    by_path = {row["source"]: row["component"] for row in rows}
    for row in rows:
        require(row["component"] in groups, "unknown component: " + row["source"])
    for row in rows:
        if row.get("entrypoint_kind") == "compatibility":
            target = row.get("canonical_source")
            require(row["source"].startswith("scripts/") and
                    isinstance(target, str) and target.startswith("tools/engineering/") and
                    target in by_path and by_path[target] == row["component"],
                    "invalid compatibility target: " + row["source"])
            require(next(x for x in rows if x["source"] == target).get("entrypoint_kind") == "canonical",
                    "compatibility target is not canonical")
            require(groups[row["component"]]["shipment_policy"] == "not-product",
                    "engineering compatibility entry has product shipment role")
    for path in required:
        require(path in by_path, "shipped script absent: " + path)
        require(groups[by_path[path]]["shipment_policy"] == "product-capable",
                "non-product or unresolved tool in known shipment: " + path)

def main():
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    tracked = {p for p in subprocess.check_output(
        ["git", "ls-files", "-z", "--", "scripts", "tools/engineering"], cwd=ROOT
    ).decode().split("\0") if p}
    require(data["inventory_roots"] == ["scripts", "tools/engineering"], "inventory roots changed")
    closure = bootstrap_sources()
    for p in closure:
        require((ROOT / p).is_file(), "missing canonical Bootstrap source: " + p)
    require(factory_sources() == closure, "factory copy inputs differ from Bootstrap inventory")
    runtime = text("scripts/ppu-runtime.py")
    require("installer.control_plane_files()" in runtime, "PPU packager stopped using Bootstrap inventory")
    engine = json.loads(text("release/plasma-openocd-engine.json"))
    admission = engine["packaging"]["admission"]
    required = {p for p in closure if p.startswith("scripts/")} | ps_kit_sources() | controller_sources() | {admission}
    check(data, tracked, required)
    # Negative regression: a shipped script cannot be reclassified as an
    # Engineering Tool and a newly tracked script cannot silently escape inventory.
    import copy
    bad = copy.deepcopy(data)
    next(row for row in bad["inventory"] if row["source"] == "scripts/plasmactl")["component"] = "tools.engineering"
    for candidate, files, label in (
        (bad, tracked, "engineering shipment"),
        (data, tracked | {"scripts/unclassified-probe.py"}, "unclassified source"),
    ):
        try:
            check(candidate, files, required)
        except AssertionError:
            pass
        else:
            raise AssertionError("negative regression not rejected: " + label)
    require(data["source_to_artifact"]["controller"]["artifact_path"] == "manager/prepare-venv.py",
            "Controller installed path mapping changed")
    require(data["execution"]["path2"]["preserve_entry"] == "scripts/plasmactl", "CLI entrypoint changed")
    dispatcher = text(data["execution"]["path2"]["dispatcher"])
    require("scripts/plasmactl" in dispatcher and "(?:scripts|pl|software)/" in dispatcher,
            "Path 2 entrypoint roots changed; review mapping")
    for mapping in data["migration"]["pilot"]["mappings"]:
        old, new = mapping["legacy"], mapping["canonical"]
        row = next(x for x in data["inventory"] if x["source"] == old)
        require(row.get("canonical_source") == new, "migration mapping mismatch")
        require(not (ROOT / old).is_symlink() and not (ROOT / new).is_symlink(),
                "Path 2 compatibility must be a regular file")
        require(new in text(old), "fixed canonical entrypoint missing")
    unresolved = [row["source"] for row in data["inventory"] if row["component"] == "review"]
    print(f"RAO ownership: PASS ({len(tracked)} tracked source/entrypoint files; {len(closure)} Bootstrap inputs; "
          f"{len(required)} known product-capable scripts; {len(unresolved)} migration holds)")
    for path in unresolved:
        print("MIGRATION_HOLD:", path)

def pilot_regression():
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    registry = json.loads(text("specs/engineering-dispatch/development-tasks-v1.json"))
    # Read the pinned expected byte-stream identities from the existing registry.
    tasks = registry["tasks"]
    mappings = data["migration"]["pilot"]["mappings"]
    for mapping in mappings:
        old, new = mapping["legacy"], mapping["canonical"]
        if old.endswith("local-ai-harness"):
            for path in (old, new):
                subprocess.run(["bash", "scripts/tests/test-local-ai-harness.sh", str(ROOT / path)],
                               cwd=ROOT, check=True, timeout=60)
            continue
        if old.endswith("plasma_path3_session_resume_probe.py"):
            args = ["--help"]  # never execute the manual Codex diagnostic
        else:
            args = []
        def run(path):
            return subprocess.run([sys.executable, "-I", "-S", str(ROOT / path), *args],
                                  cwd=ROOT, capture_output=True, timeout=10, check=False)
        legacy, canonical = run(old), run(new)
        require((legacy.returncode, legacy.stdout, legacy.stderr) ==
                (canonical.returncode, canonical.stdout, canonical.stderr),
                "CLI regression: " + old)
        require(legacy.returncode == 0 and not legacy.stderr, "CLI failed: " + old)
        if not args:
            task = next(x for x in tasks.values() if x.get("script") == old)
            require(hashlib.sha256(legacy.stdout).hexdigest() == task["expected_stdout_sha256"],
                    "Path 2 registered stdout digest changed: " + old)
    # Existing synthetic executor test imports the legacy module; no real Codex.
    subprocess.run([sys.executable, "-B", "scripts/tests/test_plasma_development_dispatch.py",
                    "Path3SessionResumeHostOnlyProbe"], cwd=ROOT, check=True, timeout=90)
    print("RAO-3A-1 pilot CLI and synthetic Import regressions: PASS")


if __name__ == "__main__":
    if sys.argv[1:] == ["--pilot-regression"]:
        pilot_regression()
    else:
        require(not sys.argv[1:], "unknown argument")
        main()
