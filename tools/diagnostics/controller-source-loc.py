#!/usr/bin/env python3
"""Reproducible Controller source inventory, from two immutable Git trees.

One physical nonblank, noncomment source line = one LOC. Python tokenization
is language-aware; JS/TS/CSS/shell uses the documented conservative lexical
comment rule (not a compiler; ambiguous syntax remains counted). Docstrings
and multiline literals count as code. No binary/data/generated/vendor files.
Static Python first-party imports are traversed from Manager and PPU roots;
dynamic imports are not inferred. Tests and tooling are separate inventories.
"""
from __future__ import annotations

import argparse
import ast
from collections import defaultdict
import io
import json
from pathlib import PurePosixPath
import re
import subprocess
import sys
import tokenize

PY = "software/python/"
MANAGER_SRC = "controller/manager/src/"
STORAGE_SRC = "controller/storage/src/"
MOCK_SRC = "software/mock/src/"
WEB = "controller/web/"
LEGACY_WEB = "software/web/"
BFF = "controller/bff/src/"


def controller_path(path):
    """Normalize historical paths for classification only; read original Git blobs."""
    if path.startswith(LEGACY_WEB):
        path = WEB + path[len(LEGACY_WEB):]
    if path.startswith(WEB + "app/api/manager/") and PurePosixPath(path).name in {
            "bootstrap-bff.ts", "manager-bff.ts", "maintenance-capability.mjs"}:
        return BFF + PurePosixPath(path).name
    if path == WEB + "app/public-demo-session.ts":
        return BFF + "public-demo-session.ts"
    if path.startswith("packaging/"):
        return "controller/" + path
    return path
EXTS = {".py", ".ts", ".tsx", ".js", ".mjs", ".css", ".sh", ".ps1"}
# Preserve quoted strings while recognizing ordinary JS/CSS comment markers.
# This intentionally counts ambiguous regex/JSX/template syntax conservatively.
LEX = re.compile(r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)|/\*[\s\S]*?\*/|//[^\n]*""", re.M)
LAYERS = ("Presentation", "API/Transport", "Application/Domain",
          "Data Access", "Data Storage", "Cross-cutting/shared/unclassified",
          "Tests", "Packaging/deployment")


def git(*args):
    return subprocess.check_output(["git", *args]).decode("utf-8")


def loc(path, source):
    ext = PurePosixPath(path).suffix
    if ext == ".py":
        lines = set()
        physical = source.splitlines()
        ignored = {tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE,
                   tokenize.INDENT, tokenize.DEDENT, tokenize.ENDMARKER,
                   tokenize.ENCODING}
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type not in ignored and token.string.strip():
                for index in range(token.start[0], token.end[0] + 1):
                    if index <= len(physical) and physical[index - 1].strip():
                        lines.add(index)
        return len(lines)
    if ext in {".sh", ".ps1"} or path.endswith("plasmactl-local-control-station"):
        return sum(bool(line.strip()) and not line.lstrip().startswith("#")
                   for line in source.splitlines())
    def strip_comment(match):
        part = match.group()
        return "\n" * part.count("\n") if part.startswith(("//", "/*")) else part
    return sum(bool(line.strip()) for line in LEX.sub(strip_comment, source).splitlines())


def module_name(path):
    prefix = next(p for p in (MANAGER_SRC, STORAGE_SRC, MOCK_SRC, PY) if path.startswith(p))
    name = path[len(prefix):-3].replace("/", ".")
    return name.removesuffix(".__init__")


def imports(name, path, source):
    result = set()
    package = name if path.endswith("/__init__.py") else name.rpartition(".")[0]
    for node in ast.walk(ast.parse(source, filename=path)):
        if isinstance(node, ast.Import):
            result.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                base = ".".join(parts[:len(parts) - node.level + 1])
                parent = ".".join(x for x in (base, node.module) if x)
            else:
                parent = node.module or ""
            if parent:
                result.add(parent)
                result.update(parent + "." + alias.name for alias in node.names)
    return result


def closure(roots, modules, sources):
    visited = set()
    todo = list(roots)
    while todo:
        name = todo.pop()
        if name in visited or name not in modules:
            continue
        visited.add(name)
        path = modules[name]
        todo.extend(imports(name, path, sources[path]))
        parent = name.rpartition(".")[0]
        if parent:
            todo.append(parent)
    return visited


def manager_layer(path):
    stem = PurePosixPath(path).stem
    if stem in {"asgi", "server", "bootstrap_server", "bootstrap_request_auth"}:
        return "API/Transport"
    if stem in {"client", "registry"}:
        return "Data Access"
    if stem == "persistence":
        return "Data Storage"
    if stem in {"__init__", "config", "shared_control", "owner_authorization"}:
        return "Cross-cutting/shared/unclassified"
    return "Application/Domain"


def web_layer(path):
    name = PurePosixPath(path).name
    if path.startswith(BFF):
        return "API/Transport"
    if path.startswith(WEB + "db/"):
        return "Data Storage" if name == "schema.ts" else "Data Access"
    if path.startswith(WEB + "app/api/") or name == "route.ts" or path.startswith(WEB + "worker/"):
        return "API/Transport"
    if name.endswith((".tsx", ".css")):
        return "Presentation"
    if name.endswith("-api.ts") or name in {"gateway-transport.ts", "plasma-api.ts", "managed-factory-backend.ts"}:
        return "Data Access"
    if name.endswith("-contract.ts") or name in {"chatgpt-auth.ts", "build-identity.ts", "product-version.ts"}:
        return "Cross-cutting/shared/unclassified"
    return "Application/Domain"


def inventory(ref):
    sha = git("rev-parse", ref).strip()
    paths = git("ls-tree", "-r", "--name-only", sha).splitlines()
    modules, sources = {}, {}
    for path in paths:
        if re.fullmatch(r"(?:software/python/plasma_[^/]+|controller/manager/src/plasma_manager|controller/storage/src/plasma_web|software/mock/src/plasma_[^/]+)/(?:[^/]+/)*[^/]+\.py", path):
            name = module_name(path)
            if name in modules:
                raise ValueError(f"duplicate Python source for {name}: {modules[name]}, {path}")
            modules[name] = path
            sources[path] = git("show", sha + ":" + path)
    manager = {name for name in modules if name == "plasma_manager" or name.startswith("plasma_manager.")}
    ppu_roots = {name for name in modules if name.startswith("plasma_server.")}
    ppu_roots.update({"plasma_web.gateway_phase2", "plasma_web.gateway_phase3",
                      "plasma_web.gateway", "plasma_client.cli"})
    controller = closure(manager, modules, sources)
    ppu = closure(ppu_roots, modules, sources)
    rows = {}
    for name in sorted(controller):
        path = modules[name]
        layer = manager_layer(path) if name in manager else "Cross-cutting/shared/unclassified"
        rows[path] = {"layer": layer, "dual_use": name in ppu, "loc": loc(path, sources[path])}
    for path in paths:
        ext = PurePosixPath(path).suffix
        if (ext not in EXTS and path != "utilities/plasmactl/backends/plasmactl-local-control-station") or path in rows:
            continue
        logical = controller_path(path)
        if logical.startswith((WEB + "app/", WEB + "db/", WEB + "worker/", BFF)):
            layer = web_layer(logical)
        elif logical.startswith((WEB + "tests/", WEB + "e2e/", "controller/bff/tests/",
                                 "controller/integration/tests/", "demo/tests/", "controller/manager/tests/")):
            layer = "Tests"
        elif path.startswith(PY + "tests/"):
            source = git("show", sha + ":" + path)
            if "plasma_manager" not in source and not re.search(
                    r"test_(?:control_station|manager_|programming_batch|bundle_programming|render_|macos_control_station|windows_control_station)", path):
                continue
            layer = "Tests"
            sources[path] = source
        elif (logical.startswith((WEB + "build/", WEB + "scripts/", "controller/packaging/",
                                  "controller/utilities/install/"))
              or re.fullmatch(r"controller/web/(?:vite|next|drizzle|postcss|eslint)\.config\..+", logical)
              or logical in {"demo/tools/render-build.sh", "demo/tools/render-start.sh"}
              or re.fullmatch(r"scripts/(?:control-station[^/]*|(?:macos|windows)-control-station[^/]*|render-(?:build|start)|plasma_cs_deploy_preflight|product-release)\.[^/]+", path)
              # RAO M2 moved the Controller acceptance tools; count both locations across history.
              or re.fullmatch(r"tools/qualification/(?:control-station[^/]*|(?:macos|windows)-control-station[^/]*)\.[^/]+", path)
              or path == "utilities/plasmactl/backends/plasmactl-local-control-station"):
            layer = "Packaging/deployment"
        else:
            continue
        source = sources.get(path)
        if source is None:
            source = git("show", sha + ":" + path)
        rows[path] = {"layer": layer, "dual_use": False, "loc": loc(path, source)}
    totals = {layer: sum(row["loc"] for row in rows.values() if row["layer"] == layer)
              for layer in LAYERS}
    return {"sha": sha, "totals": totals,
            "source_total": sum(totals[layer] for layer in LAYERS[:6]),
            "dual_use_source": sum(row["loc"] for row in rows.values() if row["dual_use"]),
            "files": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--candidate", required=True)
    args = parser.parse_args()
    before, after = inventory(args.baseline), inventory(args.candidate)
    print("CONTROLLER_LOC_METHOD " + json.dumps({
        "version": 4, "python": sys.version.split()[0],
        "python_scope": "static first-party import closure of all plasma_manager modules; dual-use intersection with PPU/client roots",
        "web_scope": "historical/current tracked app/db/worker and BFF source; moved tests/build/packaging separately; original paths retained",
        "counting": "physical nonblank noncomment lines; Python tokenize; conservative JS/TS/CSS lexical comment rule; docstrings count",
        "limitations": "dynamic imports, non-source data, generated/vendor output excluded; mixed-role files classified once; test scope selected by imports/names",
    }, sort_keys=True))
    for label, result in (("BASELINE", before), ("CANDIDATE", after)):
        print("CONTROLLER_LOC_" + label + " " + json.dumps(
            {key: value for key, value in result.items() if key != "files"}, sort_keys=True))
        for path, row in sorted(result["files"].items()):
            print("CONTROLLER_LOC_FILE " + json.dumps(
                {"revision": label, "path": path, **row}, sort_keys=True))
    print("CONTROLLER_LOC_DELTA " + json.dumps({
        "layers": {key: after["totals"][key] - before["totals"][key] for key in LAYERS},
        "source_total": after["source_total"] - before["source_total"],
        "dual_use_source": after["dual_use_source"] - before["dual_use_source"],
    }, sort_keys=True))


if __name__ == "__main__":
    main()
