#!/usr/bin/env python3
"""Read-only RAO inventory contract; no import or execution of product code."""
import ast
import hashlib
import os
import shutil
import tempfile
import sys
import json
import re
import subprocess
from pathlib import Path
from fnmatch import fnmatchcase

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / ".github/component-ownership.json"
BOOTSTRAP_INSTALLER = "ps/bootstrap/ppu-bootstrap-installer.py"
INVENTORY_ROOTS = ("scripts", "ps", "tools", "catalog/tools", "controller/packaging/tools", "controller/utilities/install", "demo/tools")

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

def data_m2_retained():
    return json.loads(text(".github/component-ownership.json"))["migration"]["m2"]["retained_control_plane_sources"]


def bootstrap_sources():
    source = text(BOOTSTRAP_INSTALLER)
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
    # RAO M2-01: installed names stay flat; each resolves to exactly one PS source root.
    roots = literal("CONTROL_PLANE_SOURCE_ROOTS", source)
    require(roots and all(root.startswith("ps/") for root in roots), "PS control-plane source roots changed")
    retained = literal("RETAINED_CONTROL_PLANE_SOURCES", source)
    engine = json.loads(text("release/plasma-openocd-engine.json"))
    require(retained.get("z2/plasma_swd_site_admission.py") == engine["packaging"]["admission"] and
            all(path == "scripts/" + name for name, path in retained.items()),
            "retained control-plane sources must stay at their scripts/ installed-name path")
    retained_names = set(data_m2_retained())
    require(set(retained) == retained_names,
            f"retained control-plane sources differ from the RAO M2 register: {sorted(set(retained) ^ retained_names)}")
    sources = set()
    for name in relative:
        if name.startswith(("pl/", "software/")):
            sources.add(name)
            continue
        if name in retained:
            sources.add(retained[name])
            continue
        matches = [f"{root}/{name}" for root in roots if (ROOT / root / name).is_file()]
        require(len(matches) == 1, "control-plane source must resolve to exactly one PS root: " + name)
        sources.add(matches[0])
    return sources

def ps_kit_sources():
    source = text(".github/workflows/z2-ps-release.yml")
    # Exact current kit copy convention; fail closed if the step is rewritten.
    paths = set(re.findall(r'^\s+cp ((?:scripts|ps)/[^\s]+) "\$root/scripts/[^"]+"$', source, re.M))
    require("scripts/plasmactl" in paths and "ps/utilities/install/ppu-z2-installer.py" in paths,
            "PS kit source projection missing mandatory entries")
    return paths

def factory_sources():
    workflow = text(".github/workflows/ppu-bootstrap.yml")
    start = workflow.index("name: Build factory Bootstrap bundle")
    end = workflow.index("python - \"$root/manifest.json\"", start)
    section = workflow[start:end]
    # The canonical factory step copies the same sources as the installer.
    return set(re.findall(r"(?<![\w/])(?:scripts|ps|pl/hil|software/python|software/native/pin_router)/[\w./-]+\.(?:py|json|c|h)\b", section)) | (
        {"ps/root/z2/plasma-path2-root-entry"} if "cp ps/root/z2/plasma-path2-root-entry " in section else set()
    )

def controller_sources():
    source = text("controller/packaging/tools/control-station-runtime.py")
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
        installed = re.fullmatch(r"repo_root / ['\"]controller['\"] / ['\"]utilities['\"] / ['\"]install['\"] / (['\"])([^'\"]+)\1", expr)
        if installed:
            paths.add("controller/utilities/install/" + installed.group(2))
    require("controller/utilities/install/control-station-wheelhouse.py" in paths,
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
        if row.get("entrypoint_kind") == "canonical":
            require(row["source"].startswith("tools/engineering/") and
                    groups[row["component"]]["shipment_policy"] == "not-product",
                    "invalid canonical engineering ownership: " + row["source"])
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
    mappings = [row for key in ("pilot", "batch2", "batch3")
                for row in data["migration"][key]["mappings"]]
    targets = [row["canonical"] for row in mappings]
    require(len(targets) == len(set(targets)), "duplicate canonical migration target")
    require(set(targets) == {row["source"] for row in rows if row.get("entrypoint_kind") == "canonical"},
            "canonical migration inventory mismatch")
    for path in required:
        require(path in by_path, "shipped script absent: " + path)
        require(groups[by_path[path]]["shipment_policy"] == "product-capable",
                "non-product or unresolved tool in known shipment: " + path)

def main():
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    tracked = {p for p in subprocess.check_output(
        ["git", "ls-files", "-z", "--", *INVENTORY_ROOTS], cwd=ROOT
    ).decode().split("\0") if p}
    require(data["inventory_roots"] == list(INVENTORY_ROOTS), "inventory roots changed")
    closure = bootstrap_sources()
    for p in closure:
        require((ROOT / p).is_file(), "missing canonical Bootstrap source: " + p)
    require(factory_sources() == closure, "factory copy inputs differ from Bootstrap inventory")
    runtime = text("scripts/ppu-runtime.py")
    require("installer.control_plane_files()" in runtime, "PPU packager stopped using Bootstrap inventory")
    engine = json.loads(text("release/plasma-openocd-engine.json"))
    admission = engine["packaging"]["admission"]
    required = {p for p in closure if p.startswith(("scripts/", "ps/"))} | ps_kit_sources() | controller_sources() | {admission}
    check(data, tracked, required)
    catalog = data["catalog_python_boundary"]
    # Research/Qualification is a separate physical source root, never a
    # Product package: every Research component is not-product and lives
    # under the root; Product Catalog storage stays a product component.
    root = catalog["research_root"]
    for component in catalog["research_components"]:
        group = data["components"][component]
        require(group["shipment_policy"] == "not-product" and group["owner"] == "catalog" and
                (group["destination"] == root or group["destination"].startswith(root + "/")),
                "Research component must be a not-product catalog/ source: " + component)
    require(catalog["component"] in catalog["research_components"], "Catalog boundary component unknown")
    storage = data["components"][catalog["product_storage_component"]]
    require(storage["shipment_policy"] == "product-capable" and storage["destination"] == "controller/storage/src",
            "Product Catalog storage must remain a Controller product component")
    wheel_path, wheel_name = catalog["authority"].split(":")
    ppu_path, ppu_name = catalog["ppu_authority"].split(":")
    require(literal(wheel_name, text(wheel_path)) == root,
            "Controller wheel Research exclusion must name the Research root package")
    require(not (ROOT / root / "__init__.py").exists() and (ROOT / root / "qualification").is_dir()
            and (ROOT / root / "research").is_dir(), "Research root layout changed")
    ppu = literal(ppu_name, text(ppu_path))
    require(len(ppu) == len(set(ppu)) and all((ROOT / "software/python" / name).is_file() or
                                               (ROOT / "controller/storage/src" / name).is_file() for name in ppu),
            "PPU Controller-only Catalog exclusions must name existing Product modules")
    require(not any(name.split("/", 1)[0] == root for name in ppu), "PPU exclusions must not list Research")
    for child in ("catalog_product_projection", "catalog_sqlite_selector", "catalog_sqlite_repository"):
        module = "plasma_web/" + child
        require(module + "/__init__.py" in ppu and
                (ROOT / "controller/storage/src" / module / "__init__.py").is_file() and
                not (ROOT / "software/python" / (module + ".py")).exists(),
                "product Catalog validation must remain in Controller: " + module)
    require((ROOT / "controller/storage/src/plasma_web/catalog_sqlite_repository/__main__.py").is_file(),
            "Controller Catalog CLI entrypoint must be retained")
    # Negative regression: a shipped script cannot be reclassified as an
    # Engineering Tool and a newly tracked script cannot silently escape inventory.
    import copy
    bad = copy.deepcopy(data)
    next(row for row in bad["inventory"] if row["source"] == "scripts/plasmactl")["component"] = "tools.engineering"
    bad_controller = copy.deepcopy(data)
    next(row for row in bad_controller["inventory"] if row["source"] == "controller/utilities/install/control-station-wheelhouse.py")["component"] = "tools.packaging"
    duplicate = copy.deepcopy(data)
    pilot = duplicate["migration"]["pilot"]["mappings"]
    pilot[1]["canonical"] = pilot[0]["canonical"]
    orphan = copy.deepcopy(data)
    next(row for row in orphan["inventory"] if row.get("entrypoint_kind") == "canonical").pop("entrypoint_kind")
    for candidate, files, label in (
        (bad, tracked, "engineering shipment"),
        (bad_controller, tracked, "Controller installer reclassified as non-product"),
        (duplicate, tracked, "duplicate canonical target"),
        (orphan, tracked, "unmapped canonical target"),
        (data, tracked | {"scripts/unclassified-probe.py"}, "unclassified source"),
        (data, tracked | {"controller/packaging/tools/unclassified-probe.py"}, "unclassified Controller packaging tool"),
        (data, tracked | {"controller/utilities/install/unclassified-probe.py"}, "unclassified Controller installer"),
        (data, tracked | {"demo/tools/unclassified-probe.py"}, "unclassified demo tool"),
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
    batches = [data["migration"]["pilot"], data["migration"]["batch2"], data["migration"]["batch3"]]
    mappings = [row for batch in batches for row in batch["mappings"]]
    require(len({row["legacy"] for row in mappings}) == len(mappings), "duplicate migration mapping")
    active = {row["legacy"] for row in mappings if not row.get("retired", False)}
    require({row["source"] for row in data["inventory"] if row.get("entrypoint_kind") == "compatibility"}
            == active, "unmapped compatibility entry")
    for mapping in mappings:
        old, new = mapping["legacy"], mapping["canonical"]
        require((ROOT / new).is_file() and not (ROOT / new).is_symlink() and
                (ROOT / new).stat().st_mode & 0o777 == int(mapping["mode"][-3:], 8),
                "canonical source or mode mismatch: " + new)
        if not mapping.get("retired", False):
            # Retired entries keep their historical caller lists as evidence.
            for caller in mapping["callers"]:
                require((ROOT / caller).is_file(), "recorded caller missing: " + caller)
        if mapping.get("retired", False):
            require(mapping.get("retirement_reason") and old not in tracked and
                    not (ROOT / old).exists() and not (ROOT / old).is_symlink(),
                    "retired compatibility entry resurrected: " + old)
            require(any(row["source"] == new and row.get("entrypoint_kind") == "canonical"
                        for row in data["inventory"]), "retired entry lost canonical source: " + new)
            continue
        row = next(x for x in data["inventory"] if x["source"] == old)
        require(row.get("canonical_source") == new, "migration mapping mismatch")
        require((ROOT / old).is_file() and not (ROOT / old).is_symlink() and
                (ROOT / old).stat().st_mode & 0o777 == int(mapping["mode"][-3:], 8),
                "compatibility source or mode mismatch: " + old)
        require(new in text(old), "fixed canonical entrypoint missing")
    # Audit literal retired paths in live workflow/source roots. Historical
    # migration metadata and prose are excluded; dynamic/external callers are
    # not established by this check. Keep the existing negative assertion.
    retired = [row["legacy"] for row in mappings if row.get("retired", False)]
    if retired:
        result = subprocess.run(["git", "grep", "-n", "-I", "-F",
                                 *[arg for path in retired for arg in ("-e", path)], "--",
                                 ".github/workflows", "scripts", "tools/engineering",
                                 "utilities/plasmactl", "software/python", "pl",
                                 "specs/engineering-dispatch", ":(exclude,glob)**/*.md"],
                                cwd=ROOT, capture_output=True, text=True, check=False)
        require(result.returncode in (0, 1), "retired caller scan failed: " + result.stderr)
        negative = 'self.assertFalse((ROOT / "scripts/plasma_engineering_software_pr_broker.py").exists())'
        stale = [line for line in result.stdout.splitlines()
                 if not (line.startswith("scripts/tests/test_plasma_engineering_software_pr_broker.py:")
                         and line.split(":", 2)[-1].strip() == negative)]
        require(not stale, "retired literal caller: " + "; ".join(stale))
    batch2_regression(data["migration"]["batch2"])
    batch2_regression(data["migration"]["batch3"], run_cloud=False)
    batch3_dispositions(data)
    rao4a_dispositions(data, mappings, tracked)
    m2_moves(data, tracked)
    unresolved = [row["source"] for row in data["inventory"] if row["component"] == "review"]
    print(f"RAO ownership: PASS ({len(tracked)} tracked source/entrypoint files; {len(closure)} Bootstrap inputs; "
          f"{len(required)} known product-capable scripts; {len(unresolved)} migration holds)")
    for path in unresolved:
        print("MIGRATION_HOLD:", path)

def batch2_regression(batch, *, run_cloud=True):
    # Never execute provisioners, remote observers or HIL tools here. Check the
    # actual implementations and fixed wrappers, then use existing hosted tests
    # for their behavior. The Cloud test below uses only temporary fake tools.
    for mapping in batch["mappings"]:
        old, new = mapping["legacy"], mapping["canonical"]
        for path in ((new,) if mapping.get("retired", False) else (old, new)):
            if path.endswith(".py"):
                compile(text(path), path, "exec")
            elif path.endswith(".cjs"):
                # Existing runtime contract exercises the Node module behavior.
                require(bool(text(path).strip()), "empty JavaScript source: " + path)
            else:
                subprocess.run(["bash", "-n", str(ROOT / path)], check=True, timeout=5)
            require((ROOT / path).stat().st_mode & 0o777 == int(mapping["mode"][-3:], 8),
                    "entrypoint mode mismatch: " + path)
        if mapping.get("retired", False):
            continue
        source = text(old)
        if old.endswith(".py"):
            expected = ('#!/usr/bin/env python3\n'
                        '"""Fixed legacy entrypoint for the same-checkout engineering implementation."""\n'
                        'from pathlib import Path as _Path\n\n'
                        f'_canonical = _Path(__file__).resolve().parents[1] / "{new}"\n'
                        '__file__ = str(_canonical)\n'
                        'exec(compile(_canonical.read_bytes(), __file__, "exec"))\n')
        elif old.endswith(".cjs"):
            expected = ('"use strict";\n'
                        '// Fixed legacy entrypoint for the same-checkout engineering implementation.\n'
                        f'module.exports = require("../{new}");\n')
        else:
            expected = ('#!/usr/bin/env bash\n'
                        '# RAO-3A-2: fixed legacy entrypoint, same-checkout implementation.\n'
                        'set -Eeuo pipefail\n'
                        'script_path="$(readlink -f "${BASH_SOURCE[0]}")"\n'
                        'repo="$(cd "$(dirname "$script_path")/.." && pwd)"\n'
                        f'exec bash "$repo/{new}" "$@"\n')
        require(source == expected, "compatibility entrypoint changed: " + old)
    retired = {mapping["legacy"] for mapping in batch["mappings"] if mapping.get("retired", False)}
    active_count = len(batch["mappings"]) - len(retired)
    for route in batch["routing"]:
        source = text(route["workflow"])
        for old, new in route["pairs"]:
            old_count, new_count = source.count(f'- "{old}"'), source.count(f'- "{new}"')
            matching = [mapping["legacy"] for mapping in batch["mappings"]
                        if fnmatchcase(mapping["legacy"], old)]
            retired_route = bool(matching) and all(path in retired for path in matching)
            require(new_count > 0 and (old_count == 0 if retired_route else old_count == new_count),
                    "canonical trigger parity missing: " + new)
    # The legacy Work Order deliberately continues to name the real, unmoved
    # login helper. Do not substitute a wrapper into its source allowance.
    order = json.loads(text("specs/engineering-dispatch/work-orders/hil-a2-cpu-only-r1.json"))
    require("scripts/plasma-codex-z2-login.py" in order["scope"]["allow_repo_paths"],
            "HIL A2 source allowance changed; review migration hold")
    if run_cloud:
        cloud_regression(batch["mappings"])
        print(f'RAO-3A-2: {active_count} fixed entrypoints, {len(retired)} retired, syntax, modes, routing and Cloud fixture PASS')
    else:
        for mapping in batch["mappings"]:
            if mapping.get("retired", False) or mapping.get("acceptance") == "existing offline module tests":
                continue  # Never invoke native inspection or resource operations here.
            def help_result(relative):
                result = subprocess.run([sys.executable, "-B", str(ROOT / relative), "--help"],
                                        cwd=ROOT, capture_output=True, timeout=10)
                return result.returncode, result.stdout, result.stderr
            legacy, canonical = help_result(mapping["legacy"]), help_result(mapping["canonical"])
            require(legacy == canonical and legacy[0] == 0 and not legacy[2],
                    "offline CLI help parity: " + mapping["legacy"])
        print(f'{batch["id"]}: {active_count} fixed entrypoints, {len(retired)} retired, syntax, modes, routing and applicable CLI help PASS')


def batch3_dispositions(data):
    batch = data["migration"]["batch3"]
    moved = {m["legacy"] for m in batch["mappings"]}
    retained = {m["source"] for m in batch["retained"]}
    deferred = {m["source"] for m in data["migration"]["batch2"]["deferred"]}
    require(not moved & retained and moved | retained == deferred and len(deferred) == 29,
            "RAO-3A-3 disposition coverage mismatch")
    rows = {m["source"]: m for m in data["inventory"]}
    for item in batch["retained"]:
        source = item["source"]
        require(not rows[source].get("entrypoint_kind") and item["reason"] and
                item["disposition"] == "retain-current-source", "invalid retained source: " + source)
        # Historical audit identity, not a version allowlist. Future approved
        # functional changes are not blocked merely because source bytes change.
        require(re.fullmatch("[0-9a-f]{40}", item["baseline_blob_sha"]) is not None,
                "missing retained baseline evidence: " + source)
        require((ROOT / source).is_file() and not (ROOT / source).is_symlink(),
                "retained source missing: " + source)
    print(f"RAO-3A-3 disposition coverage: {len(moved)} moved + {len(retained)} retained = {len(deferred)}")


def rao4a_dispositions(data, mappings, tracked):
    # Historical migration records remain intact; this is descriptive coverage,
    # not an execution allowlist, a source-version pin or another approval gate.
    review = data["migration"]["rao4a"]
    original = {item["source"] for item in data["migration"]["batch3"]["retained"]}
    all_wrappers = {item["legacy"] for item in mappings}
    retired = {item["legacy"] for item in mappings if item.get("retired", False)}
    # RAO M2-06 supersedes some RAO-4A retentions; keep the record, exclude it from active coverage.
    superseded = {item["source"] for item in review["retained"] if item.get("superseded")}
    require(superseded <= retired, "superseded RAO-4A entry is not a retired wrapper")
    retained = [item for item in review["retained"] if not item.get("superseded")]
    paths = {item["source"] for item in retained}
    require(len(all_wrappers) == 36 and len(original) == 15 and not all_wrappers & original,
            "RAO-4A baseline coverage mismatch")
    require(len(paths) == len(retained) and paths == (all_wrappers - retired) | original
            and not paths & retired, "RAO-4A incomplete or duplicate disposition")
    require(not retired & tracked and paths <= tracked,
            "RAO-4A retired/retained path drift")
    for item in retained:
        require(item["kind"] == ("original" if item["source"] in original else "compatibility")
                and all(item.get(key) for key in ("constraint", "reason", "removal_boundary")),
                "RAO-4A missing retention evidence: " + item["source"])
    print(f"RAO-4A disposition coverage: {len(retired)} retired wrappers + "
          f"{len(paths - original)} retained entrypoints + {len(original)} original sources = "
          f"{len(all_wrappers | original)}")


def m2_moves(data, tracked):
    # RAO M2 relocations are direct git renames: no wrapper may stay behind and the
    # canonical file must be inventoried under the same component (anti-resurrection).
    m2 = data["migration"]["m2"]
    rows = {row["source"]: row for row in data["inventory"]}
    legacy = [move["legacy"] for move in m2["moves"]]
    require(len(legacy) == len(set(legacy)), "duplicate RAO M2 move")
    for move in m2["moves"]:
        old, new = move["legacy"], move["canonical"]
        require(old not in tracked and not (ROOT / old).exists() and not (ROOT / old).is_symlink(),
                "RAO M2 legacy path resurrected: " + old)
        require(new in rows and not rows[new].get("entrypoint_kind") and (ROOT / new).is_file(),
                "RAO M2 canonical source not inventoried: " + new)
    for old in m2.get("retired_dormant_sources", {}):
        require(old not in tracked and not (ROOT / old).exists() and
                not (ROOT / old.replace("scripts/ci/", "catalog/tools/")).exists(),
                "RAO M2 retired dormant source resurrected: " + old)
    print(f"RAO M2 relocations: {len(legacy)} direct moves, "
          f"{len(m2.get('retired_dormant_sources', {}))} dormant sources retired, no legacy entrypoints")
    pl_platforms(m2["pl_platforms"])


def pl_platforms(spec):
    # M2-DR-01: a platform directory holds only that platform's board profile and XDC;
    # shared RTL/IP is never copied into it and the retired shared constraints root stays gone.
    tracked = {p for p in subprocess.check_output(["git", "ls-files", "-z", "--", "pl"], cwd=ROOT)
               .decode().split("\0") if p}
    for old in spec["retired_paths"]:
        require(not any(path.startswith(old) for path in tracked) and not (ROOT / old).exists(),
                "PL retired platform path resurrected: " + old)
    selector = text(spec["selector"])
    for root, platform in spec["platforms"].items():
        profile = platform["profile"]
        require(profile in tracked and profile.startswith(root + "/constraints/"),
                "PL platform profile missing: " + profile)
        require(f"part {platform['part']} " in text(profile), "PL platform part mismatch: " + profile)
        require(f"{platform['target']} {root.rsplit('/', 1)[1]}" in selector,
                "PL platform not selected by " + spec["selector"] + ": " + root)
        owned = [path for path in tracked if path.startswith(root + "/")]
        stray = [path for path in owned if not path.startswith(root + "/constraints/")
                 or not path.endswith((".xdc", ".tcl"))]
        require(not stray, "PL platform directory holds shared or non-constraint sources: " + ", ".join(stray))
    print(f"RAO M2 PL platforms: {', '.join(spec['platforms'])} constraints only; RTL shared")


def cloud_regression(mappings):
    # Full setup/maintenance/test CLI equivalence without real package installs,
    # external commands, SWPC, devices or network. All inputs are temporary.
    with tempfile.TemporaryDirectory(prefix="rao-cloud-") as td:
        root = Path(td) / "checkout"
        outside = Path(td)
        bin_dir = outside / "bin"
        bin_dir.mkdir()
        log = outside / "calls"
        fixture = '#!/usr/bin/env bash\nprintf "%s|%s|%s\\n" "${0##*/}" "$PWD" "$*" >> "$RAO_CLOUD_LOG"\n'
        for name in ("fake-python", "node", "npm"):
            path = bin_dir / name
            path.write_text(fixture, encoding="utf-8")
            path.chmod(0o755)
        python = root / "software/python/.venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text(fixture, encoding="utf-8")
        python.chmod(0o755)
        vinext = root / "controller/web/node_modules/.bin/vinext"
        vinext.parent.mkdir(parents=True)
        vinext.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        vinext.chmod(0o755)
        tests = root / "scripts/tests"
        tests.mkdir(parents=True)
        for name in ("test-repository-secret-safety.sh", "test-plasmactl-config.sh"):
            (tests / name).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        cloud = [row for row in mappings if "/cloud/" in row["canonical"] and not row.get("retired", False)]
        for row in cloud:
            for relative in (row["legacy"], row["canonical"]):
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / relative, path)
        env = dict(os.environ, PATH=str(bin_dir) + ":/usr/bin:/bin",
                   PLASMA_CLOUD_PYTHON="fake-python", RAO_CLOUD_LOG=str(log))
        for row in cloud:
            def run(relative):
                log.write_text("", encoding="utf-8")
                result = subprocess.run(["bash", str(root / relative)], cwd=outside,
                                        env=env, capture_output=True, timeout=15)
                return result.returncode, result.stdout, result.stderr, log.read_text()
            legacy, canonical = run(row["legacy"]), run(row["canonical"])
            require(legacy == canonical and legacy[0] == 0 and not legacy[2],
                    "Cloud compatibility regression: " + row["legacy"])
            require(str(root / "controller/web") + "|" in legacy[3],
                    "Cloud Web cwd drift")
            if row["legacy"].endswith("test.sh"):
                require(str(root) + "|-m pytest -q software/python/tests pl/tests" in legacy[3],
                        "Cloud pytest cwd drift")
            else:
                require(str(root / "software/python") + "[dev]" in legacy[3],
                        "Cloud Python project path drift")


def pilot_regression():
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    registry = json.loads(text("specs/engineering-dispatch/development-tasks-v1.json"))
    # Read the pinned expected byte-stream identities from the existing registry.
    tasks = registry["tasks"]
    mappings = data["migration"]["pilot"]["mappings"]
    for mapping in mappings:
        old, new = mapping["legacy"], mapping["canonical"]
        if mapping.get("retired", False):
            if new.endswith("local-ai-harness"):
                subprocess.run(["bash", "scripts/tests/test-local-ai-harness.sh", str(ROOT / new)],
                               cwd=ROOT, check=True, timeout=60)
            continue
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
