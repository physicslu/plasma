#!/usr/bin/env python3
"""Catalog source delta: conservative family staging selection and exact migration parity."""
from __future__ import annotations

import argparse
import ast
import csv
import hashlib
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
from fnmatch import fnmatchcase
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = "data/device-catalog/production/icpn-v1-manifest.json"
QUALIFICATION_INDEX = "data/device-catalog/qualification/manifest.json"
FAMILIES = ("STM32F3", "STM32F7", "STM32G4", "STM32L4", "STM32L0", "STM32H7")

# Explicitly reviewed family-owned staging inputs, not prefix matching.
# Only entries for active FAMILIES participate; shared engine, aggregate
# receipts, source code, workflows, and unclassified inputs stay conservative.
FAMILY_EVIDENCE = {
    "STM32F3": (
        "data/ic-support/research/stm32f3-qualification-candidates-v1.json",
        "data/ic-support/research/stm32f3-review-lock-v1.json",
        "data/ic-support/test_stm32f3_qualification_staging.py",
    ),
    "STM32F7": (
        "data/ic-support/research/stm32f7-qualification-candidates-v1.json",
        "data/ic-support/test_stm32f7_qualification_staging.py",
    ),
    "STM32G4": (
        "data/ic-support/research/stm32g4-qualification-candidates-v1.json",
        "data/ic-support/test_stm32g4_qualification_staging.py",
    ),
    "STM32L4": (
        "data/ic-support/research/stm32l4-qualification-candidates-v1.json",
        "data/ic-support/test_stm32l4_qualification_staging.py",
    ),
    "STM32L0": (
        "data/ic-support/research/stm32l0-qualification-candidates-v1.json",
        "data/ic-support/test_stm32l0_qualification_staging.py",
    ),
    # #1662 uses nonstandard staging filenames; keep them explicit. The
    # active-family list and actual workflow steps are owned by its admission PR.
    "STM32H7": (
        "data/ic-support/research/stm32h7-classic-qualification-candidates-v1.json",
        "data/ic-support/research/stm32h7-single-bank-source-audit-v1.json",
        "data/ic-support/test_stm32h7_classic_qualification_staging.py",
        "data/ic-support/test_stm32h7_single_bank_source_audit.py",
        "data/ic-support/research/stm32h7-b2-smps-ldo-review-v1.json",
        "data/ic-support/test_stm32h7_b2_smps_ldo_review.py",
    ),
}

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


def select(before, after, changed, qualification_owners=None):
    """Only proven catalog data or exact family evidence inputs narrow staging. Unknown => all."""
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
        # Narrow only explicitly reviewed packet/lock/test inputs.
        staging_inputs = dict(qualification_owners or {})
        for family in FAMILIES:
            for path in FAMILY_EVIDENCE[family]:
                if path in staging_inputs or path in path_keys:
                    raise ValueError("ambiguous family evidence ownership: " + path)
                staging_inputs[path] = (("STMicroelectronics", family),)
        for path in changed - {MANIFEST}:
            if path in path_keys:
                if path in staging_inputs and set(staging_inputs[path]) != path_keys[path]:
                    raise ValueError("qualification/production ownership conflict: " + path)
                affected.update(path_keys[path])
            elif path in staging_inputs:
                affected.update(staging_inputs[path])
            else:
                raise ValueError("non-catalog-data dependency: " + path)
        # A changed manifest descriptor without a matching known file is still
        # selected; the global catalog loader separately validates actual bytes.
        return {"mode": "scoped", "affected": [list(k) for k in sorted(affected)],
                "staging": [f for f in FAMILIES if ("STMicroelectronics", f) in affected]}
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"mode": "all", "reason": str(exc), "staging": list(FAMILIES)}


def git(*args, cwd=ROOT):
    return subprocess.check_output(["git", *args], cwd=cwd, text=True)


def _qualification_resolver():
    # Also used by the staging workflow before optional project installation.
    for path in (ROOT, ROOT / "software/python"):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    from catalog.qualification.data_qualification import qualification_dependency_owners
    return qualification_dependency_owners


def _changed_status(base, head, root):
    return [line.split("\t", 1) for line in
            git("diff", "--name-status", "--no-renames", base, head, cwd=root).splitlines()]


def qualification_delta(base, head, before, after, status, root):
    changed = {item[-1] for item in status}
    resolve = _qualification_resolver()

    def snapshot(revision, owners):
        return resolve(lambda path: subprocess.check_output(
            ["git", "show", revision + ":" + path], cwd=root), set(owners))

    old, new = snapshot(base, before), snapshot(head, after)
    if any(new.get(path) != claim for path, claim in old.items()):
        raise ValueError("existing qualification dependency ownership changed")
    added_families = set(after) - set(before)
    for path, (role, owners) in new.items():
        if path not in old and role != "shared" and not set(owners) <= added_families:
            raise ValueError("unresolved new qualification owner: " + path)
    if new != old and QUALIFICATION_INDEX not in changed:
        raise ValueError("qualification inventory changed without index")
    if QUALIFICATION_INDEX in changed and new == old:
        raise ValueError("unresolved qualification index edit")
    selected = {}
    for operation, path in status:
        if path not in new or path == QUALIFICATION_INDEX:
            continue
        if operation != ("M" if path in old else "A"):
            raise ValueError("unresolved qualification dependency status")
        role, owners = new[path]
        if role == "shared":
            raise ValueError("shared qualification dependency: " + path)
        production_owners = {key for table in (before, after) for key, (name, _) in table.items()
                             if name == path}
        if production_owners and production_owners != set(owners):
            raise ValueError("qualification/production ownership conflict: " + path)
        selected[path] = owners
    return selected


def plan(base, head, root=ROOT):
    try:
        if not re.fullmatch("[0-9a-f]{40}", base) or not re.fullmatch("[0-9a-f]{40}", head):
            raise ValueError("unresolved Git commit")
        before = json.loads(git("show", base + ":" + MANIFEST, cwd=root))
        after = json.loads(git("show", head + ":" + MANIFEST, cwd=root))
        status = _changed_status(base, head, root)
        owned = qualification_delta(base, head, descriptors(before), descriptors(after), status, root)
        return select(before, after,
                      [item[-1] for item in status if item[-1] != QUALIFICATION_INDEX], owned)
    except (ValueError, KeyError, TypeError, AttributeError, OSError, ImportError,
            subprocess.CalledProcessError) as exc:
        return {"mode": "all", "reason": str(exc), "staging": list(FAMILIES)}


def st_policy_required(result):
    """Keep ST policy checks on shared/unknown inputs; narrow only a proven foreign delta."""
    affected = result.get("affected")
    if (result.get("mode") != "scoped" or not isinstance(affected, list)
            or not affected or any(not isinstance(row, list) or len(row) != 2 for row in affected)):
        return True
    return any(row[0] == "STMicroelectronics" for row in affected)


# CIDA-C: reviewed read-only cohort tests. Their setUpClass and assertions
# bind to one exact NXP family plus its literal public-search query. Other
# modules, including aggregate NXP, Publisher and Product contracts, are
# never excluded by this map. A changed test/module/evidence file is not
# assumed to be family-local.
NXP_SELECTOR_COHORTS = (
    "K10", "S12G", "S12P", "S12XE", "S12XS",
    "MPC5602B", "MPC5602D", "MPC5603B", "MPC5604B", "MPC5604C",
    "MPC5605BK", "MPC5606BK", "MPC5607B", "MPC5746C", "MPC5748G",
)


# Reviewed exact-identity/manifest tests (no broad public Selector queries).
# All listed families own the module; negative identity probes are independent
# of the source family and must retain the module if an edited row names one.
NXP_EXACT_COHORTS = {
    "test_nxp_s32k144_l1_admission.py": (
        ("S32K144",), ("S32K144", "FS32K144HAT0MLFT_UNVERIFIED")),
    "test_nxp_s32k146_l1_admission.py": (
        ("S32K146",), ("S32K146", "FS32K146HAT0MLHT_UNVERIFIED")),
    "test_nxp_s32k148_l1_admission.py": (
        ("S32K148",), ("S32K148", "FS32K148HAT0MLQT_UNVERIFIED")),
    "test_nxp_lpc11uxx_l1_admission.py": (
        ("LPC11UXX", "LPC11U2X"), ("LPC11UXX", "LPC11U24FBD48/301,UNVERIFIED")),
}


# Existing, reviewed family modules only. A new file or an unreviewed
# dependency must not inherit ownership from a filename prefix.
NXP_ADMISSION_COUNTS = (64, 159, 54, 286, 50, 36, 17, 34, 56, 16,
                        23, 18, 23, 34, 32)
LOCAL_ADMISSION_INPUTS = {}
for _family, _count in zip(NXP_SELECTOR_COHORTS, NXP_ADMISSION_COUNTS, strict=True):
    for _path in (
        "catalog/qualification/nxp_" + _family.lower() + "_route_evidence.py",
        "catalog/tests/test_nxp_" + _family.lower() + "_l1_admission.py",
        f"data/device-catalog/research/NXP_{_family}_{_count}_L1_ADMISSION_V1.md",
    ):
        LOCAL_ADMISSION_INPUTS[_path] = ("NXP", _family)

# Reviewed manufacturer-wide modules, including aggregate counts and
# exact negative probes. New vendors may register reviewed ownership here;
# unregistered tests remain selected. Shared Registry/guard edits stay full.
VENDOR_RESEARCH_TESTS = {
    "STMicroelectronics": (
        "test_c5_host_loader_guard_v1.py",
        "test_h5_host_readback_guard_v1.py",
        "test_stm32f103_low_density_v10_candidate.py",
    ),
    "Microchip": (
        "test_microchip_pic32mx_893_l1_admission.py",
        "test_microchip_saml1x_route_evidence.py",
    ),
}
# Existing Microchip route adapters are family-local, but their common
# admission guard is deliberately NOT classified as local.
LOCAL_ADMISSION_INPUTS.update({
    "catalog/qualification/microchip_pic32mx_route_evidence.py": ("Microchip", "PIC32MX"),
    "catalog/tests/test_microchip_pic32mx_893_l1_admission.py": ("Microchip", "PIC32MX"),
    "catalog/qualification/microchip_saml1x_route_evidence.py": ("Microchip", "SAML1X"),
    "catalog/tests/test_microchip_saml1x_route_evidence.py": ("Microchip", "SAML1X"),
})


# Inspected Product modules: STM32-specific exact/negative search and
# record metadata assertions. Phase43d/g and mixed/global API tests remain
# active. Some older phase modules also assert a minimum global count;
# actual before/after visible and raw counts must not decrease.
ST_PRODUCT_TESTS = (
    "test_device_catalog_stm32c5.py",
    "test_device_catalog_stm32f2.py",
    "test_device_catalog_stm32f3.py",
    "test_device_catalog_stm32f7.py",
    "test_device_catalog_stm32h5.py",
    "test_device_catalog_stm32n6.py",
    "test_device_catalog_stm32wb0.py",
    "test_device_catalog_stm32wl3.py",
    "test_device_catalog_phase42aa.py",
    "test_device_catalog_phase42ac.py",
    "test_device_catalog_phase42ae.py",
    "test_device_catalog_phase42ag.py",
    "test_device_catalog_phase42ai.py",
    "test_device_catalog_phase42aj.py",
    "test_device_catalog_phase42ak.py",
    "test_device_catalog_phase42i.py",
    "test_device_catalog_phase42k.py",
    "test_device_catalog_phase42l.py",
    "test_device_catalog_phase42m.py",
    "test_device_catalog_phase42n.py",
    "test_device_catalog_phase42p.py",
    "test_device_catalog_phase42q.py",
    "test_device_catalog_phase42t.py",
    "test_device_catalog_phase42u.py",
    "test_device_catalog_phase42v.py",
    "test_device_catalog_phase42x.py",
    "test_device_catalog_phase42z.py",
)


def import_signature(source):
    return sorted(ast.dump(node, include_attributes=False)
                  for node in ast.walk(ast.parse(source))
                  if isinstance(node, (ast.Import, ast.ImportFrom)))


def verified_delta_rows(revision, path, descriptor, key, root):
    """Bind exact Git bytes, parsed identities and row count to the manifest."""
    import io

    raw = subprocess.check_output(["git", "show", revision + ":" + path], cwd=root)
    if (hashlib.sha256(raw).hexdigest() != descriptor["sha256"]
            or hashlib.sha1(f"blob {len(raw)}\0".encode() + raw,
                            usedforsecurity=False).hexdigest() != descriptor["git_blob_sha"]):
        raise ValueError("source digest mismatch: " + path)
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8")), strict=True)
    fields = ("manufacturer", "family", "icpn", "series", "base_device", "package")
    header = reader.fieldnames or ()
    if not set(fields).issubset(header) or len(header) != len(set(header)):
        raise ValueError("unrecognized source schema")
    rows = []
    seen = set()
    for row in reader:
        if None in row or any(value is None for value in row.values()):
            raise ValueError("malformed source row: " + path)
        values = tuple(row[f].strip() for f in fields)
        if values[:2] != key or not all(values[:5]):
            raise ValueError("source row does not match family descriptor")
        identity = (values[0].casefold(), values[2].casefold())
        if identity in seen:
            raise ValueError("duplicate exact source identity")
        seen.add(identity)
        rows.append((identity, (json.dumps(row, sort_keys=True), " ".join(values).casefold())))
    if len(rows) != descriptor["row_count"]:
        raise ValueError("source row count mismatch: " + path)
    return rows


def research_pytest_plan(base, head, root=ROOT):
    """Select verified exact source changes and reviewed Family-local inputs.

    Unknown paths, deletions, changed imports, shared code and unreviewed
    evidence stay full. Projection equality and an accepted receipt are still
    required before any test is excluded.
    """
    try:
        if not all(re.fullmatch("[0-9a-f]{40}", rev) for rev in (base, head)):
            raise ValueError("unresolved Git commit")
        before_manifest = json.loads(git("show", base + ":" + MANIFEST, cwd=root))
        after_manifest = json.loads(git("show", head + ":" + MANIFEST, cwd=root))
        before, after = descriptors(before_manifest), descriptors(after_manifest)
        status = _changed_status(base, head, root)
        if not status or any(len(item) != 2 or item[0] not in ("M", "A") for item in status):
            raise ValueError("deleted/renamed/unresolved input")
        operations = {path: op for op, path in status}
        changed = {item[1] for item in status}
        qualified = qualification_delta(base, head, before, after, status, root)
        local_owners = {path: (owner,) for path, owner in LOCAL_ADMISSION_INPUTS.items()}
        production_paths = {path for table in (before, after) for path, _ in table.values()}
        for path, owners in qualified.items():
            if path in local_owners:
                raise ValueError("overlapping qualification/admission ownership: " + path)
            if path not in production_paths:
                local_owners[path] = owners
        local = changed & local_owners.keys()
        for path in local:
            if path not in qualified and operations[path] != "M":
                raise ValueError("unresolved local input status: " + path)
            if path.endswith(".py") and import_signature(git("show", base + ":" + path, cwd=root)) != import_signature(git("show", head + ":" + path, cwd=root)):
                raise ValueError("family Python dependencies changed: " + path)
        result = select(before_manifest, after_manifest, changed - local - {QUALIFICATION_INDEX}, qualified)
        if result["mode"] != "scoped" or not set(before) <= set(after):
            raise ValueError("shared dependency or removed family")
        data_affected = {tuple(key) for key in result["affected"]}
        affected = data_affected | {key for path in local for key in local_owners[path]}
        if not affected:
            raise ValueError("no resolved family delta")
        allowed = set(local)
        if data_affected:
            allowed.add(MANIFEST)
        changed_rows = []
        changed_identities = set()
        exact_affected = set()
        for key in affected:
            new_path, new_descriptor = after[key]
            old_path, old_descriptor = before.get(key, (new_path, None))
            if old_path != new_path or not new_path.endswith(".csv"):
                raise ValueError("source moved or non-CSV")
            if key in data_affected:
                if old_descriptor == new_descriptor or new_path not in changed or operations[new_path] != ("M" if key in before else "A"):
                    raise ValueError("delta not bound to updated descriptor and source")
                allowed.add(new_path)
            elif old_descriptor != new_descriptor:
                raise ValueError("unresolved family descriptor delta")
            old_rows = dict(verified_delta_rows(base, old_path, old_descriptor, key, root)) if old_descriptor else {}
            new_rows = dict(verified_delta_rows(head, new_path, new_descriptor, key, root))
            if not old_rows.keys() <= new_rows.keys():
                raise ValueError("removed exact source identity")
            delta = {identity for identity, searchable in new_rows.items()
                     if old_rows.get(identity) != searchable}
            if any(key in local_owners[path] for path in local):
                delta = set(new_rows)
            exact_affected.update(delta)
            changed_identities.update(delta)
            changed_rows.extend(new_rows[identity][1] for identity in delta)
            changed_rows.extend(old_rows[identity][1] for identity in delta if identity in old_rows)
        if QUALIFICATION_INDEX in changed:
            allowed.add(QUALIFICATION_INDEX)
        if changed != allowed:
            raise ValueError("shared or unreviewed input changed")
        # Restrict exclusions to NXP cohorts with an exact family contract.
        # Even an unrelated family can alter the broad public query if its
        # identity/taxonomy contains the same tokens. Keep that cohort in this case.
        ignored = []
        for family in NXP_SELECTOR_COHORTS:
            if ("NXP", family) in affected:
                continue
            tokens = ("nxp", family.casefold())
            if any(all(t in row for t in tokens) for row in changed_rows):
                continue
            test = "catalog/tests/test_nxp_" + family.lower() + "_l1_admission.py"
            if not (root / test).is_file():
                raise ValueError("reviewed test missing: " + test)
            ignored.append(test)
        for name, (families, negative_icpns) in NXP_EXACT_COHORTS.items():
            if any(("NXP", family) not in before for family in families):
                raise ValueError("reviewed family missing: " + name)
            if any(("NXP", family) in affected for family in families):
                continue
            if any(("nxp", icpn.casefold()) in changed_identities for icpn in negative_icpns):
                continue
            test = "catalog/tests/" + name
            if not (root / test).is_file():
                raise ValueError("reviewed test missing: " + test)
            ignored.append(test)
        foreign = []
        affected_vendors = {vendor for vendor, _ in affected}
        for owner, names in VENDOR_RESEARCH_TESTS.items():
            if owner in affected_vendors:
                continue
            # ST backend candidate registry contains unqualified family probes.
            # A foreign STM32 taxonomy must keep those tests selected.
            if owner == "STMicroelectronics" and any("stm32" in row for row in changed_rows):
                continue
            for name in names:
                test = "catalog/tests/" + name
                if not (root / test).is_file():
                    raise ValueError("reviewed foreign test missing: " + test)
                foreign.append(test)
        product = []
        # Search is cross-manufacturer; a foreign row can match an ST probe
        # through its identity or taxonomy. Retain all ST tests in that case.
        if (not qualified and all(vendor != "STMicroelectronics" for vendor, _ in affected)
                and not any("stm32" in row for row in changed_rows)):
            for name in ST_PRODUCT_TESTS:
                path = "software/python/tests/" + name
                if not (root / path).is_file():
                    raise ValueError("reviewed Product test missing: " + path)
                product.append(path)
        return {"mode": "scoped", "affected": [list(key) for key in sorted(affected)],
                "exact_affected": [list(key) for key in sorted(exact_affected)],
                "ignore": ignored, "foreign_ignore": foreign, "product_candidates": product}
    except (ValueError, KeyError, TypeError, AttributeError, OSError, ImportError, csv.Error,
            SyntaxError, subprocess.CalledProcessError) as exc:
        return {"mode": "all", "reason": str(exc), "ignore": []}


def qualification_routing_self_test(manifest, claims):
    paths = {path for path in claims} | {MANIFEST, QUALIFICATION_INDEX}
    paths.update(path for key, (path, _) in descriptors(manifest).items()
                 if any(key in owners for _, owners in claims.values()))
    with tempfile.TemporaryDirectory(prefix="plasma-qualification-routing-") as directory:
        root = Path(directory)
        git("init", "-q", cwd=root)
        git("config", "user.name", "Catalog Delta Test", cwd=root)
        git("config", "user.email", "catalog-delta@example.invalid", cwd=root)
        for rel in paths:
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / rel).read_bytes())

        def snapshot(description):
            git("add", "-A", cwd=root)
            git("commit", "-qm", description, cwd=root)
            return git("rev-parse", "HEAD", cwd=root).strip()

        base = snapshot("existing reviewed qualification inputs")
        shared = root / "release/plasma-openocd-engine.json"
        shared.write_bytes(shared.read_bytes() + b" ")
        shared_head = snapshot("shared engine bytes change")
        assert plan(base, shared_head, root)["mode"] == "all"
        git("reset", "--hard", base, cwd=root)
        multi_path = "data/device-catalog/qualification/nxp/lpc11ux.json"
        multi = root / multi_path
        rows = json.loads(multi.read_bytes())
        multi.write_text(json.dumps(rows))
        head = snapshot("same reviewed multi-family descriptor owners")
        assert plan(base, head, root)["affected"] == [["NXP", "LPC11U2X"], ["NXP", "LPC11UXX"]]
        selected = research_pytest_plan(base, head, root)
        # Staging is resolvable. Research still refuses exclusions when the fixture
        # lacks the real reviewed test inventory.
        assert selected["mode"] == "all"
        (root / rows["packet"]).write_bytes((root / rows["packet"]).read_bytes() + b" ")
        fail = snapshot("broken packet lock")
        assert plan(head, fail, root)["mode"] == "all"
        git("reset", "--hard", head, cwd=root)
        (root / rows["packet"]).unlink()
        deleted = snapshot("removed packet")
        assert plan(head, deleted, root)["mode"] == "all"
        git("reset", "--hard", head, cwd=root)
        index = root / QUALIFICATION_INDEX
        content = json.loads(index.read_bytes())
        row = next(row for row in content["families"] if "additional_families" in row)
        row["additional_families"].append(row["family"])
        index.write_text(json.dumps(content))
        ownership_moved = snapshot("ambiguous owner/index")
        assert plan(head, ownership_moved, root)["mode"] == "all"
    print("DQ_MANIFEST_DEPENDENCY_ROUTING_PASS")


def self_test():
    import copy
    m = json.loads((ROOT / MANIFEST).read_text())
    src = descriptors(m)
    st = ("STMicroelectronics", "STM32F3")
    nxp = ("NXP", "S12XE")
    assert st in src and nxp in src
    dq = _qualification_resolver()(lambda name: (ROOT / name).read_bytes(), set(src))
    for path, (role, owners) in dq.items():
        if role != "shared":
            assert select(m, m, [path], {path: owners})["affected"] == [list(owner) for owner in owners]
    assert dq["data/device-catalog/qualification/nxp/lpc11ux.json"][1] == (
        ("NXP", "LPC11U2X"), ("NXP", "LPC11UXX"))
    qualification_routing_self_test(m, dq)
    for path in ("catalog/qualification/data_qualification.py",
                 "data/device-catalog/qualification/manifest.json",
                 "data/device-catalog/qualification/nxp/unknown.json"):
        assert select(m, m, [path])["mode"] == "all"
    other = copy.deepcopy(m)
    next(x for x in other["sources"] if (x["manufacturer"], x["family"]) == nxp)["row_count"] += 1
    assert select(m, other, [MANIFEST, src[nxp][0]])["staging"] == []
    assert not st_policy_required(select(m, other, [MANIFEST, src[nxp][0]]))
    assert select(m, m, [src[st][0]])["staging"] == ["STM32F3"]
    assert st_policy_required(select(m, m, [src[st][0]]))
    microchip = next(key for key in src if key[0] == "Microchip")
    assert not st_policy_required(select(m, m, [src[microchip][0]]))
    assert st_policy_required(select(m, m, ["unclassified-source"]))
    assert st_policy_required({"mode": "scoped"})
    assert st_policy_required({"mode": "scoped", "affected": []})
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
    for family in FAMILIES:
        for evidence_path in FAMILY_EVIDENCE[family]:
            assert select(m, m, [evidence_path])["staging"] == [family]
            assert select(m, m, [evidence_path, "catalog/qualification/programming_qualification.py"])["staging"] == list(FAMILIES)
    assert select(m, m, [*FAMILY_EVIDENCE["STM32F3"], *FAMILY_EVIDENCE["STM32G4"]])["staging"] == ["STM32F3", "STM32G4"]
    assert select(m, m, list(FAMILY_EVIDENCE["STM32H7"]))["staging"] == ["STM32H7"]
    # Engine receipts can affect multiple routes and are not family packets.
    assert select(m, m, ["release/openocd-qualification/engine-evidence-v1.json"])["mode"] == "all"
    assert select(m, m, ["data/ic-support/test_stm32unknown_qualification_staging.py"])["mode"] == "all"
    # Exercise real Git diff/manifest selection without touching the live catalog.
    # The fixture measures selected staging checks, not runner-time savings.
    with tempfile.TemporaryDirectory(prefix="plasma-catalog-delta-") as directory:
        root = Path(directory)
        git("init", "-q", cwd=root)
        git("config", "user.name", "Catalog Delta Test", cwd=root)
        git("config", "user.email", "catalog-delta@example.invalid", cwd=root)
        manifest_path = root / MANIFEST
        manifest_path.parent.mkdir(parents=True)
        manifest_path.write_text(json.dumps(m))
        empty_index = root / QUALIFICATION_INDEX
        empty_index.parent.mkdir(parents=True)
        empty_index.write_text(json.dumps({"schema_version": 1, "families": []}))
        for key in (nxp, st):
            path = root / src[key][0]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture\n")
        git("add", ".", cwd=root)
        git("commit", "-qm", "baseline", cwd=root)
        base = git("rev-parse", "HEAD", cwd=root).strip()
        manifest_path.write_text(json.dumps(other))
        (root / src[nxp][0]).write_text("fixture\nnew-row\n")
        git("add", ".", cwd=root)
        git("commit", "-qm", "NXP-only catalog delta", cwd=root)
        nxp_head = git("rev-parse", "HEAD", cwd=root).strip()
        nxp_plan = plan(base, nxp_head, root)
        assert nxp_plan["mode"] == "scoped" and nxp_plan["staging"] == []
        (root / src[st][0]).write_text("fixture\nchanged\n")
        git("add", ".", cwd=root)
        git("commit", "-qm", "ST-only catalog delta", cwd=root)
        st_head = git("rev-parse", "HEAD", cwd=root).strip()
        st_plan = plan(nxp_head, st_head, root)
        assert st_plan["mode"] == "scoped" and st_plan["staging"] == ["STM32F3"]
        (root / "shared-dependency").write_text("changed\n")
        git("add", ".", cwd=root)
        git("commit", "-qm", "unknown dependency", cwd=root)
        shared_head = git("rev-parse", "HEAD", cwd=root).strip()
        shared_plan = plan(st_head, shared_head, root)
        assert shared_plan["mode"] == "all" and shared_plan["staging"] == list(FAMILIES)
        # Real Git evidence-only, mixed-family, and shared-input comparisons.
        git("reset", "--hard", base, cwd=root)
        packet = root / FAMILY_EVIDENCE["STM32F7"][0]
        packet.parent.mkdir(parents=True, exist_ok=True)
        packet.write_text("fixture packet")
        git("add", ".", cwd=root)
        git("commit", "-qm", "F7 evidence only", cwd=root)
        evidence_head = git("rev-parse", "HEAD", cwd=root).strip()
        assert plan(base, evidence_head, root)["staging"] == ["STM32F7"]
        lock = root / FAMILY_EVIDENCE["STM32F3"][1]
        lock.write_text("fixture lock")
        git("add", ".", cwd=root)
        git("commit", "-qm", "F3 lock plus F7 evidence", cwd=root)
        mixed_head = git("rev-parse", "HEAD", cwd=root).strip()
        assert plan(base, mixed_head, root)["staging"] == ["STM32F3", "STM32F7"]
        packet.unlink()
        git("add", "-A", cwd=root)
        git("commit", "-qm", "Remove F7 packet", cwd=root)
        deleted_head = git("rev-parse", "HEAD", cwd=root).strip()
        assert plan(mixed_head, deleted_head, root)["staging"] == ["STM32F7"]
        # Research selection tests use real Git source and descriptor changes.
        # Existing staging synthetic CSVs deliberately lack canonical columns;
        # create a separate well-formed fixture with one exact family.
        git("reset", "--hard", base, cwd=root)
        for family in NXP_SELECTOR_COHORTS:
            test = root / ("catalog/tests/test_nxp_" + family.lower() + "_l1_admission.py")
            test.parent.mkdir(parents=True, exist_ok=True)
            test.write_text("# reviewed cohort fixture\n")
        for name in NXP_EXACT_COHORTS:
            (root / "catalog/tests" / name).write_text("# reviewed exact fixture\n")
        for names in VENDOR_RESEARCH_TESTS.values():
            for name in names:
                (root / "catalog/tests" / name).write_text("# reviewed foreign fixture\n")
        for name in ST_PRODUCT_TESTS:
            test = root / "software/python/tests" / name
            test.parent.mkdir(parents=True, exist_ok=True)
            test.write_text("# reviewed Product fixture\n")
        route = root / "catalog/qualification/nxp_s12xe_route_evidence.py"
        route.parent.mkdir(parents=True, exist_ok=True)
        route.write_text("import hashlib\nCOUNT = 1\n")
        evidence = root / "data/device-catalog/research/NXP_S12XE_286_L1_ADMISSION_V1.md"
        evidence.write_text("historical evidence\n")
        csv_path = root / src[nxp][0]
        header = "manufacturer,family,icpn,series,base_device,package\n"
        csv_path.write_text(header + "NXP,S12XE,EXACT1,S12XE,BASE1,QFP\n")
        clean = copy.deepcopy(m)
        descriptor = next(x for x in clean["sources"] if (x["manufacturer"], x["family"]) == nxp)
        lpc_key = ("NXP", "LPC11U2X")
        lpc_path = root / src[lpc_key][0]
        lpc_path.write_text(header + "NXP,LPC11U2X,LPC1,LPC11U2X,BASE1,QFP\n")
        lpc_descriptor = next(x for x in clean["sources"]
                              if (x["manufacturer"], x["family"]) == lpc_key)

        def bind_descriptor(path=csv_path, item=descriptor):
            raw = path.read_bytes()
            item["row_count"] = len(raw.splitlines()) - 1
            item["sha256"] = hashlib.sha256(raw).hexdigest()
            item["git_blob_sha"] = hashlib.sha1(
                f"blob {len(raw)}".encode() + bytes([0]) + raw,
                usedforsecurity=False).hexdigest()
            manifest_path.write_text(json.dumps(clean))
        # Existing foreign families and a hypothetical registered-source
        # manufacturer share the identical manifest-bound Git path.
        foreign_keys = (st, ("Microchip", "PIC32MX"), ("FutureVendor", "FutureFamily"))
        foreign_paths = {}
        for key in foreign_keys:
            if key in src:
                path = root / src[key][0]
                item = next(x for x in clean["sources"] if (x["manufacturer"], x["family"]) == key)
            else:
                item = dict(descriptor, manufacturer=key[0], family=key[1],
                            path="../research/future-family.csv")
                clean["sources"].append(item)
                path = root / "data/device-catalog/research/future-family.csv"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(header + f"{key[0]},{key[1]},FOREIGN1,{key[1]},BASE1,QFP\n")
            foreign_paths[key] = (path, item)
            bind_descriptor(path, item)
        bind_descriptor(lpc_path, lpc_descriptor)
        bind_descriptor()
        git("add", ".", cwd=root)
        git("commit", "-qm", "Research selection baseline", cwd=root)
        research_base = git("rev-parse", "HEAD", cwd=root).strip()
        csv_path.write_text(header + "NXP,S12XE,EXACT1,S12XE,BASE1,QFP\nNXP,S12XE,EXACT2,S12XE,BASE2,QFP\n")
        bind_descriptor()
        git("add", ".", cwd=root)
        git("commit", "-qm", "S12XE isolated delta", cwd=root)
        research_head = git("rev-parse", "HEAD", cwd=root).strip()
        research = research_pytest_plan(research_base, research_head, root)
        assert research["mode"] == "scoped" and len(research["ignore"]) == 18, research
        assert research["exact_affected"] == [["nxp", "exact2"]], research
        assert not any("s12xe" in path for path in research["ignore"])
        assert len(research["foreign_ignore"]) == 5
        # Representative in-place admission: CSV, manifest, existing route
        # Python, existing evidence and its test change in the same transaction.
        route.write_text("import hashlib\nCOUNT = 2\n")
        evidence.write_text("updated evidence\n")
        (root / "catalog/tests/test_nxp_s12xe_l1_admission.py").write_text("# updated reviewed cohort fixture\n")
        git("add", ".", cwd=root)
        git("commit", "-qm", "family Python and evidence delta", cwd=root)
        local_head = git("rev-parse", "HEAD", cwd=root).strip()
        local = research_pytest_plan(research_base, local_head, root)
        assert local["mode"] == "scoped" and local["affected"] == [list(nxp)], local
        assert len(local["ignore"]) == 18 and len(local["foreign_ignore"]) == 5
        assert len(local["product_candidates"]) == len(ST_PRODUCT_TESTS)
        # A cross-vendor query collision keeps Product STM32 probes.
        csv_path.write_text(csv_path.read_text() + "NXP,S12XE,STM32F103C8T6,S12XE,BASE3,QFP\n")
        bind_descriptor()
        git("add", ".", cwd=root)
        git("commit", "-qm", "cross-vendor ST search collision", cwd=root)
        collision_head = git("rev-parse", "HEAD", cwd=root).strip()
        collision = research_pytest_plan(research_base, collision_head, root)
        assert collision["mode"] == "scoped" and not collision["product_candidates"], collision
        git("reset", "--hard", local_head, cwd=root)
        bind_descriptor()
        python_only = research_pytest_plan(research_head, local_head, root)
        assert python_only["mode"] == "scoped", python_only
        route.write_text("import hashlib\nimport os\nCOUNT = 2\n")
        git("add", ".", cwd=root)
        git("commit", "-qm", "unreviewed imports", cwd=root)
        assert research_pytest_plan(research_base, git("rev-parse", "HEAD", cwd=root).strip(), root)["mode"] == "all"
        git("reset", "--hard", research_head, cwd=root)
        # The LPC11UXX module owns both LPC11UXX and LPC11U2X sources.
        lpc_path.write_text(lpc_path.read_text() + "NXP,LPC11U2X,LPC2,LPC11U2X,BASE2,QFP\n")
        bind_descriptor(lpc_path, lpc_descriptor)
        git("add", ".", cwd=root)
        git("commit", "-qm", "S12XE plus LPC11U2X", cwd=root)
        mixed_family_head = git("rev-parse", "HEAD", cwd=root).strip()
        mixed_family = research_pytest_plan(research_base, mixed_family_head, root)
        assert mixed_family["mode"] == "scoped" and len(mixed_family["ignore"]) == 17, mixed_family
        assert not any("lpc11uxx" in path for path in mixed_family["ignore"])
        git("reset", "--hard", research_head, cwd=root)
        bind_descriptor(lpc_path, lpc_descriptor)
        # A broad query may match another family via taxonomy or ICPN.
        csv_path.write_text(csv_path.read_text() + "NXP,S12XE,EXACT3,S12XE,K10,QFP\n")
        bind_descriptor()
        git("add", ".", cwd=root)
        git("commit", "-qm", "overlapping public query", cwd=root)
        overlap_head = git("rev-parse", "HEAD", cwd=root).strip()
        overlap = research_pytest_plan(research_base, overlap_head, root)
        assert overlap["mode"] == "scoped" and len(overlap["ignore"]) == 17, overlap
        assert not any("k10" in path for path in overlap["ignore"])
        csv_path.write_text(csv_path.read_text().replace("EXACT3,S12XE,K10,QFP", "EXACT3,S12XE,BASE3,QFP"))
        bind_descriptor()
        git("add", ".", cwd=root)
        git("commit", "-qm", "remove cross-family query token", cwd=root)
        removed_token = research_pytest_plan(overlap_head, git("rev-parse", "HEAD", cwd=root).strip(), root)
        assert removed_token["mode"] == "scoped" and not any("k10" in path for path in removed_token["ignore"])
        git("reset", "--hard", overlap_head, cwd=root)
        bind_descriptor()
        # A different NXP Family can admit an identity previously probed as absent.
        csv_path.write_text(csv_path.read_text() + "NXP,S12XE,S32K144,S12XE,BASE3,QFP\n")
        bind_descriptor()
        git("add", ".", cwd=root)
        git("commit", "-qm", "cross-family negative identity overlap", cwd=root)
        negative_head = git("rev-parse", "HEAD", cwd=root).strip()
        negative = research_pytest_plan(research_base, negative_head, root)
        assert negative["mode"] == "scoped" and len(negative["ignore"]) == 16, negative
        assert not any("s32k144" in path for path in negative["ignore"])
        # A syntactically valid but false manifest digest cannot authorize exclusions.
        descriptor["sha256"] = "a" * 64
        manifest_path.write_text(json.dumps(clean))
        git("add", ".", cwd=root)
        git("commit", "-qm", "false digest", cwd=root)
        invalid_head = git("rev-parse", "HEAD", cwd=root).strip()
        assert research_pytest_plan(research_base, invalid_head, root)["mode"] == "all"
        git("reset", "--hard", negative_head, cwd=root)
        # A bound but duplicated exact identity still forces full validation.
        csv_path.write_text(csv_path.read_text() + "NXP,S12XE,EXACT1,S12XE,BASE1,QFP\n")
        bind_descriptor()
        git("add", ".", cwd=root)
        git("commit", "-qm", "duplicate exact identity", cwd=root)
        duplicate_head = git("rev-parse", "HEAD", cwd=root).strip()
        assert research_pytest_plan(research_base, duplicate_head, root)["mode"] == "all"
        git("reset", "--hard", negative_head, cwd=root)
        (root / "shared-dependency").write_text("changed\n")
        git("add", ".", cwd=root)
        git("commit", "-qm", "shared source", cwd=root)
        mixed_research = git("rev-parse", "HEAD", cwd=root).strip()
        assert research_pytest_plan(research_base, mixed_research, root)["ignore"] == []
        assert research_pytest_plan("", research_head, root)["ignore"] == []
        csv_path.unlink()
        git("add", "-A", cwd=root)
        git("commit", "-qm", "deleted canonical source", cwd=root)
        deleted_research = git("rev-parse", "HEAD", cwd=root).strip()
        assert research_pytest_plan(research_head, deleted_research, root)["ignore"] == []
        # Exercise symmetric manufacturer scope with real Git changes.
        for key, expected in ((st, 2), (("Microchip", "PIC32MX"), 3),
                              (("FutureVendor", "FutureFamily"), 5)):
            git("reset", "--hard", research_base, cwd=root)
            clean = json.loads(manifest_path.read_text())
            path, _ = foreign_paths[key]
            item = next(x for x in clean["sources"] if (x["manufacturer"], x["family"]) == key)
            with path.open("a") as stream:
                stream.write(f"{key[0]},{key[1]},FOREIGN2,{key[1]},BASE2,QFP\n")
            bind_descriptor(path, item)
            git("add", ".", cwd=root)
            git("commit", "-qm", "isolated " + key[0], cwd=root)
            scope = research_pytest_plan(research_base, git("rev-parse", "HEAD", cwd=root).strip(), root)
            assert scope["mode"] == "scoped" and scope["affected"] == [list(key)], scope
            assert len(scope["ignore"]) == 19 and len(scope["foreign_ignore"]) == expected, scope
            assert len(scope["product_candidates"]) == (0 if key == st else len(ST_PRODUCT_TESTS)), scope
        git("reset", "--hard", research_base, cwd=root)
        clean = json.loads(manifest_path.read_text())
        for key in (st, ("Microchip", "PIC32MX")):
            path, _ = foreign_paths[key]
            item = next(x for x in clean["sources"] if (x["manufacturer"], x["family"]) == key)
            with path.open("a") as stream:
                stream.write(f"{key[0]},{key[1]},FOREIGN2,{key[1]},BASE2,QFP\n")
            bind_descriptor(path, item)
        git("add", ".", cwd=root)
        git("commit", "-qm", "mixed ST and Microchip", cwd=root)
        mixed_vendor = research_pytest_plan(research_base, git("rev-parse", "HEAD", cwd=root).strip(), root)
        assert mixed_vendor["mode"] == "scoped" and len(mixed_vendor["affected"]) == 2, mixed_vendor
        assert not mixed_vendor["foreign_ignore"] and not mixed_vendor["product_candidates"], mixed_vendor
        # Added Family and added Manufacturer have explicit manifest ownership.
        # The same-Family old row remains outside the exact test delta.
        for key in (("NXP", "NEWF"), ("NewBrand", "FIRST")):
            git("reset", "--hard", research_base, cwd=root)
            clean = json.loads(manifest_path.read_text())
            path = root / f"data/device-catalog/research/{key[0].lower()}-{key[1].lower()}.csv"
            path.write_text(header + f"{key[0]},{key[1]},ADDED1,{key[1]},BASE1,QFP\n")
            item = dict(descriptor, manufacturer=key[0], family=key[1],
                        path="../research/" + path.name)
            clean["sources"].append(item)
            bind_descriptor(path, item)
            git("add", ".", cwd=root)
            git("commit", "-qm", "add " + key[0] + "/" + key[1], cwd=root)
            added_scope = research_pytest_plan(research_base, git("rev-parse", "HEAD", cwd=root).strip(), root)
            assert added_scope["mode"] == "scoped" and added_scope["affected"] == [list(key)], added_scope
            assert added_scope["exact_affected"] == [[key[0].casefold(), "added1"]], added_scope
            assert any("s12xe" in name for name in added_scope["ignore"]), added_scope
        # Exercise the existing qualification-index edge on a new Family.
        # The real resolver's packet locks are covered separately; this
        # isolated resolver tests the planner's two-snapshot ownership rule.
        git("reset", "--hard", research_base, cwd=root)
        clean = json.loads(manifest_path.read_text())
        key = ("NewBrand", "FIRST")
        path = root / "data/device-catalog/research/newbrand-first.csv"
        path.write_text(header + "NewBrand,FIRST,ADDED1,FIRST,BASE1,QFP\n")
        item = dict(descriptor, manufacturer=key[0], family=key[1], path="../research/" + path.name)
        clean["sources"].append(item)
        bind_descriptor(path, item)
        added_index = {"schema_version": 1, "families": [{"manufacturer": key[0],
                       "family": key[1], "descriptor": "newbrand-first.json"}]}
        descriptor_path = root / "data/device-catalog/qualification/newbrand-first.json"
        descriptor_path.write_text(json.dumps({"owner": list(key), "lock": item["sha256"]}))
        empty_index.write_text(json.dumps(added_index))
        git("add", ".", cwd=root)
        git("commit", "-qm", "new Brand with qualification index", cwd=root)
        qualified_head = git("rev-parse", "HEAD", cwd=root).strip()

        def fixture_resolver(read, canonical):
            index = json.loads(read(QUALIFICATION_INDEX))
            claims = {}
            for entry in index["families"]:
                owner = (entry["manufacturer"], entry["family"])
                source = "data/device-catalog/qualification/" + entry["descriptor"]
                rule = json.loads(read(source))
                source_csv = next(path for key, (path, _) in descriptors(json.loads(read(MANIFEST))).items()
                                  if key == owner)
                if (owner not in canonical or rule["owner"] != list(owner)
                        or hashlib.sha256(read(source_csv)).hexdigest() != rule["lock"]):
                    raise ValueError("unverified qualification fixture lock")
                claims[source] = ("descriptor", (owner,))
            return claims

        original_resolver = globals()["_qualification_resolver"]
        globals()["_qualification_resolver"] = lambda: fixture_resolver
        try:
            assert plan(research_base, qualified_head, root)["mode"] == "scoped"
            qualified_scope = research_pytest_plan(research_base, qualified_head, root)
            assert qualified_scope["mode"] == "scoped" and qualified_scope["affected"] == [list(key)], qualified_scope
            assert qualified_scope["exact_affected"] == [["newbrand", "added1"]], qualified_scope
            descriptor_path.write_text(json.dumps({"owner": list(key), "lock": "0" * 64}))
            git("add", ".", cwd=root)
            git("commit", "-qm", "tampered qualification lock", cwd=root)
            assert research_pytest_plan(research_base, git("rev-parse", "HEAD", cwd=root).strip(), root)["mode"] == "all"
        finally:
            globals()["_qualification_resolver"] = original_resolver
        # Bind the existing real-Git scope fixtures to the execution
        # guard as well. The accepted receipt below is a test double;
        # the actual GitHub acceptance verifier has its own API tests.
        for scoped in (research, local, mixed_family, mixed_vendor, scope):
            proposed = {**scoped,
                        "ignore": scoped["ignore"] + scoped["foreign_ignore"],
                        "product_ignore": scoped["product_candidates"],
                        "unaffected_exact_count": 1}
            assert not executable_pytest_plan(proposed)["ignore"]
            accepted = {"merged": research_base}
            executable = executable_pytest_plan(proposed, accepted)
            assert executable["reuse"] == "VERIFIED"
            assert executable["ignore"] == proposed["ignore"]
            assert executable["product_ignore"] == proposed["product_ignore"]
            for shared in ("catalog/tests/test_catalog_sqlite_repository.py",
                           "catalog/tests/test_unreviewed_future.py"):
                bad = {**proposed, "ignore": proposed["ignore"] + [shared]}
                assert not executable_pytest_plan(bad, accepted)["ignore"]
        print("CTD_REVIEWED_SCOPE_EXECUTION_GUARD_PASS")
        print("CIDA_MULTI_VENDOR_GIT_SCOPE_PASS")
        print("CIDA_RESEARCH_PYTEST_GIT_DELTA_PASS", json.dumps({
            "isolated_ignored": len(research["ignore"]),
            "family_python_evidence_ignored": len(local["ignore"]),
            "foreign_ignored": len(local["foreign_ignore"]),
            "product_candidates": len(local["product_candidates"]),
            "product_query_collision_candidates": 0,
            "changed_imports_ignored": 0,
            "overlap_ignored": len(overlap["ignore"]),
            "negative_identity_overlap_ignored": len(negative["ignore"]),
            "mixed_family_ignored": len(mixed_family["ignore"]),
            "false_digest_ignored": 0, "duplicate_identity_ignored": 0, "shared_ignored": 0,
            "missing_base_ignored": 0, "deleted_ignored": 0,
        }, sort_keys=True))
        print("CIDA_FAMILY_EVIDENCE_GIT_DELTA_PASS", json.dumps({
            "f7_only": 1, "f3_f7": 2, "deleted_f7": 1,
            "shared": len(shared_plan["staging"]),
        }, sort_keys=True))
        print("CATALOG_GIT_DELTA_STAGING_PASS", json.dumps({
            "total_staging": len(FAMILIES), "nxp_only": len(nxp_plan["staging"]),
            "stm32f3_only": len(st_plan["staging"]), "shared": len(shared_plan["staging"]),
        }, sort_keys=True))
    # Product exclusion proof is conservative on global count floors and
    # actual projected taxonomy, not just raw source fields.
    def projected(vendor, family, icpn, level):
        return [vendor, icpn, {"family": family, "catalog": {"revision_sha256": "revision"},
                              "identifier": icpn, "vendor": vendor},
                {"catalog_level": level}]
    st_row = projected("STMicroelectronics", "STM32F4", "STM32F429BIT6", 1)
    nxp_row = projected("NXP", "S12XE", "EXACT1", 1)
    def packet(rows):
        return json.dumps({"rows": rows})
    families = {("NXP", "S12XE")}
    owners = {("nxp", "exact2")}
    old = packet([st_row, nxp_row])
    added = packet([st_row, nxp_row, projected("NXP", "S12XE", "EXACT2", 1)])
    assert product_scope_proven(old, added, families)
    assert not product_scope_proven(old, packet([st_row]), families)
    assert not product_scope_proven(old, packet([st_row, projected("NXP", "S12XE", "EXACT1", 0)]), families)
    assert not product_scope_proven(old, packet([st_row, nxp_row, projected("NXP", "S12XE", "STM32F429BIT6", 1)]), families)
    assert unaffected_projection(old, owners) == unaffected_projection(added, owners)
    same_family_drift = packet([st_row, projected("NXP", "S12XE", "EXACT1", 2),
                                projected("NXP", "S12XE", "EXACT2", 1)])
    assert unaffected_projection(old, owners) != unaffected_projection(same_family_drift, owners)
    mutated = projected("STMicroelectronics", "STM32F4", "STM32F429BIT6", 2)
    assert unaffected_projection(old, owners) != unaffected_projection(packet([mutated, nxp_row]), owners)
    print("CIDA_PRODUCT_SCOPE_PROOF_SELF_TEST_PASS")
    print("CATALOG_FAMILY_DELTA_SELF_TEST_PASS")


PROJECTION = r"""
import json
from plasma_web.device_catalog import get_default_device_catalog
from catalog.qualification.programming_qualification import get_default_programming_qualification_registry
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


def unaffected_projection(raw, affected):
    """Keep all untouched record and qualification fields except global revision.

    The manifest revision is expected to change for every record when a new
    identity is admitted. It is verified independently by Publisher tests.
    No other evidence digest, provider, level or execution field is normalized.
    """
    data = json.loads(raw)
    result = []
    for vendor, icpn, record, qualification in data["rows"]:
        if (vendor.casefold(), icpn.casefold()) in affected:
            continue
        record["catalog"].pop("revision_sha256")
        result.append([vendor, icpn, record, qualification])
    return result


def product_scope_proven(before, after, affected):
    old, new = (json.loads(raw)["rows"] for raw in (before, after))
    def visible(rows):
        return sum(qualification["catalog_level"] in (1, 2, 3)
                   for _, _, _, qualification in rows)
    if len(new) < len(old) or visible(new) < visible(old):
        return False
    for vendor, icpn, record, _ in old + new:
        if (vendor, record["family"]) not in affected:
            continue
        searchable = " ".join(str(record.get(field) or "") for field in
                              ("vendor", "family", "subfamily", "plasma_series",
                               "identifier", "base_device", "package"))
        if "stm32" in (icpn + " " + searchable).casefold():
            return False
    return True


def verified_research_plan(base, head, result):
    try:
        # The actual checked-out code/data must be the selected postimage.
        if git("rev-parse", head + "^{tree}").strip() != git("rev-parse", "HEAD^{tree}").strip():
            raise ValueError("selected head tree differs from checkout")
        affected = {tuple(key) for key in result["affected"]}
        exact_affected = {tuple(key) for key in result["exact_affected"]}
        with tempfile.TemporaryDirectory(prefix="plasma-catalog-scope-") as directory:
            tree = Path(directory) / "baseline"
            subprocess.run(["git", "worktree", "add", "--detach", str(tree), base],
                           cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
            try:
                before_raw, after_raw = projection(tree), projection(ROOT)
                before = unaffected_projection(before_raw, exact_affected)
                after = unaffected_projection(after_raw, exact_affected)
                if before != after:
                    raise ValueError("unaffected exact Catalog identity/qualification projection drift")
            finally:
                subprocess.run(["git", "worktree", "remove", "--force", str(tree)],
                               cwd=ROOT, check=True)
        foreign = result.pop("foreign_ignore")
        candidates = result.pop("product_candidates")
        st_proven = product_scope_proven(before_raw, after_raw, affected)
        # Recheck projected taxonomy and global count floors before excluding
        # any ST-owned tests; other manufacturer aggregate checks rely on
        # unaffected exact projection equality.
        st_modules = {"catalog/tests/" + name for name in VENDOR_RESEARCH_TESTS["STMicroelectronics"]}
        result["ignore"] += [path for path in foreign if path not in st_modules or st_proven]
        result["product_ignore"] = candidates if st_proven else []
        result["unaffected_exact_count"] = len(after)
        result["selected_exact_count"] = len(exact_affected)
        print("CTD_UNAFFECTED_EXACT_PROJECTION_PASS", json.dumps({
            "selected_exact": len(exact_affected), "reused_exact": len(after),
        }, sort_keys=True), file=sys.stderr)
        return result
    except (ValueError, KeyError, TypeError, OSError, subprocess.CalledProcessError) as exc:
        return {"mode": "all", "reason": str(exc), "ignore": []}


def reviewed_test_exclusions(result):
    """Only already-reviewed owner modules are eligible for reuse.

    Shared SQLite transaction/publication, global Product integrity and
    unknown tests are deliberately absent. Role markers alone grant no
    exclusion authority. Check both preparation and consumption so a
    future planner regression cannot suppress a shared contract.
    """
    research = {
        "catalog/tests/test_nxp_" + family.lower() + "_l1_admission.py"
        for family in NXP_SELECTOR_COHORTS
    } | {"catalog/tests/" + name for name in NXP_EXACT_COHORTS} | {
        "catalog/tests/" + name
        for names in VENDOR_RESEARCH_TESTS.values() for name in names
    }
    product = {"software/python/tests/" + name for name in ST_PRODUCT_TESTS}
    for key, allowed in (("ignore", research), ("product_ignore", product)):
        paths = result.get(key, [])
        if not isinstance(paths, list) or any(
                not isinstance(path, str) or path not in allowed for path in paths):
            return False
    exact = result.get("exact_affected")
    if result.get("mode") == "scoped" and (not isinstance(exact, list) or not exact
            or any(not isinstance(row, list) or len(row) != 2
                   or any(not isinstance(value, str) or not value for value in row)
                   for row in exact)):
        return False
    return True


def executable_pytest_plan(result, accepted=None):
    """Only a verified full merged-base test receipt can authorize scoped reuse."""
    result = dict(result)
    result["proposed_ignore"] = result.get("ignore", [])
    result["proposed_product_ignore"] = result.get("product_ignore", [])
    if (accepted and result.get("mode") == "scoped"
            and result.get("unaffected_exact_count", 0) > 0
            and reviewed_test_exclusions(result)):
        result["reuse"] = "VERIFIED"
        result["accepted_baseline"] = accepted
    else:
        result["ignore"] = []
        result["product_ignore"] = []
        result["reuse"] = "NOT_VERIFIED: independent test acceptance evidence unavailable"
        result.pop("accepted_baseline", None)
    return result


def accepted_baseline(base):
    """Reuse the nearest full merged Catalog receipt across unrelated main changes."""
    import importlib.util
    import zipfile

    try:
        if os.environ.get("GITHUB_ACTIONS") != "true" or not re.fullmatch("[0-9a-f]{40}", base):
            return None
        spec = importlib.util.spec_from_file_location(
            "ctd_merged_validation", ROOT / "tools/ci/merged-validation-evidence.py")
        proof = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(proof)
        path = proof.workflow_path()
        if path != ".github/workflows/python-icpn-sqlite.yml":
            return None
        def api(endpoint, binary=False):
            raw = proof.gh(endpoint)
            return raw if binary else json.loads(raw)
        workflow = (ROOT / path).read_text(encoding="utf-8")
        routed = re.findall(r'^\s+- "([^"]+)"\s*$', workflow, re.MULTILINE)
        if not routed:
            return None
        # A newer main merge can be Web/docs-only and have no Catalog run.
        # Walk its first-parent history, but never reuse across a Catalog
        # source, test, workflow, Publisher or other executable change.
        for candidate in git("rev-list", "--first-parent", "--max-count=16", base).splitlines():
            changed = git("diff", "--name-only", candidate, base).splitlines()
            if any(not (name == "AGENTS.md" or name.startswith((
                    "docs/", "controller/web/", "software/web/",
                    "firmware/blue-pill-usb-cdc/", "ps/",
                    "utilities/plasmactl/backends/", "software/python/tests/",
                    ".github/workflows/")))
                    or any(fnmatchcase(name, pattern) for pattern in routed)
                    for name in changed):
                continue
            parents = git("show", "-s", "--format=%P", candidate).split()
            if len(parents) != 2:
                continue
            try:
                verified, = proof.lookup(
                    api, repo=os.environ["GITHUB_REPOSITORY"], path=path,
                    jobs=["icpn-sqlite"], checkout=candidate,
                    tree=git("rev-parse", candidate + "^{tree}").strip(),
                    parents=parents, before=parents[0], require_catalog_full=True)
                return {**verified, "merged": base, "evidence_merged": candidate}
            except (ValueError, KeyError, TypeError, OSError,
                    subprocess.SubprocessError, zipfile.BadZipFile):
                continue
        return None
    except (ValueError, KeyError, TypeError, OSError, AttributeError,
            subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        print("CTD_BASELINE_REUSE_MISS: " + str(exc), file=sys.stderr)
        return None


def prepare_research_plan(base, head):
    result = research_pytest_plan(base, head)
    accepted = accepted_baseline(base) if result["mode"] == "scoped" else None
    if accepted is None:
        # Projection parity cannot establish accepted test evidence. Do not
        # qualify both trees solely to discard the proposed exclusions.
        if result["mode"] == "scoped":
            result = {"mode": "all", "reason": "accepted test receipt unavailable", "ignore": []}
        return executable_pytest_plan(result)
    return executable_pytest_plan(verified_research_plan(base, head, result), accepted)


def prepared_executable_plan(path, base, head, checkout, expected_digest):
    """Bind executable scope to the digest emitted by the preparation step."""
    try:
        raw = path.read_bytes()
        if (not re.fullmatch("[0-9a-f]{64}", expected_digest or "")
                or hashlib.sha256(raw).hexdigest() != expected_digest):
            raise ValueError("prepared pytest plan digest mismatch")
        result = json.loads(raw)
        if (result["base"], result["head"], result["checkout"]) != (base, head, checkout):
            raise ValueError("prepared pytest plan binding mismatch")
        if result["mode"] not in ("scoped", "all"):
            raise ValueError("unknown prepared pytest plan mode")
        if not reviewed_test_exclusions(result):
            raise ValueError("unreviewed or shared prepared pytest exclusion")
        if result.get("reuse") == "VERIFIED" or result["ignore"] or result["product_ignore"]:
            if (result["mode"] != "scoped" or result["reuse"] != "VERIFIED"
                    or result["accepted_baseline"]["merged"] != base
                    or result.get("unaffected_exact_count", 0) <= 0):
                raise ValueError("prepared test reuse lacks accepted scope")
            if subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=ROOT).returncode:
                raise ValueError("dirty tracked checkout")
        return result
    except (ValueError, KeyError, TypeError, OSError) as exc:
        return executable_pytest_plan({"mode": "all", "reason": str(exc), "ignore": []})


def pytest_environment(*, research_plan=None):
    """A caller's environment cannot authorize per-exact test suppression."""
    env = dict(os.environ)
    env.pop("CTD_EXACT_QUALIFICATION_SCOPE", None)
    if research_plan is not None and research_plan.get("reuse") == "VERIFIED":
        env["CTD_EXACT_QUALIFICATION_SCOPE"] = json.dumps(research_plan["exact_affected"])
    return env


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("plan", "self-test", "parity", "prepare-pytest", "product-pytest", "research-pytest"))
    parser.add_argument("--base", default="")
    parser.add_argument("--head", default="")
    parser.add_argument("--plan-file", type=Path)
    args = parser.parse_args()
    if args.mode == "self-test":
        self_test()
    elif args.mode == "parity":
        parity(args.base)
    elif args.mode == "prepare-pytest":
        if args.plan_file is None:
            parser.error("--plan-file required")
        result = prepare_research_plan(args.base, args.head)
        result.update(base=args.base, head=args.head, checkout=git("rev-parse", "HEAD").strip())
        args.plan_file.write_text(json.dumps(result, sort_keys=True), encoding="utf-8")
        print("CATALOG_VERIFIED_PYTEST_PLAN " + json.dumps(result, sort_keys=True), file=sys.stderr)
    elif args.mode in ("product-pytest", "research-pytest"):
        if args.plan_file is None:
            result = executable_pytest_plan({"mode": "all", "reason": "no prepared plan", "ignore": []})
        else:
            result = prepared_executable_plan(
                args.plan_file, args.base, args.head, git("rev-parse", "HEAD").strip(),
                os.environ.get("CTD_PLAN_SHA256", ""))
        if args.mode == "product-pytest":
            print("CATALOG_PRODUCT_PYTEST_PLAN " + json.dumps(result, sort_keys=True), file=sys.stderr)
            subprocess.run([sys.executable, "-m", "pytest", "-q", "software/python/tests",
                            "--plasma-ci-suite=icpn-sqlite", "--durations=30",
                            *("--ignore=" + path for path in result.get("product_ignore", []))],
                           cwd=ROOT, env=pytest_environment(), check=True)
        else:
            print("CATALOG_RESEARCH_PYTEST_PLAN " + json.dumps(result, sort_keys=True), file=sys.stderr)
            subprocess.run([sys.executable, "-m", "pytest", "-q", "catalog/tests", "--durations=30",
                            *("--ignore=" + path for path in result["ignore"])],
                           cwd=ROOT, env=pytest_environment(research_plan=result), check=True)
    else:
        result = plan(args.base, args.head)
        print(json.dumps(result, sort_keys=True), file=sys.stderr)
        print("staging=" + json.dumps(result["staging"], separators=(",", ":")))
        print("mode=" + result["mode"])
        print("st_policy=" + ("true" if st_policy_required(result) else "false"))
