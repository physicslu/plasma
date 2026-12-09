#!/usr/bin/env python3
"""Catalog source delta: conservative family staging selection and exact migration parity."""
from __future__ import annotations

import argparse
import csv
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


def select(before, after, changed):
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
        staging_inputs = {}
        for family in FAMILIES:
            for path in FAMILY_EVIDENCE[family]:
                if path in staging_inputs or path in path_keys:
                    raise ValueError("ambiguous family evidence ownership: " + path)
                staging_inputs[path] = ("STMicroelectronics", family)
        for path in changed - {MANIFEST}:
            if path in staging_inputs:
                affected.add(staging_inputs[path])
            elif path in path_keys:
                affected.update(path_keys[path])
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


def plan(base, head, root=ROOT):
    try:
        if not re.fullmatch("[0-9a-f]{40}", base) or not re.fullmatch("[0-9a-f]{40}", head):
            raise ValueError("unresolved Git commit")
        before = json.loads(git("show", base + ":" + MANIFEST, cwd=root))
        after = json.loads(git("show", head + ":" + MANIFEST, cwd=root))
        paths = git("diff", "--name-only", "--no-renames", base, head, cwd=root).splitlines()
        return select(before, after, paths)
    except (ValueError, subprocess.CalledProcessError) as exc:
        return {"mode": "all", "reason": str(exc), "staging": list(FAMILIES)}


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
        rows.append((identity, " ".join(values).casefold()))
    if len(rows) != descriptor["row_count"]:
        raise ValueError("source row count mismatch: " + path)
    return rows


def research_pytest_plan(base, head, root=ROOT):
    """Narrow only exact, existing, canonical CSV changes with proven isolation.

    Use the existing descriptor/path planner. All shared code, evidence,
    unknown paths, deleted/renamed sources and manual runs retain all tests.
    The full Product suite, global Research tests and Publisher validation
    remain independent of these exclusions.
    """
    try:
        result = plan(base, head, root)
        if result["mode"] != "scoped" or not result.get("affected"):
            raise ValueError("no resolved family delta")
        before = descriptors(json.loads(git("show", base + ":" + MANIFEST, cwd=root)))
        after = descriptors(json.loads(git("show", head + ":" + MANIFEST, cwd=root)))
        changed = git("diff", "--name-only", "--no-renames", base, head, cwd=root).splitlines()
        # Initially accept only in-place, descriptor-bound CSV edits.
        # New/deleted/renamed families and changed evidence/code need full review.
        if set(before) != set(after):
            raise ValueError("family inventory changed")
        affected = {tuple(key) for key in result["affected"]}
        allowed = {MANIFEST}
        changed_rows = []
        changed_identities = set()
        for key in affected:
            old_path, old_descriptor = before[key]
            new_path, new_descriptor = after[key]
            if old_path != new_path or not new_path.endswith(".csv"):
                raise ValueError("source moved or non-CSV")
            if old_descriptor == new_descriptor or new_path not in changed:
                raise ValueError("delta not bound to updated descriptor and source")
            allowed.add(new_path)
            for revision, descriptor in ((base, old_descriptor), (head, new_descriptor)):
                for identity, searchable in verified_delta_rows(revision, new_path, descriptor, key, root):
                    changed_identities.add(identity)
                    # Conservative token superset of the Selector's query fields.
                    changed_rows.append(searchable)
        if set(changed) != allowed or MANIFEST not in changed:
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
        return {"mode": "scoped", "affected": result["affected"], "ignore": ignored}
    except (ValueError, KeyError, TypeError, AttributeError, OSError, csv.Error,
            subprocess.CalledProcessError) as exc:
        return {"mode": "all", "reason": str(exc), "ignore": []}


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
        assert not any("s12xe" in path for path in research["ignore"])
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
        print("CIDA_RESEARCH_PYTEST_GIT_DELTA_PASS", json.dumps({
            "isolated_ignored": len(research["ignore"]),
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("plan", "self-test", "parity", "research-pytest"))
    parser.add_argument("--base", default="")
    parser.add_argument("--head", default="")
    args = parser.parse_args()
    if args.mode == "self-test":
        self_test()
    elif args.mode == "parity":
        parity(args.base)
    elif args.mode == "research-pytest":
        result = research_pytest_plan(args.base, args.head)
        print("CATALOG_RESEARCH_PYTEST_PLAN " + json.dumps(result, sort_keys=True), file=sys.stderr)
        subprocess.run([sys.executable, "-m", "pytest", "-q", "catalog/tests", "--durations=30",
                        *("--ignore=" + path for path in result["ignore"])], cwd=ROOT, check=True)
    else:
        result = plan(args.base, args.head)
        print(json.dumps(result, sort_keys=True), file=sys.stderr)
        print("staging=" + json.dumps(result["staging"], separators=(",", ":")))
        print("mode=" + result["mode"])
