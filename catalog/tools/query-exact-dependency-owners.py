"""Read legacy standalone bindings at an independently authenticated main SHA.

Query a binding by its packet or route source path, not a shared input. This is
not a global ownership map or a receipt; the caller still verifies provenance.
"""
import argparse
import ast
import csv
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
FACTORY = "catalog/qualification/programming_qualification.py"
K10 = "_NxpK10M100SourceOnlyProvider"
ROUTE = "admitted_nxp_mcxn_official_programming_routes"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(*args):
    return subprocess.check_output(["git", "--no-replace-objects", "-C", str(ROOT), *args])


def definition(tree, name):
    value, = (node for node in tree.body if getattr(node, "name", None) == name)
    return value


def assignment(tree, name):
    value, = (node.value for node in tree.body if isinstance(node, ast.Assign)
              and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
              and node.targets[0].id == name)
    return value


def select(tree, name, **context):
    # Use only the original membership expression, never execute the Provider.
    expr = assignment(tree, name)
    allowed = (ast.ListComp, ast.SetComp, ast.comprehension, ast.Name, ast.Load, ast.Store,
               ast.Attribute, ast.Call, ast.Constant, ast.BoolOp, ast.And, ast.Compare,
               ast.Eq, ast.Subscript, ast.Tuple)
    require(all(isinstance(n, allowed) and (not isinstance(n, ast.Attribute) or n.attr in
                {"records", "vendor", "family", "identifier", "items", "startswith"})
                for n in ast.walk(expr)), "unsupported predecessor selector")
    return eval(compile(ast.Expression(expr), "<predecessor selector>", "eval"),
                {"__builtins__": {"str": str}, **context})


def query(sha, requested):
    require(re.fullmatch("[0-9a-f]{40}", sha) and git("rev-parse", "HEAD").decode().strip() == sha,
            "expected exact predecessor SHA")
    require(requested and len(requested) == len(set(requested)), "missing or repeated binding")

    def read(path):
        raw = (ROOT / path).read_bytes()
        require(raw == git("show", f"{sha}:{path}"), f"checkout input drift: {path}")
        return raw

    read(Path(__file__).resolve().relative_to(ROOT).as_posix())
    read("software/python/plasma_web/device_catalog.py")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT / "software/python"))
    from plasma_web.device_catalog import DeviceCatalog, PRODUCTION_MANIFEST_RELATIVE_PATH, _git_blob_sha
    read(PRODUCTION_MANIFEST_RELATIVE_PATH.as_posix())
    catalog = DeviceCatalog.from_manifest(ROOT / PRODUCTION_MANIFEST_RELATIVE_PATH)

    prog = ast.parse(read(FACTORY))
    literal = lambda name: ast.literal_eval(assignment(prog, name))
    factory = definition(prog, "get_default_programming_qualification_registry")
    ctor = definition(definition(prog, K10), "__init__")
    bindings = {}

    def export(key, inputs, exacts):
        require(key not in bindings and exacts and len(set(exacts)) == len(exacts),
                "incomplete or ambiguous Exact scope")
        for vendor, exact in exacts:
            row = catalog.resolve(vendor, exact)
            require(row and row.production_admitted and row.identity_state == "IDENTIFIED"
                    and (row.vendor, row.identifier) == (vendor, exact), "missing canonical Exact identity")
        bindings[key] = {"inputs": sorted(inputs), "exact": sorted(exacts)}

    for branch in (node for node in factory.body if isinstance(node, ast.If)):
        calls = [n for n in ast.walk(branch) if isinstance(n, ast.Call) and
                 isinstance(n.func, ast.Name) and n.func.id == K10]
        if not calls:
            continue
        call, = calls
        require(not branch.orelse and branch.body[-1].value.args == [call]
                and ast.unparse(branch.body[-1].value.func) == "providers.append"
                and ast.unparse(branch.test.func) == "source_files_available", "unproved source registration")
        packet_name, ordering_name, *other = (n.id for n in branch.test.args[1].elts)
        packet, order, *shared = map(literal, (packet_name, ordering_name, *other))
        raw = read(packet)
        require(_git_blob_sha(raw) == literal(packet_name + "_BLOB"), "packet Evidence Lock drift")
        proof = json.loads(raw)
        locks = proof["repo_locks"]
        require(set(locks) == {order, *shared}, "incomplete Evidence Lock scope")
        inputs = {p: read(p) for p in locks}
        require(all(_git_blob_sha(raw) == locks[p] for p, raw in inputs.items()), "Evidence Lock drift")
        pins = ast.literal_eval({k.arg: k.value for k in call.keywords}.get("pin_count", ctor.args.kw_defaults[0]))
        prior = {r["icpn"]: r for r in csv.DictReader(inputs[order].decode().splitlines(), strict=True)}
        keys = select(ctor, "keys", prior=prior, pin_count=pins)
        exacts = [r["exact_icpn"] for r in proof["rows"]]
        require(keys == set(exacts), "incomplete locked packet cohort")
        export(packet, {packet, *locks, FACTORY}, [(prior[k]["manufacturer"], k) for k in exacts])

    module, = (n.module for n in prog.body if isinstance(n, ast.ImportFrom)
               and any(alias.name == ROUTE for alias in n.names))
    route_path = module.replace(".", "/") + ".py"
    candidates, = (k.value.elts for k in factory.body[-1].value.keywords if k.arg == "candidate_registries")
    require(any(ast.unparse(n) == f"{ROUTE}(catalog)" for n in candidates), "unproved route registration")
    route = ast.parse(read(route_path))
    rows = select(definition(route, ROUTE), "rows", catalog=catalog)
    digest = hashlib.sha256("\n".join(sorted(r.identifier for r in rows)).encode()).hexdigest()
    require(digest == ast.literal_eval(assignment(route, "COHORT_SHA256")), "route Evidence Lock drift")
    export(route_path, {route_path, FACTORY}, [(r.vendor, r.identifier) for r in rows])
    require(set(requested) <= bindings.keys(), "unknown or unproved binding (shared inputs are not binding keys)")
    return {"source_sha": sha, "bindings": {key: bindings[key] for key in requested}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-sha", required=True)
    parser.add_argument("bindings", nargs="+")
    options = parser.parse_args()
    print(json.dumps(query(options.expected_sha, options.bindings), sort_keys=True))
