#!/usr/bin/env python3
"""Route PPU release changes to the heavy PPU network qualification gates.

The PPU release workflow owns two different risks:

1. packaging / ARMv7 runtime integrity; and
2. network commissioning / Static IPv4 behavior.

A change in the packaged PPU payload may require (1) without plausibly changing
(2). In particular, ADR-0002 OpenOCD software-qualification projection is part
of plasma_web and therefore changes the PPU payload, but it must not force the
Static IPv4 fault-injection/repeatability suite.

Input is a newline-separated changed-file list on stdin. Output is exactly
"true" or "false" for workflow consumption.
"""

from __future__ import annotations

import argparse
from fnmatch import fnmatchcase
from pathlib import Path
import sys
from collections.abc import Iterable


NETWORK_EXACT = frozenset(
    {
        ".github/workflows/persistent-integration-host.yml",
        "tools/qualification/ppu-network-phase1-acceptance.py",
        "tools/qualification/ppu-network-phase2-acceptance.py",
        "tools/qualification/virtual-ppu-network-lab.py",
        "tools/qualification/static-ipv4-fault-injection-lab.py",
        "tools/qualification/static-ipv4-fault-injection-repeatability.py",
        "tools/qualification/private-ppu-evidence-verifier.py",
        "tools/diagnostics/ci-environment-fingerprint.py",
        "tools/qualification/static-ipv4-fault-helper.py",
        "tools/qualification/manager-network-commissioning-crash-injector.py",
        "software/python/pyproject.toml",
        "software/python/plasma_web/gateway.py",
        "software/python/plasma_web/gateway_base.py",
        "software/python/plasma_web/gateway_runner.py",
        "software/python/plasma_web/gateway_phase2.py",
        "software/python/plasma_web/gateway_phase3.py",
        "software/python/plasma_web/controller_admission.py",
        "software/python/plasma_web/ppu_network_settings.py",
        "software/python/plasma_web/ppu_network_activation.py",
        "software/python/tests/test_ppu_network_phase1_acceptance.py",
        "software/python/tests/test_ppu_network_phase2_bootstrap.py",
        "software/python/tests/test_ppu_network_activation.py",
        "software/python/tests/test_ppu_network_activation_rest.py",
        "software/python/tests/test_ppu_network_settings.py",
        "software/python/tests/test_ppu_network_settings_rest.py",
        "controller/manager/tests/test_manager_network_commissioning.py",
        "controller/manager/tests/test_manager_network_commissioning_rest.py",
        "software/python/tests/test_virtual_ppu_network_lab.py",
        "software/python/tests/test_static_ipv4_fault_injection_lab.py",
        "software/python/tests/test_persistent_integration_host_security.py",
        "controller/manager/tests/test_manager_ps_only_topology.py",
    }
)

NETWORK_PREFIXES = (
    "controller/manager/src/plasma_manager/network_",
    "software/python/plasma_server/network_",
)


def requires_network_qualification(paths: Iterable[str]) -> bool:
    for raw in paths:
        path = raw.strip()
        if not path:
            continue
        if path in NETWORK_EXACT:
            return True
        if any(path.startswith(prefix) for prefix in NETWORK_PREFIXES):
            return True
    return False


def requires_ps_kit(paths: Iterable[str], event: str) -> bool:
    """Reuse the Z2 workflow's ordered original path filter as the kit scope.

    The marked additional paths are PPU acceptance-only. Unknown/empty scope
    fails closed; unrelated changes beside a recognized PPU-only input do not
    force a kit. PR and main use the same ownership split.
    """
    if event not in ("push", "pull_request"):
        return True
    source = (Path(__file__).resolve().parents[2] / ".github/workflows/z2-ps-release.yml").read_text()
    section = source.split(f"  {event}:\n", 1)[1].split("\nconcurrency:", 1)[0]
    if event == "push":
        section = section.split("\n  pull_request:", 1)[0]
    original, extra = section.split("# PPU-only acceptance inputs (CBO-1B)", 1)
    def patterns(block: str) -> list[str]:
        return [line.strip().split('"', 2)[1] for line in block.splitlines()
                if line.startswith('      - "')]
    # Branch entries in this workflow are unquoted; only paths are selected.
    kit_patterns, ppu_patterns = patterns(original), patterns(extra)
    def matches(path: str, entries: list[str]) -> bool:
        selected = False
        for pattern in entries:
            if fnmatchcase(path, pattern.lstrip("!")):
                selected = not pattern.startswith("!")
        return selected
    changed = [path.strip() for path in paths if path.strip()]
    return any(matches(path, kit_patterns) for path in changed) or not any(
        matches(path, ppu_patterns) for path in changed
    )


def self_test() -> None:
    positives = (
        "controller/manager/tests/test_manager_network_commissioning.py",
        "controller/manager/tests/test_manager_network_commissioning_rest.py",
        "controller/manager/tests/test_manager_ps_only_topology.py",
        "controller/manager/src/plasma_manager/network_commissioning.py",
        "software/python/plasma_web/ppu_network_settings.py",
        "tools/qualification/static-ipv4-fault-injection-repeatability.py",
        "software/python/plasma_web/gateway.py",
        "software/python/plasma_web/controller_admission.py",
        "software/python/plasma_web/ppu_network_activation.py",
        "software/python/plasma_web/gateway_phase2.py",
        "software/python/tests/test_static_ipv4_fault_injection_lab.py",
    )
    negatives = (
        "scripts/ppu-release.py",
        "scripts/ppu-runtime.py",
        "software/python/plasma_core/errors.py",
        "software/python/plasma_interfaces/transport.py",
        "software/python/plasma_server/execution_router.py",
        "ps/bootstrap/ppu-bootstrap-deployment.py",
        "ps/bootstrap/ppu-bootstrap-service.py",
        "scripts/ppu_deploy_api.py",
        "scripts/ppu_unified_deployment.py",
        "software/python/tests/test_ppu_bundle_v3_packages_contract.py",
        "release/openocd-qualification/openocd-0.12.0-stm32f103-v6.json",
        "release/openocd.json",
        "software/python/plasma_web/openocd_software_qualification.py",
        "software/python/tests/test_openocd_software_qualification_v1.py",
        "data/ic-support/profiles/programming/stm32f1-high-density-flash-v0.json",
        "data/device-catalog/research/stm32f1-commercial-icpn.csv",
        "docs/architecture/openocd-software-qualification-v6.md",
    )

    for path in positives:
        assert requires_network_qualification([path]), path
    for path in negatives:
        assert not requires_network_qualification([path]), path
    assert requires_network_qualification([negatives[0], positives[2]])
    assert not requires_network_qualification(negatives)
    assert not requires_network_qualification([])
    assert not requires_network_qualification(["", "  "])
    for event in ("push", "pull_request"):
        assert not requires_ps_kit(["tools/qualification/ppu-network-phase1-acceptance.py"], event)
        assert not requires_ps_kit(["controller/manager/src/plasma_manager/network_commissioning.py"], event)
        assert requires_ps_kit(["tools/qualification/ppu-network-phase1-acceptance.py", "software/native/swd/new.c"], event)
        assert requires_ps_kit(["scripts/ppu-runtime.py"], event)
        assert requires_ps_kit([".github/workflows/z2-ps-release.yml"], event)
        assert requires_ps_kit([], event)
    assert requires_ps_kit([], "workflow_dispatch")
    print("PPU network and PS kit trigger self-test: PASS")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--kit-scope", choices=("push", "pull_request"))
    args = parser.parse_args()

    if args.self_test:
        self_test()
        return 0

    changed = [line.strip() for line in sys.stdin if line.strip()]
    required = requires_ps_kit(changed, args.kit_scope) if args.kit_scope else requires_network_qualification(changed)
    print("true" if required else "false")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
