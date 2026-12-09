#!/usr/bin/env python3
"""Deterministic CI dispatcher for bounded STM32 family validation.

This script centralizes two concerns that were previously repeated across
family-specific GitHub Actions workflows:

1. map changed repository paths to the affected STM32 families;
2. execute the existing, family-specific deterministic validation commands.

It does not perform live acquisition and it does not write canonical catalog
state. Family command profiles intentionally preserve the current workflow
semantics instead of pretending every family has an identical lifecycle.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Iterable


REPO_ROOT = Path(__file__).resolve().parents[2]
FAMILIES = ("stm32f0", "stm32f2", "stm32f3", "stm32f7", "stm32g0", "stm32g4", "stm32u0", "stm32c0")
RUNNERS = {
    "stm32f0": "ubuntu-latest",
    "stm32f2": "ubuntu-latest",
    "stm32f3": "ubuntu-latest",
    "stm32f7": "ubuntu-latest",
    "stm32g0": "ubuntu-24.04",
    "stm32g4": "ubuntu-24.04",
    "stm32u0": "ubuntu-24.04",
    "stm32c0": "ubuntu-24.04",
}

DISPATCHER_PATH = ".github/workflows/device-catalog-stm32-family-validation.yml"
RUNNER_PATH = "catalog/tools/device-catalog-family-ci.py"
OLD_WORKFLOW_FAMILY = {
    ".github/workflows/device-catalog-stm32f0-validation.yml": "stm32f0",
    ".github/workflows/device-catalog-stm32f2-bounded-validation.yml": "stm32f2",
    ".github/workflows/device-catalog-stm32f3-foundation-validation.yml": "stm32f3",
    ".github/workflows/device-catalog-stm32f7-validation.yml": "stm32f7",
    ".github/workflows/device-catalog-stm32g0-validation.yml": "stm32g0",
    ".github/workflows/device-catalog-stm32g4-validation.yml": "stm32g4",
}


def _py(relative_path: str, *args: str) -> list[str]:
    return [sys.executable, relative_path, *args]


def command_profile(family: str) -> list[list[str]]:
    profiles: dict[str, list[list[str]]] = {
        "stm32f0": [
            _py("data/device-catalog/research/test_stm32f0_phase4_5a_foundation.py"),
            _py("data/device-catalog/research/test_stm32f0_dual_surface_evidence.py"),
            _py("data/device-catalog/research/test_stm32f0_phase4_5b_discovery.py"),
            ["sha256sum", "data/device-catalog/research/stm32f0-phase4.5b-discovery-baseline.json"],
            _py("data/device-catalog/research/validate_stm32f0_phase4_5b_retained_evidence.py"),
            # Historical 4.5C/4.5D retain the original 42-row bounded pilot
            # prestates. Current family CI validates retained discovery evidence
            # plus the approved v2.3 Production publication post-state.
            _py("data/device-catalog/research/validate_stm32f0_layer1_publication_v23.py"),
        ],
        "stm32f2": [
            _py("data/device-catalog/research/test_stm32f2_bounded_historical_golden_replay.py"),
            # Historical Phase 4.3 policy/admission snapshots remain immutable evidence.
            # Current family CI validates the locked whole-family Active/gap refresh
            # instead of regenerating historical conclusions from later Production state.
            _py("data/device-catalog/research/validate_stm32f2_layer1_publication_v41.py"),
        ],
        "stm32f3": [
            _py("data/device-catalog/research/test_stm32f3_phase4_4a_foundation.py"),
            _py("data/device-catalog/research/test_stm32f3_phase4_4b_discovery.py"),
            _py("data/device-catalog/research/test_stm32f3_dual_surface_evidence.py"),
            _py("data/device-catalog/research/test_st_browser_acquisition.py"),
            _py("data/device-catalog/research/validate_stm32f3_phase4_4b_retained_evidence.py"),
            # Historical 4.4C/4.4D snapshots dereference Production CSV paths
            # that have legitimately grown since the original 10-row F3 pilot.
            # Current family CI keeps the retained discovery evidence and then
            # validates the current 192-Active / 182-gap refresh lock instead
            # of regenerating historical conclusions from mutable poststates.
            _py("data/device-catalog/research/validate_stm32f3_layer1_publication_v33.py"),
        ],
        "stm32f7": [
            _py("data/device-catalog/research/test_stm32f7_phase4_6a_foundation.py"),
            _py("data/device-catalog/research/test_stm32f7_dual_surface_evidence.py"),
            _py("data/device-catalog/research/test_stm32f7_phase4_6b_discovery.py"),
            _py("data/device-catalog/research/validate_stm32f7_phase4_6b_retained_evidence.py"),
            # Historical 4.6C/4.6D/4.6E snapshots dereference Production
            # sources that have legitimately expanded since the original
            # 19-row F7 pilot. Current family CI preserves retained discovery
            # evidence and validates the current 173-Active / 154-gap lock
            # instead of replaying historical conclusions from mutable state.
            _py("data/device-catalog/research/validate_stm32f7_layer1_publication_v37.py"),
        ],
        "stm32g0": [
            _py("data/device-catalog/research/test_stm32g0_phase4_8a_foundation.py"),
            _py("data/device-catalog/research/test_stm32g0_dual_surface_evidence.py"),
            _py("data/device-catalog/research/test_stm32g0_phase4_8b_discovery.py"),
            _py("data/device-catalog/research/test_stm32g0_phase4_8b_live_evidence_contract.py"),
            _py("data/device-catalog/research/validate_stm32g0_phase4_8b_retained_evidence.py"),
            _py("data/device-catalog/research/test_stm32g0_phase4_8c_policy.py"),
            _py("data/device-catalog/research/test_stm32g0_phase4_8c_policy_plan.py"),
            _py("data/device-catalog/research/stm32g0_phase4_8c_policy.py"),
            _py("data/device-catalog/research/test_stm32g0_phase4_8d_admission.py"),
            _py("data/device-catalog/research/validate_stm32g0_phase4_8d_admission_plan.py"),
            _py("data/device-catalog/research/validate_stm32g0_layer1_publication_v19.py"),
        ],
        "stm32g4": [
            _py("data/device-catalog/research/test_stm32g4_phase4_9a_foundation.py"),
            _py("data/device-catalog/research/test_stm32g4_dual_surface_evidence.py"),
            _py("data/device-catalog/research/test_stm32g4_phase4_9b_discovery.py"),
            _py("data/device-catalog/research/validate_stm32g4_phase4_9b_retained_evidence.py"),
            # Historical 4.9C/D/E files remain immutable evidence, but their
            # prestate manifests dereference mutable Production CSV paths.
            # Current family CI therefore validates the retained evidence plus
            # the current refresh contract instead of regenerating historical
            # conclusions from later Production growth.
            _py("data/device-catalog/research/validate_stm32g4_layer1_publication_v21.py"),
        ],
        "stm32u0": [
            _py("data/device-catalog/research/test_stm32u0_phase_u0_1_foundation.py"),
            _py("data/device-catalog/research/test_stm32u0_phase_u0_2_discovery.py"),
            _py("data/device-catalog/research/validate_stm32u0_phase_u0_2_retained_evidence.py"),
            _py("data/device-catalog/research/test_stm32u0_phase_u0_3_policy.py"),
            _py("data/device-catalog/research/stm32u0_phase_u0_3_policy.py"),
            _py("data/device-catalog/research/test_stm32u0_phase_u0_4_admission.py"),
            _py("data/device-catalog/research/validate_stm32u0_phase_u0_4_admission_plan.py"),
            _py("data/device-catalog/research/test_stm32u0_phase_u0_5_publication.py"),
        ],
        "stm32c0": [
            _py("data/device-catalog/research/test_stm32c0_phase_c0_1_foundation.py"),
            _py("data/device-catalog/research/validate_stm32c0_phase_c0_1_foundation.py"),
            _py("data/device-catalog/research/test_stm32c0_phase_c0_2_discovery.py"),
            _py("data/device-catalog/research/validate_stm32c0_phase_c0_2_retained_evidence.py"),
            _py("data/device-catalog/research/test_stm32c0_phase_c0_3_policy.py"),
            _py("data/device-catalog/research/stm32c0_phase_c0_3_policy.py"),
            _py("data/device-catalog/research/test_stm32c0_phase_c0_4_admission.py"),
            _py("data/device-catalog/research/validate_stm32c0_phase_c0_4_admission_plan.py"),
            _py("data/device-catalog/research/test_stm32c0_phase_c0_5_publication.py"),
        ],
    }
    try:
        return profiles[family]
    except KeyError as exc:
        raise SystemExit(f"unsupported family: {family}") from exc


def affected_families(changed_paths: Iterable[str]) -> list[str]:
    affected: set[str] = set()
    for raw_path in changed_paths:
        path = raw_path.strip().replace("\\", "/")
        if not path:
            continue

        if path == DISPATCHER_PATH:
            return list(FAMILIES)
        if path == RUNNER_PATH:
            # The dispatcher validates itself in every workflow run. Do not
            # replay every historical family phase merely because routing code
            # changed; concrete changed family paths below select current scope.
            continue
        if path.startswith("data/device-catalog/production/"):
            # Canonical Production state belongs to current/global validators.
            # Historical family phases keep their frozen prestates and must not
            # be regenerated from future Production growth.
            continue
        if path == "data/device-catalog/research/openocd-parts-canonical.csv":
            return list(FAMILIES)
        if path.startswith("data/device-catalog/research/device_catalog_"):
            return list(FAMILIES)
        if path.startswith("data/device-catalog/research/st_"):
            return list(FAMILIES)
        if path.startswith("data/device-catalog/research/test_st_"):
            return list(FAMILIES)

        if path == ".github/workflows/device-catalog-stm32c0-stage-dispatch.yml":
            affected.add("stm32c0")
            continue

        old_family = OLD_WORKFLOW_FAMILY.get(path)
        if old_family:
            affected.add(old_family)
            continue

        for family in FAMILIES:
            if family in path.lower():
                affected.add(family)

    return [family for family in FAMILIES if family in affected]


def changed_paths_from_git(base: str, head: str) -> list[str]:
    result = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=ACDMRT", base, head],
        cwd=REPO_ROOT,
        check=True,
        text=True,
        stdout=subprocess.PIPE,
    )
    return result.stdout.splitlines()


def matrix_for(families: Iterable[str]) -> dict[str, list[dict[str, str]]]:
    return {
        "include": [
            {"family": family, "runner": RUNNERS[family]}
            for family in families
        ]
    }


def run_family(family: str) -> None:
    commands = command_profile(family)
    print(f"family={family} commands={len(commands)} runner={RUNNERS[family]}", flush=True)
    for command in commands:
        print("+ " + " ".join(command), flush=True)
        subprocess.run(command, cwd=REPO_ROOT, check=True)



# Governance: these are the only live YAML-to-YAML trigger dependencies for the
# STM32 family validation workflow. Historical OLD_WORKFLOW_FAMILY routing is
# deliberately not consulted to discover active workflows.
C0_STAGE_DISPATCHER_PATH = ".github/workflows/device-catalog-stm32c0-stage-dispatch.yml"
ACTIVE_FAMILY_WORKFLOW_REFS = frozenset((DISPATCHER_PATH, C0_STAGE_DISPATCHER_PATH))
RETIRED_FAMILY_WORKFLOW_REFS = tuple(".github/workflows/" + filename for filename in (
    "device-catalog-stm32f0-validation.yml",
    "device-catalog-stm32f2-bounded-validation.yml",
    "device-catalog-stm32f3-foundation-validation.yml",
    "device-catalog-stm32f7-validation.yml",
    "device-catalog-stm32g0-validation.yml",
    "device-catalog-stm32g4-validation.yml",
    "device-catalog-stm32c0-c01-foundation-validation.yml",
    "device-catalog-stm32c0-c02-discovery-validation.yml",
    "device-catalog-stm32c0-c02-discovery-live.yml",
    "device-catalog-stm32c0-c03-metadata-validation.yml",
    "device-catalog-stm32c0-c04-admission-validation.yml",
    "device-catalog-stm32c0-c05-publication-validation.yml",
))
REQUIRED_U0_TRIGGER_PATHS = frozenset((
    "data/device-catalog/research/*stm32u0*",
    "data/device-catalog/research/evidence/stm32u0*/**",
))

# Three approved immutable retirement cohorts (5 + 8 + 5 exact archived
# originals) plus seven older nonarchived family/C0 retirements. Active jobs
# must never silently regain references to these old Workflow YAML filenames.
ARCHIVED_WORKFLOW_COHORTS = {
    "microchip": 5,
    "stm32-metadata-replay": 8,
    "stm32c0-stages": 5,
}

def all_retired_workflow_refs() -> frozenset[str]:
    result = set(RETIRED_FAMILY_WORKFLOW_REFS)
    for cohort, count in ARCHIVED_WORKFLOW_COHORTS.items():
        folder = REPO_ROOT / "docs" / "archive" / "ci-workflows" / cohort
        archived = list(folder.glob("*.yml"))
        if len(archived) != count:
            raise AssertionError(
                f"archived {cohort} cohort has {len(archived)} original YAMLs, expected {count}"
            )
        for archived_yaml in archived:
            original_path = ".github/workflows/" + archived_yaml.name
            if (REPO_ROOT / original_path).exists():
                raise AssertionError(f"retired Workflow has live duplicate {original_path}")
            result.add(original_path)
    if len(result) != 25:
        raise AssertionError(f"expected 25 distinct retired Workflow paths, got {len(result)}")
    return frozenset(result)

def active_event_paths(yaml_source: str, event: str) -> list[str]:
    """Parse PR/main paths, fail-closed on missing/duplicate or nonliteral entries."""
    if event not in ("pull_request", "push"):
        raise AssertionError("Unsupported STM32 workflow event")
    start = "\n  " + event + ":\n"
    if yaml_source.count(start) != 1:
        raise AssertionError(f"{event}: missing or duplicate event section")
    section = yaml_source.split(start, 1)[1]
    boundary = "\n  pull_request:\n" if event == "push" else "\nconcurrency:"
    if boundary not in section:
        raise AssertionError(f"{event}: missing end-of-event boundary")
    section = section.split(boundary, 1)[0]
    if section.count("    paths:\n") != 1:
        raise AssertionError(f"{event}: missing or duplicated paths declaration")
    # Ignore push.branches (- main); only YAML path bullets are relevant.
    section = section.split("    paths:\n", 1)[1]
    pathlines = re.findall(r'(?m)^      - .*$', section)
    matches = re.findall(r'(?m)^      - "([^"]+)"\s*$', section)
    if not matches or len(pathlines) != len(matches):
        raise AssertionError(f"{event}: nonliteral or missing path entries")
    if len(matches) != len(set(matches)):
        raise AssertionError(f"{event}: duplicate path entries")
    return matches

def assert_active_workflow_refs(yaml_source: str) -> None:
    """Keep PR/push parity and refuse all missing or retired Workflow targets."""
    paths_by_event = {event: active_event_paths(yaml_source, event)
                      for event in ("push", "pull_request")}
    if paths_by_event["push"] != paths_by_event["pull_request"]:
        raise AssertionError("STM32 workflow PR/push trigger parity drift")
    for event, paths in paths_by_event.items():
        refs = {p for p in paths if p.startswith(".github/workflows/")}
        retired = set(paths).intersection(all_retired_workflow_refs())
        if retired:
            raise AssertionError(f"{event}: retired Workflow trigger reintroduced: {sorted(retired)}")
        if any(p.startswith("data/device-catalog/production/") for p in paths):
            raise AssertionError(f"{event}: forbidden Production trigger")
        if not REQUIRED_U0_TRIGGER_PATHS.issubset(paths):
            raise AssertionError(f"{event}: missing STM32U0 research/evidence trigger")
        if refs != ACTIVE_FAMILY_WORKFLOW_REFS:
            raise AssertionError(f"{event}: stale/missing Workflow paths: "
                                 f"{sorted(refs ^ ACTIVE_FAMILY_WORKFLOW_REFS)}")
        for path in refs:
            if not (REPO_ROOT / path).is_file():
                raise AssertionError(f"{event}: missing Workflow file {path}")

def assert_rejected_trigger_mutation(yaml_source: str, event: str,
                                     old_path: str, new_path: str) -> None:
    """One-event negative control: PR/main trigger parity must fail."""
    prefix = "\n  " + event + ":\n"
    before, after = yaml_source.split(prefix, 1)
    boundary = "\n  pull_request:\n" if event == "push" else "\nconcurrency:"
    if after.count(boundary) != 1:
        raise AssertionError(f"{event}: missing mutation event boundary")
    event_section, suffix = after.split(boundary, 1)
    original = '      - "' + old_path + '"'
    replacement = ('      - "' + new_path + '"' if new_path else "")
    if event_section.count(original) != 1:
        raise AssertionError(f"{event}: missing/duplicate mutation fixture {old_path}")
    tampered = before + prefix + event_section.replace(original, replacement, 1) + boundary + suffix
    try:
        assert_active_workflow_refs(tampered)
    except AssertionError as exc:
        if "parity drift" not in str(exc):
            raise AssertionError(f"{event}: expected parity rejection, got {exc}") from exc
        return
    raise AssertionError(f"{event}: asymmetric mutation unexpectedly accepted")

def assert_rejected_symmetric_mutation(yaml_source: str, old_path: str,
                                       new_path: str, expected_reason: str) -> None:
    """Mutate BOTH event filters so only the specific invariant can reject it."""
    original = '      - "' + old_path + '"'
    replacement = ('      - "' + new_path + '"' if new_path else "")
    if yaml_source.count(original) != 2:
        raise AssertionError(f"missing/duplicate two-event fixture {old_path}")
    tampered = yaml_source.replace(original, replacement)
    # Critical: a passing test cannot merely be an incidental parity failure.
    if active_event_paths(tampered, "push") != active_event_paths(tampered, "pull_request"):
        raise AssertionError("symmetric mutation was not symmetric")
    try:
        assert_active_workflow_refs(tampered)
    except AssertionError as exc:
        if expected_reason not in str(exc):
            raise AssertionError(
                f"expected {expected_reason!r} rejection, got {exc!s}"
            ) from exc
        return
    raise AssertionError(f"symmetric forbidden trigger {new_path} accepted")


def self_test() -> None:
    assert affected_families(["data/device-catalog/research/stm32g4_phase4_9d_admission.py"]) == ["stm32g4"]
    assert affected_families(["data/device-catalog/research/stm32u0_phase_u0_2_discovery.py"]) == ["stm32u0"]
    assert affected_families([".github/workflows/device-catalog-stm32c0-stage-dispatch.yml"]) == ["stm32c0"]
    # Guard the complete 25-name retired cohort, including C0.5 and the
    # archived Microchip/STM32 metadata replay files. Fail for the right reason
    # even when BOTH PR and push filters are changed consistently.
    workflow_source = (REPO_ROOT / DISPATCHER_PATH).read_text(encoding="utf-8")
    assert_active_workflow_refs(workflow_source)
    retired = all_retired_workflow_refs()
    for candidate in sorted(retired):
        assert_rejected_symmetric_mutation(
            workflow_source, C0_STAGE_DISPATCHER_PATH, candidate,
            "retired Workflow trigger reintroduced",
        )
    for required_u0 in REQUIRED_U0_TRIGGER_PATHS:
        assert_rejected_symmetric_mutation(
            workflow_source, required_u0, "",
            "missing STM32U0 research/evidence trigger",
        )
    assert_rejected_symmetric_mutation(
        workflow_source, C0_STAGE_DISPATCHER_PATH, "",
        "stale/missing Workflow paths",
    )
    assert_rejected_symmetric_mutation(
        workflow_source, C0_STAGE_DISPATCHER_PATH,
        ".github/workflows/does-not-exist.yml", "stale/missing Workflow paths",
    )
    assert_rejected_symmetric_mutation(
        workflow_source, C0_STAGE_DISPATCHER_PATH,
        "data/device-catalog/production/icpn-v1-manifest.json",
        "forbidden Production trigger",
    )
    for event in ("push", "pull_request"):
        assert_rejected_trigger_mutation(
            workflow_source, event, C0_STAGE_DISPATCHER_PATH, ""
        )
    print("STM32 family parity, 25 retired names, U0, C0 and Production negative controls: PASS")
    assert affected_families(["data/device-catalog/research/stm32c0_phase_c0_2_discovery.py"]) == ["stm32c0"]
    assert affected_families(["data/device-catalog/research/stm32c0_phase_c0_3_policy.py"]) == ["stm32c0"]
    assert affected_families(["data/device-catalog/research/stm32c0_phase_c0_4_admission.py"]) == ["stm32c0"]
    assert affected_families(["data/device-catalog/research/test_stm32c0_phase_c0_5_publication.py"]) == ["stm32c0"]
    assert affected_families(["data/device-catalog/research/device-catalog-phase4.5c-stm32f0-policy.md"]) == ["stm32f0"]
    assert affected_families([".github/workflows/device-catalog-stm32f2-bounded-validation.yml"]) == ["stm32f2"]
    assert affected_families(["data/device-catalog/research/openocd-parts-canonical.csv"]) == list(FAMILIES)
    assert affected_families([RUNNER_PATH]) == []
    assert affected_families(["data/device-catalog/production/icpn-v1-manifest.json"]) == []
    assert affected_families([
        RUNNER_PATH,
        "data/device-catalog/research/stm32g0-commercial-icpn.csv",
    ]) == ["stm32g0"]
    for family in FAMILIES:
        assert command_profile(family), family
        assert RUNNERS[family]
    print("device-catalog-family-ci self-test: PASS")


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    detect = subparsers.add_parser("detect")
    detect.add_argument("--base", required=True)
    detect.add_argument("--head", required=True)

    run = subparsers.add_parser("run")
    run.add_argument("--family", choices=FAMILIES, required=True)

    subparsers.add_parser("self-test")

    args = parser.parse_args()
    if args.command == "detect":
        families = affected_families(changed_paths_from_git(args.base, args.head))
        print(json.dumps(matrix_for(families), separators=(",", ":")))
        return 0
    if args.command == "run":
        run_family(args.family)
        return 0
    self_test()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
