#!/usr/bin/env python3
"""Catalog source delta: conservative family staging selection and exact migration parity."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = "data/device-catalog/production/icpn-v1-manifest.json"
FAMILIES = ("STM32F3", "STM32F7", "STM32G4", "STM32L4", "STM32L0")


def descriptors(manifest):
    if (manifest.get("schema_version") != 1 or manifest.get("status") != "production"
            or manifest.get("selection_policy") != "admitted_exact_manufacturer_part_number_only"):
        raise ValueError("unsupported manifest")
    result = {}
    for entry in manifest["sources"]:
        key = (entry["manufacturer"], entry["family"])
        path = posixpath.normpath(posixpath.join(posixpath.dirname(MANIFEST), entry["path"]))
        if (not all(isinstance(v, str) and v for v in key)
                or not path.startswith("data/device-catalog/research/")
                or key in result or type(entry["row_count"]) is not int or entry["row_count"] < 1
                or not re.fullmatch("[0-9a-f]{40}", entry["git_blob_sha"])
                or not re.fullmatch("[0-9a-f]{64}", entry["sha256"])):
            raise ValueError("invalid or ambiguous source descriptor")
        result[key] = (path, entry)
    if not result or len({v[0] for v in result.values()}) != len(result):
        raise ValueError("empty or ambiguous source path")
    return result


def select(before, after, changed):
    """Only a proven catalog data-only delta can narrow staging. Unknown => all."""
    try:
        old, new = descriptors(before), descriptors(after)
        if {k: v for k, v in before.items() if k != "sources"} != {
                k: v for k, v in after.items() if k != "sources"}:
            raise ValueError("shared manifest metadata changed")
        changed = set(changed)
        path_keys = {}
        for table in (old, new):
            for key, (path, _) in table.items():
                path_keys.setdefault(path, set()).add(key)
        affected = {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)}
        for path in changed - {MANIFEST}:
            if path not in path_keys:
                raise ValueError("non-catalog-data dependency: " + path)
            affected.update(path_keys[path])
        # A changed manifest descriptor without a matching known file is still
        # selected; the global catalog loader separately validates actual bytes.
        return {"mode": "scoped", "affected": [list(k) for k in sorted(affected)],
                "staging": [f for f in FAMILIES if ("STMicroelectronics", f) in affected]}
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"mode": "all", "reason": str(exc), "staging": list(FAMILIES)}


def git(*args, cwd=ROOT):
    return subprocess.check_output(["git", *args], cwd=cwd, text=True)


def plan(base, head):
    try:
        if not re.fullmatch("[0-9a-f]{40}", base) or not re.fullmatch("[0-9a-f]{40}", head):
            raise ValueError("unresolved Git commit")
        before = json.loads(git("show", base + ":" + MANIFEST))
        after = json.loads(git("show", head + ":" + MANIFEST))
        paths = git("diff", "--name-only", "--no-renames", base, head).splitlines()
        return select(before, after, paths)
    except (ValueError, subprocess.CalledProcessError) as exc:
        return {"mode": "all", "reason": str(exc), "staging": list(FAMILIES)}


def self_test():
    import copy
    m = json.loads((ROOT / MANIFEST).read_text())
    src = descriptors(m)
    st = ("STMicroelectronics", "STM32F3")
    nxp = ("NXP", "S12XE")
    assert st in src and nxp in src
    other = copy.deepcopy(m)
    next(x for x in other["sources"] if (x["manufacturer"], x["family"]) == nxp)["row_count"] += 1
    assert select(m, other, [MANIFEST, src[nxp][0]])["staging"] == []
    assert select(m, m, [src[st][0]])["staging"] == ["STM32F3"]
    other_st = copy.deepcopy(m)
    next(x for x in other_st["sources"] if (x["manufacturer"], x["family"]) == st)["sha256"] = "a" * 64
    assert select(m, other_st, [MANIFEST])["staging"] == ["STM32F3"]
    assert select(m, other, [MANIFEST, "software/python/plasma_web/device_catalog.py"])["staging"] == list(FAMILIES)
    invalid = copy.deepcopy(m)
    invalid["sources"].append(copy.deepcopy(invalid["sources"][0]))
    assert select(m, invalid, [MANIFEST])["mode"] == "all"
    invalid = copy.deepcopy(m)
    invalid["catalog_version"] = "changed"
    assert select(m, invalid, [MANIFEST])["mode"] == "all"
    assert select(m, m, ["unclassified-source"])["mode"] == "all"
    assert select(m, m, [])["staging"] == []
    print("CATALOG_FAMILY_DELTA_SELF_TEST_PASS")


PROJECTION = r"""
import json
from plasma_web.device_catalog import get_default_device_catalog
from plasma_web.programming_qualification import get_default_programming_qualification_registry
catalog = get_default_device_catalog()
registry = get_default_programming_qualification_registry()
rows = []
for r in catalog.records:
    rows.append([r.vendor, r.identifier, r.to_payload(), registry.describe(r.vendor, r.identifier)])
print(json.dumps({"rows": rows, "summary": registry.summary}, sort_keys=True, separators=(",", ":")))
"""


def projection(root):
    env = dict(os.environ, PYTHONPATH=str(root / "software/python"),
               PLASMA_DEVICE_CATALOG_MANIFEST=str(root / MANIFEST),
               PLASMA_RUNTIME_EVIDENCE_ROOT=str(root))
    return subprocess.check_output([sys.executable, "-c", PROJECTION], cwd=root, env=env)


def parity(base):
    """One-time migration acceptance against actual trusted base code/data."""
    if not re.fullmatch("[0-9a-f]{40}", base):
        raise ValueError("exact trusted base required")
    if git("show", base + ":" + MANIFEST).encode() != (ROOT / MANIFEST).read_bytes():
        raise ValueError("migration must not change the catalog manifest")
    with tempfile.TemporaryDirectory(prefix="plasma-catalog-parity-") as directory:
        tree = Path(directory) / "baseline"
        subprocess.run(["git", "worktree", "add", "--detach", str(tree), base], cwd=ROOT, check=True,
                       stdout=subprocess.DEVNULL)
        try:
            old, new = projection(tree), projection(ROOT)
            if old != new:
                a, b = json.loads(old), json.loads(new)
                old_rows = {(r[0], r[1]): r for r in a["rows"]}
                new_rows = {(r[0], r[1]): r for r in b["rows"]}
                changed = [k for k in sorted(old_rows.keys() | new_rows.keys()) if old_rows.get(k) != new_rows.get(k)]
                raise ValueError(f"projection drift: {len(changed)} rows, first {changed[:5]}; summary equal={a['summary'] == b['summary']}")
            count = len(json.loads(new)["rows"])
            print("CATALOG_EXACT_PROJECTION_PARITY_PASS", json.dumps({
                "base": base, "exact_count": count, "sha256": hashlib.sha256(new).hexdigest(),
                "catalog_level_counts": json.loads(new)["summary"]["catalog_level_counts"],
                "execution_authorized": False,
            }, sort_keys=True))
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", str(tree)], cwd=ROOT, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("plan", "self-test", "parity"))
    parser.add_argument("--base", default="")
    parser.add_argument("--head", default="")
    args = parser.parse_args()
    if args.mode == "self-test":
        self_test()
    elif args.mode == "parity":
        parity(args.base)
    else:
        result = plan(args.base, args.head)
        print(json.dumps(result, sort_keys=True), file=sys.stderr)
        print("staging=" + json.dumps(result["staging"], separators=(",", ":")))
        print("mode=" + result["mode"])
