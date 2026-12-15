#!/usr/bin/env python3
"""Catalog source delta: conservative family staging selection and exact migration parity."""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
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
        # Derived accepted shards are not fresh qualification inputs.
        # Recognize only actual manifest owners by the same path rule as the
        # canonical Exact validator; unknown families/paths still select all.
        from catalog.catalog_engineering_repository import accepted_result_shard
        from plasma_web.device_catalog import DeviceCatalogIntegrityError
        for key in old.keys() | new.keys():
            try:
                path = accepted_result_shard(Path(MANIFEST), *key).as_posix()
            except DeviceCatalogIntegrityError as exc:
                raise ValueError("invalid accepted result shard owner") from exc
            owners = path_keys.setdefault(path, set())
            if owners and owners != {key}:
                raise ValueError("ambiguous accepted result shard owner: " + path)
            owners.add(key)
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
    except (ValueError, KeyError, TypeError, AttributeError, ImportError) as exc:
        return {"mode": "all", "reason": str(exc), "staging": list(FAMILIES)}


def git(*args, cwd=ROOT):
    return subprocess.check_output(["git", *args], cwd=cwd, text=True)


def _qualification_resolver():
    # Also used by the staging workflow before optional project installation.
    for path in (ROOT, ROOT / "software/python", ROOT / "controller/storage/src"):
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
    # A previously admitted L0/L1 family can receive its first independently
    # source-locked L2 descriptor without adding an identity family.
    def descriptor_owners(claims):
        return {owner for role, owners in claims.values() if role == "descriptor" for owner in owners}

    added_families = (set(after) - set(before)) | (descriptor_owners(new) - descriptor_owners(old))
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


def device_basic_delta(base, head, before, after, status, root):
    """Route validated display data; the Exact gate still proves changed bindings."""
    from catalog.research.ic_support import ICSupportIntegrityError
    from catalog.research.manufacturer_device_basic import DEVICE_BASIC_GLOB, ManufacturerDeviceBasicResolver
    from catalog.qualification.data_qualification import git_blob

    def snapshot(revision, manifest, path, profile):
        read = lambda name: subprocess.check_output(["git", "show", revision + ":" + name], cwd=root)
        profile.write_bytes(read(path))
        try:
            resolver = ManufacturerDeviceBasicResolver.from_file(profile)
        except ICSupportIntegrityError as exc:
            raise ValueError("unverified Device Basic profile: " + path) from exc
        owner = (resolver.manufacturer, resolver.family)
        source, descriptor = manifest[owner]
        blob = read(source)
        if git_blob(blob) != descriptor["git_blob_sha"] or hashlib.sha256(blob).hexdigest() != descriptor["sha256"]:
            raise ValueError("unverified Device Basic Catalog owner: " + source)
        rows = list(csv.DictReader(io.StringIO(blob.decode("utf-8"))))
        exact = {row["icpn"] for row in rows}
        if not (len(exact) == len(rows) == descriptor["row_count"] and
                set(resolver.bound_icpns) <= exact):
            raise ValueError("unbound Device Basic exact identity: " + path)
        return owner

    selected = {}
    for operation, path in status:
        profile = Path(path)
        if profile.parent != Path("data/ic-support/device-basic") or not profile.match(DEVICE_BASIC_GLOB):
            continue
        if operation != "M":
            raise ValueError("unresolved new or removed Device Basic owner: " + path)
        with tempfile.TemporaryDirectory(prefix="plasma-device-basic-") as work:
            staged = Path(work) / profile.name
            owner = snapshot(base, before, path, staged)
            if snapshot(head, after, path, staged) != owner:
                raise ValueError("changed Device Basic profile owner: " + path)
        selected[path] = (owner,)
    return selected


def software_replay_delta(base, head, status, root, before=None, after=None):
    """Select reviewed F7/G4 software replay from its own Git-locked inputs."""
    # These runners import the Catalog/evidence root and their own Provider;
    # G4 also checks page/bank metadata through the product projector.
    # Changing unrelated workflows does not change any of those inputs.
    shared = {
        "release/plasma-openocd-engine.json",
        "release/plasma-openocd-engine-artifacts.json",
        "software/python/plasma_web/device_catalog.py",
        "software/python/plasma_web/runtime_evidence_root.py",
        "catalog/__init__.py",
        "catalog/qualification/__init__.py",
        "software/python/plasma_web/__init__.py",
        ".github/workflows/ic-support-validation.yml",
    }
    changed = {item[-1] for item in status}
    selected = set()
    for family in ("STM32F7", "STM32G4"):
        stem = family.lower()
        packet = f"data/ic-support/research/{stem}-qualification-candidates-v1.json"
        paths = shared | set(FAMILY_EVIDENCE[family]) | {
            f"catalog/qualification/{stem}_qualification.py",
            f"data/device-catalog/research/{stem}-commercial-icpn.csv",
        }
        if family == "STM32G4":
            paths.add("controller/storage/src/plasma_web/catalog_product_projection/__init__.py")
        # A changed/removed packet is always an affected raw replay. Read
        # both revisions otherwise, so a modified profile cannot disappear.
        for rev in (base, head):
            document = json.loads(git("show", rev + ":" + packet, cwd=root))
            profiles = document["reviewed_profiles"]
            if not isinstance(profiles, dict) or not profiles or not all(
                    posixpath.normpath(path) == path
                    and path.startswith("data/ic-support/profiles/")
                    and re.fullmatch("[0-9a-f]{40}", digest)
                    for path, digest in profiles.items()):
                raise ValueError("unresolved raw software replay profile ownership")
            paths.update(profiles)
        maker = ("STMicroelectronics", family)
        if changed & paths or (before or {}).get(maker) != (after or {}).get(maker):
            selected.add(family)
    return selected


def plan(base, head, root=ROOT):
    try:
        if not re.fullmatch("[0-9a-f]{40}", base) or not re.fullmatch("[0-9a-f]{40}", head):
            raise ValueError("unresolved Git commit")
        before = json.loads(git("show", base + ":" + MANIFEST, cwd=root))
        after = json.loads(git("show", head + ":" + MANIFEST, cwd=root))
        status = _changed_status(base, head, root)
        old, new = descriptors(before), descriptors(after)
        owned = qualification_delta(base, head, old, new, status, root)
        display = device_basic_delta(base, head, old, new, status, root)
        if owned.keys() & display.keys():
            raise ValueError("ambiguous Device Basic and qualification dependency owners")
        owned.update(display)
        result = select(before, after,
                        [item[-1] for item in status if item[-1] != QUALIFICATION_INDEX], owned)
        # Preserve broad product policy checks and fail-closed unknown
        # ownership; separately route these two raw historic replays.
        if result["mode"] == "all" and result["reason"] != "shared manifest metadata changed":
            selected = software_replay_delta(base, head, status, root, old, new)
            result["staging"] = [family for family in result["staging"]
                                 if family not in ("STM32F7", "STM32G4") or family in selected]
        return result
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
            result = select(m, m, [path], {path: owners})
            assert result.get("affected") == [list(owner) for owner in owners], result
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
    from catalog.catalog_engineering_repository import accepted_result_shard
    for owner, expected in ((nxp, []), (microchip, []), (st, [st[1]])):
        shard = accepted_result_shard(Path(MANIFEST), *owner).as_posix()
        result = select(m, m, [shard])
        assert result["affected"] == [list(owner)] and result["staging"] == expected
    assert select(m, m, ["data/device-catalog/production/accepted/nxp/unknown.json"])["mode"] == "all"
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
        print("CIDA_FAMILY_EVIDENCE_GIT_DELTA_PASS", json.dumps({
            "f7_only": 1, "f3_f7": 2, "deleted_f7": 1,
            "shared": len(shared_plan["staging"]),
        }, sort_keys=True))
        print("CATALOG_GIT_DELTA_STAGING_PASS", json.dumps({
            "total_staging": len(FAMILIES), "nxp_only": len(nxp_plan["staging"]),
            "stm32f3_only": len(st_plan["staging"]), "shared": len(shared_plan["staging"]),
        }, sort_keys=True))
    with tempfile.TemporaryDirectory(prefix="plasma-historical-replay-") as directory:
        repo = Path(directory)
        git("init", "-q", cwd=repo)
        git("config", "user.name", "Catalog Delta Test", cwd=repo)
        git("config", "user.email", "catalog-delta@example.invalid", cwd=repo)
        for family in ("stm32f7", "stm32g4"):
            path = f"data/ic-support/research/{family}-qualification-candidates-v1.json"
            target = repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / path).read_bytes())
        git("add", ".", cwd=repo)
        git("commit", "-qm", "Owned raw staging sources", cwd=repo)
        ref = git("rev-parse", "HEAD", cwd=repo).strip()
        assert software_replay_delta(ref, ref, [
            ("M", ".github/workflows/openocd-software-qualification.yml")
        ], repo) == set()
        assert software_replay_delta(ref, ref, [
            ("M", "catalog/qualification/stm32f7_qualification.py")
        ], repo) == {"STM32F7"}
        assert software_replay_delta(ref, ref, [
            ("M", "release/plasma-openocd-engine.json")
        ], repo) == {"STM32F7", "STM32G4"}
        assert software_replay_delta(ref, ref, [], repo, {
            ("STMicroelectronics", "STM32G4"): "previous"
        }, {
            ("STMicroelectronics", "STM32G4"): "changed"
        }) == {"STM32G4"}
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
        print("st_policy=" + ("true" if st_policy_required(result) else "false"))
