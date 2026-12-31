#!/usr/bin/env python3
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import textwrap
import importlib.util
import shutil
import tempfile
from fnmatch import fnmatchcase
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
REGISTRY = ROOT / ".github" / "ci-workstreams.json"


def read(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def require(text: str, needle: str, *, owner: str) -> None:
    if needle not in text:
        raise SystemExit(f"{owner}: required CI boundary token missing: {needle}")


def require_count(text: str, needle: str, count: int, *, owner: str) -> None:
    actual = text.count(needle)
    if actual != count:
        raise SystemExit(
            f"{owner}: required CI boundary token count drift: {needle}; "
            f"expected {count}, got {actual}"
        )


def forbid(text: str, needle: str, *, owner: str) -> None:
    if needle in text:
        raise SystemExit(f"{owner}: forbidden cross-domain CI coupling present: {needle}")


def validate_workstream_registry() -> None:
    payload = json.loads(REGISTRY.read_text(encoding="utf-8"))
    if payload.get("schema_version") != 1 or payload.get("status") != "current":
        raise SystemExit("CI workstream registry must be schema_version=1 and status=current")

    workstreams = payload.get("workstreams")
    if not isinstance(workstreams, dict):
        raise SystemExit("CI workstream registry workstreams must be an object")

    expected_keys = {"sw_ppu", "icpn", "ai_ic_support", "repo"}
    if set(workstreams) != expected_keys:
        raise SystemExit(
            f"CI workstream registry must contain exactly {sorted(expected_keys)}; "
            f"got {sorted(workstreams)}"
        )

    expected_labels = {
        "sw_ppu": "SW/PPU",
        "icpn": "ICPN",
        "ai_ic_support": "AI IC Support",
        "repo": "REPO",
    }
    seen_workflows: dict[str, str] = {}
    for key, expected_label in expected_labels.items():
        item = workstreams[key]
        if item.get("label") != expected_label:
            raise SystemExit(
                f"CI workstream {key} label drift: expected {expected_label!r}, "
                f"got {item.get('label')!r}"
            )
        workflows = item.get("core_workflows")
        if not isinstance(workflows, list) or not workflows:
            raise SystemExit(f"CI workstream {key} must own at least one core workflow")
        for workflow in workflows:
            if not isinstance(workflow, str) or not workflow.startswith(".github/workflows/"):
                raise SystemExit(f"CI workstream {key} has invalid workflow path: {workflow!r}")
            path = ROOT / workflow
            if not path.is_file():
                raise SystemExit(f"CI workstream {key} references missing workflow: {workflow}")
            previous = seen_workflows.get(workflow)
            if previous is not None:
                raise SystemExit(
                    f"workflow {workflow} has multiple primary workstreams: {previous}, {key}"
                )
            seen_workflows[workflow] = key

    required_core_ownership = {
        ".github/workflows/python-tests.yml": "sw_ppu",
        ".github/workflows/ppu-release.yml": "sw_ppu",
        ".github/workflows/z2-ps-release.yml": "sw_ppu",
        ".github/workflows/persistent-integration-host.yml": "sw_ppu",
        ".github/workflows/openocd-software-qualification.yml": "sw_ppu",
        ".github/workflows/device-catalog-validation.yml": "icpn",
        ".github/workflows/device-catalog-stm32-family-validation.yml": "icpn",
        ".github/workflows/ic-support-validation.yml": "ai_ic_support",
        ".github/workflows/ic-evidence-live-validation.yml": "ai_ic_support",
        ".github/workflows/repository-contracts.yml": "repo",
    }
    for workflow, expected_owner in required_core_ownership.items():
        actual_owner = seen_workflows.get(workflow)
        if actual_owner != expected_owner:
            raise SystemExit(
                f"workflow {workflow} ownership drift: expected {expected_owner}, got {actual_owner}"
            )

    invariants = payload.get("invariants")
    if not isinstance(invariants, dict) or not invariants:
        raise SystemExit("CI workstream registry invariants must be a non-empty object")
    false_invariants = sorted(key for key, value in invariants.items() if value is not True)
    if false_invariants:
        raise SystemExit(f"CI workstream registry has non-true invariants: {false_invariants}")



def validate_catalog_family_trigger_parity() -> None:
    """Fail closed when the shared STM32 dispatcher silently omits U0 or stale YAML paths."""
    workflow = read("device-catalog-stm32-family-validation.yml")
    required = {
        "data/device-catalog/research/*stm32u0*",
        "data/device-catalog/research/evidence/stm32u0*/**",
        ".github/workflows/device-catalog-stm32c0-stage-dispatch.yml",
    }
    event_paths: dict[str, set[str]] = {}
    current_event: str | None = None
    in_paths = False
    for line in workflow.splitlines():
        if line in ("  push:", "  pull_request:"):
            current_event = line.strip().rstrip(":")
            event_paths[current_event] = set()
            in_paths = False
        elif current_event and line.startswith("  ") and not line.startswith("    ") and line.strip():
            current_event = None
            in_paths = False
        elif current_event and line == "    paths:":
            in_paths = True
        elif current_event and in_paths and line.startswith("      - "):
            event_paths[current_event].add(line[8:].strip().strip("'\\\""))

    for event in ("push", "pull_request"):
        paths = event_paths.get(event)
        if paths is None:
            raise SystemExit(f"STM32 family dispatcher missing {event} paths")
        missing = required - paths
        if missing:
            raise SystemExit(f"{event}: STM32 dispatcher trigger parity missing: {sorted(missing)}")
        for path in paths:
            if path.startswith(".github/workflows/") and not (ROOT / path).is_file():
                raise SystemExit(f"{event}: stale workflow trigger reference: {path}")
        if any(path.startswith("data/device-catalog/production/") for path in paths):
            raise SystemExit(f"{event}: forbidden Production trigger in family dispatcher")
    if event_paths["push"] != event_paths["pull_request"]:
        raise SystemExit("STM32 family dispatcher PR/main trigger parity drift")

    # Negative controls guard the intentionally retired stage filenames.
    retired = {
        ".github/workflows/device-catalog-stm32c0-c01-foundation-validation.yml",
        ".github/workflows/device-catalog-stm32c0-c02-discovery-validation.yml",
        ".github/workflows/device-catalog-stm32c0-c03-metadata-validation.yml",
        ".github/workflows/device-catalog-stm32c0-c04-admission-validation.yml",
        ".github/workflows/device-catalog-stm32c0-c05-publication-validation.yml",
    }
    for event in ("push", "pull_request"):
        if event_paths[event].intersection(retired):
            raise SystemExit(f"{event}: retired STM32C0 workflow trigger unexpectedly reintroduced")

    u5 = read("device-catalog-stm32u5-catalog-runtime-governance-correction-validation.yml")
    if ".github/workflows/device-catalog-stm32u5-hil-observer-debug-readiness-validation.yml" in u5:
        raise SystemExit("STM32U5 governance trigger still refers to a missing workflow")

def validate_p1_path_filter_contracts() -> None:
    """Keep targeted CI noise reductions without losing cross-layer acceptance."""
    poc = "software/python/plasma_web/nxp_mcxn236_blhost_compat_poc.py"
    # The compatibility PoC is independently tested by python-tests; it is not
    # a Product/PPU/Browser/QEMU runtime dependency. Preserve positive filters
    # for real runtime modules and require ordered exclusions for both events.
    for name, positive, occurrences in (
        ("mock-cd.yml", "software/python/**", 2),
        ("mock-cd-browser.yml", "software/python/**", 2),
        ("z2-ps-release.yml", "software/python/plasma_web/**", 2),
    ):
        source = read(name)
        owner = f"P1 research-only PoC routing: {name}"
        positive_marker = f'"{positive}"'
        negative_marker = f'"!{poc}"'
        require_count(source, positive_marker, occurrences, owner=owner)
        require_count(source, negative_marker, occurrences, owner=owner)
        cursor = 0
        for _ in range(occurrences):
            start = source.find(positive_marker, cursor)
            exclusion = source.find(negative_marker, start)
            next_positive = source.find(positive_marker, start + len(positive_marker))
            if start < 0 or exclusion < start or (
                next_positive >= 0 and exclusion > next_positive
            ):
                raise SystemExit(f"{owner}: ordered paths exclusion was lost")
            cursor = exclusion + len(negative_marker)

    # The repository-wide docs contract owns docs/README.md. These dedicated
    # jobs do not consume that file; retain their own domain document triggers.
    for name in (
        "device-catalog-st-c5-host-loader-table-v1.yml",
        "kl25-installed-backend-lock-root-v1.yml",
        "plasma-armv7-barrier-hil-a-contract.yml",
        "plasma-codex-hardware-parity.yml",
        "plasma-codex-swpc-preflight.yml",
        "plasma-codex-z2-login.yml",
        "plasma-codex-z2-readiness.yml",
        "plasma-hil-a15-armv7-qemu.yml",
    ):
        forbid(read(name), "docs/README.md", owner=f"P1 docs trigger: {name}")

    # Full installer acceptance stays explicit. The Controller runtime
    # packaging recipe alone needs Linux PR acceptance; ordinary Web,
    # Manager and Catalog changes must not fan out into packaging.
    for name in (
        "macos-control-station-installer.yml",
        "windows-control-station-installer.yml",
    ):
        source = read(name)
        require(source, "  workflow_dispatch:", owner=f"Explicit packaging: {name}")
        forbid(source, "  push:", owner=f"Explicit packaging: {name}")
        forbid(source, "  pull_request:", owner=f"Explicit packaging: {name}")

    source = read("control-station-runtime.yml")
    require(source, "  workflow_dispatch:", owner="Controller explicit full platform packaging")
    forbid(source, "  push:", owner="Controller packaging: no post-merge duplication")
    header = source.split("\nconcurrency:", 1)[0]
    pr_paths = {line.strip().split('"', 2)[1]
                for line in header.split("  pull_request:\n", 1)[1].splitlines()
                if line.strip().startswith('- "')}
    assert pr_paths == {
        ".github/workflows/control-station-runtime.yml",
        ".github/actions/**",
        "tools/ci/seal-packages.sh",
        "tools/ci/component-artifact-cache.py",
        "tools/qualification/control-station-runtime-acceptance.py",
        "tools/qualification/control-station-runtime-smoke.py",
        "tools/qualification/linux-control-station-package-acceptance.py",
        "controller/utilities/install/control-station-wheelhouse.py",
        "controller/packaging/**",
        "software/python/requirements/**",
        "controller/web/scripts/build-product.mjs",
        "controller/web/scripts/validate-product-runtime.mjs",
    }, ("Controller packaging PR recipe scope", pr_paths)
    for path in ("controller/packaging/tools/macos-control-station-pkg.py",
                 "controller/packaging/tools/linux-control-station-package.py",
                 "controller/packaging/tools/windows-control-station-msi.py",
                 "controller/packaging/tools/control-station-runtime.py",
                 "controller/packaging/tools/control-station-release.py"):
        assert any(fnmatchcase(path, pattern) for pattern in pr_paths), ("Controller packaging tool", path)
    require(source, "github.event_name == 'pull_request' && '[\"ubuntu-latest\"]'",
            owner="Controller packaging Linux-only PR acceptance")

    source = read("product-release.yml")
    trigger_count = sum(
        line.strip() == '- "release/product.json"'
        for line in source.splitlines()
    )
    if trigger_count != 2:
        raise SystemExit(
            "P1 release: product-release.yml: expected 2 product manifest path entries, "
            f"got {trigger_count}"
        )
    forbid(source, '"release/**"', owner="P1 release: product-release.yml")

    # Changes to every P1-owned workflow must exercise this guard.
    repository_contracts = read("repository-contracts.yml")
    for name in (
        "mock-cd.yml",
        "mock-cd-browser.yml",
        "control-station-runtime.yml",
        "product-release.yml",
        "kl25-installed-backend-lock-root-v1.yml",
        "plasma-armv7-barrier-hil-a-contract.yml",
        "plasma-codex-hardware-parity.yml",
        "plasma-codex-swpc-preflight.yml",
        "plasma-codex-z2-login.yml",
        "plasma-codex-z2-readiness.yml",
        "plasma-hil-a15-armv7-qemu.yml",
    ):
        # Count only event path entries; the independent router may also
        # reference a workflow when selecting its CI contract owner.
        require_count(
            repository_contracts.split("\nconcurrency:", 1)[0],
            f'".github/workflows/{name}"', 2,
            owner=f"P1 CI trigger governance: {name}",
        )
    router = repository_contracts.split("ci_boundary_exact = {", 1)[1].split("}", 1)[0]
    require(router, '".github/workflows/control-station-runtime.yml"',
            owner="Controller packaging contract router")
    require(router, '".github/workflows/python-icpn-sqlite.yml"',
            owner="ICPN contract router")
    require(repository_contracts, '"**/*.md"', owner="REPO docs contract")
    require(
        read("openocd-software-qualification.yml"),
        '"release/openocd-qualification/*stm32f1*.json"',
        owner="OpenOCD qualification remains independent",
    )



def validate_component_build_boundaries() -> None:
    """Match product triggers against the actual packaged source closure."""
    def declared_tuple(path: str, name: str) -> tuple:
        module = ast.parse((ROOT / path).read_text(encoding="utf-8"))
        for node in module.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == name for target in node.targets
            ):
                return ast.literal_eval(node.value)
        raise AssertionError(name)

    def paths_for(workflow: str, event: str) -> list[str]:
        section = workflow.split(f"  {event}:\n", 1)[1]
        result = []
        in_paths = False
        for line in section.splitlines():
            if line and not line.startswith("    "):
                break
            if line == "    paths:":
                in_paths = True
                continue
            if line.startswith("    ") and not line.startswith("      "):
                in_paths = False
            if in_paths and line.strip().startswith('- "'):
                result.append(line.strip().split('"', 2)[1])
        return result

    def routes(patterns: list[str], path: str) -> bool:
        selected = False
        for pattern in patterns:
            if fnmatchcase(path, pattern.lstrip("!")):
                selected = not pattern.startswith("!")
        return selected

    installer = "ps/bootstrap/ppu-bootstrap-installer.py"
    # RAO M2-01: installed names resolve to PS source roots through the installer's
    # own control_plane_source(); this check never re-derives that mapping.
    import importlib.util
    spec = importlib.util.spec_from_file_location("ci_domain_bootstrap_installer", ROOT / installer)
    bootstrap_installer = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = bootstrap_installer
    spec.loader.exec_module(bootstrap_installer)
    control = [bootstrap_installer.control_plane_source(ROOT, name).relative_to(ROOT).as_posix()
               for name in bootstrap_installer.control_plane_files()]
    # The archive exclusion inventory is logical; CI routes physical source paths.
    catalog = [("controller/storage/src/" if name.endswith("/__init__.py")
                else "software/python/") + name
               for name in declared_tuple("scripts/ppu-runtime.py", "CATALOG_ONLY_MODULES")]
    negatives = (
        "controller/storage/src/plasma_web/catalog_product_projection/__init__.py",
        "software/python/plasma_web/catalog_product_projection.py",
        "controller/storage/src/plasma_web/catalog_sqlite_selector/__init__.py",
        "software/python/plasma_web/catalog_sqlite_selector.py",
        "software/python/plasma_web/catalog_sqlite_repository.py",
        "controller/storage/src/plasma_web/catalog_sqlite_repository/__init__.py",
        "controller/storage/src/plasma_web/catalog_sqlite_repository/__main__.py",
        "controller/manager/config/manager.example.yaml",
        "utilities/plasmactl/backends/plasmactl-local-control-station",
        "scripts/codex-cloud-worker.sh",
        "demo/tools/mock-cd.py",
        "demo/tools/mock-cd-browser-stack.py",
        "controller/bff/tests/managed-bff-behavior.test.mjs",
        "controller/integration/tests/read-binary-bff-manager-http.test.mjs",
        "controller/packaging/tools/control-station-runtime.py",
        "controller/utilities/install/control-station-wheelhouse.py",
        "release/openocd-qualification/new-family-source-lock.json",
        "release/physical-compatibility/catalog-only.json",
        "data/device-catalog/production/icpn-v1-manifest.json",
    )
    for name, events in (
        ("z2-ps-release.yml", ("pull_request", "push")),
        ("ppu-bootstrap.yml", ("pull_request", "push")),
    ):
        source = read(name)
        for event in events:
            paths = paths_for(source, event)
            for path in control:
                if not routes(paths, path):
                    raise SystemExit(f"{name}/{event}: shipped control-plane input not routed: {path}")
            for path in negatives + tuple(catalog):
                if routes(paths, path):
                    raise SystemExit(f"{name}/{event}: non-payload input triggers release: {path}")
            if name != "ppu-bootstrap.yml":
                for path in ("release/product.json", "software/mock/src/plasma_server/mock_ppu/__init__.py",
                             "software/python/plasma_interfaces/linux_mmio.py"):
                    if not routes(paths, path):
                        raise SystemExit(f"{name}/{event}: actual payload input not routed: {path}")
    for event in ("pull_request", "push"):
        # Reuse the real pytest suite ownership contract, not a second list.
        patterns = declared_tuple("software/python/tests/conftest.py", "_CI_ICPN_SQLITE_PATTERNS")
        ps_paths = paths_for(read("python-tests.yml"), event)
        icpn_paths = paths_for(read("python-icpn-sqlite.yml"), event)
        for pattern in patterns:
            # This mixed file also contains packaging cases. Do not narrow it.
            if pattern == "test_manager_device_selector.py":
                assert routes(ps_paths, "software/python/tests/" + pattern)
                continue
            path = "software/python/tests/" + pattern
            assert path in icpn_paths, (event, path)
            assert "!" + path in ps_paths, (event, path)
            example = path.replace("*", "cida_fixture")
            assert routes(icpn_paths, example), (event, example)
            for workflow in ("python-tests.yml", "mock-cd.yml", "mock-cd-browser.yml"):
                assert not routes(paths_for(read(workflow), event), example), (workflow, event, example)
        # Shared fixtures and ordinary runtime tests must remain on the PS path.
        for path in ("software/python/tests/conftest.py", "software/python/tests/test_programming_batch_repeat.py"):
            assert routes(ps_paths, path), (event, path)
        browser_contract = "software/python/tests/test_mock_cd_browser_contract.py"
        assert not routes(ps_paths, browser_contract), (event, browser_contract)
        assert routes(paths_for(read("mock-cd-browser.yml"), event), browser_contract), (event, browser_contract)
        assert not routes(paths_for(read("mock-cd.yml"), event), browser_contract), (event, browser_contract)
        assert "--plasma-ci-suite=mock-browser" in read("mock-cd-browser.yml")
        mock_contract = "software/python/tests/test_mock_cd_contract.py"
        governance_contract = "software/python/tests/test_workflow_rationalization.py"
        assert not routes(ps_paths, mock_contract), (event, mock_contract)
        assert not routes(ps_paths, governance_contract), (event, governance_contract)
        assert routes(paths_for(read("mock-cd.yml"), event), mock_contract), (event, mock_contract)
        assert routes(paths_for(read("repository-contracts.yml"), event), governance_contract), (event, governance_contract)
        assert "--plasma-ci-suite=mock-cd" in read("mock-cd.yml")
        assert "--plasma-ci-suite=ci-governance" in read("repository-contracts.yml")
        assert "if: steps.route.outputs.ci_boundaries == 'true'" in read("repository-contracts.yml")
        ps_workflow = read("python-tests.yml")
        assert "Scope product tests for a verifier-only delta" in ps_workflow
        assert '"$changes" == "tools/ci/merged-validation-evidence.py"' in ps_workflow
        assert "needs.scope.outputs.product == 'true'" in ps_workflow
        assert "python3 tools/ci/merged-validation-evidence.py self-test" in ps_workflow
        catalog_workflow = read("device-catalog-validation.yml")
        assert "STM32F2Phase43GAdmissionTests.test_generic_writer_is_exact_and_idempotent_in_sandbox" in catalog_workflow
        assert "STM32F2Phase43GAdmissionTests.test_writer_rejects_unbound_canonical_drift" in catalog_workflow
        assert "python data/device-catalog/research/test_stm32f4_historical_replay.py" in catalog_workflow
        for workflow in ("python-tests.yml", "mock-cd.yml", "mock-cd-browser.yml"):
            for path in ("data/ic-support/research/stm32f7-qualification-candidates-v1.json",
                         "data/ic-support/test_stm32h7_single_bank_source_audit.py",
                         "data/device-catalog/production/icpn-v1-manifest.json"):
                assert not routes(paths_for(read(workflow), event), path), (workflow, event, path)
        # CIDA-B: Research and Qualification are Catalog CI inputs only.
        assert routes(paths_for(read("python-icpn-sqlite.yml"), event), "catalog/qualification/programming_qualification.py"), event
        for workflow in ("python-tests.yml", "mock-cd.yml", "mock-cd-browser.yml"):
            assert not routes(paths_for(read(workflow), event), "catalog/qualification/programming_qualification.py"), (workflow, event)
        manager_example = "controller/manager/config/manager.example.yaml"
        assert routes(paths_for(read("python-tests.yml"), event), manager_example)
        for workflow in ("python-tests.yml", "mock-cd.yml", "mock-cd-browser.yml", "repository-contracts.yml", "python-icpn-sqlite.yml"):
            for path in ("controller/storage/src/plasma_web/catalog_product_projection/__init__.py",
                         "controller/storage/src/plasma_web/catalog_sqlite_selector/__init__.py",
                         "controller/storage/src/plasma_web/catalog_sqlite_repository/__init__.py",
                         "controller/storage/src/plasma_web/catalog_sqlite_repository/__main__.py"):
                assert routes(paths_for(read(workflow), event), path), (workflow, event)
        assert routes(paths_for(read("ppu-bootstrap.yml"), event),
                      "software/python/tests/test_manager_bootstrap.py")
        for name in ("test_manager_network_commissioning.py", "test_manager_network_commissioning_rest.py",
                     "test_manager_ps_only_topology.py"):
            assert routes(paths_for(read("z2-ps-release.yml"), event), "controller/manager/tests/" + name)
        manager_source = "controller/manager/src/plasma_manager/asgi.py"
        for workflow in ("python-tests.yml", "mock-cd.yml", "mock-cd-browser.yml", "repository-contracts.yml", "z2-ps-release.yml"):
            assert routes(paths_for(read(workflow), event), manager_source), (workflow, event)
        for workflow in ("python-tests.yml", "mock-cd.yml", "mock-cd-browser.yml", "repository-contracts.yml"):
            assert routes(paths_for(read(workflow), event), "controller/manager/tests/test_manager_persistence_schema.py"), (workflow, event)
        assert routes(paths_for(read("python-batch-stress.yml"), event),
                      "controller/manager/src/plasma_manager/programming_batch.py")
        paths = paths_for(read("web-tests.yml"), event)
        assert not routes(paths, manager_example)
        assert "**" not in paths, "branch globs are not path globs"
        assert routes(paths, "utilities/plasmactl/backends/plasmactl-integration")
        assert not routes(paths, "scripts/plasmactl"), (event, paths)
        assert routes(paths, "controller/web/app/devices/ic-selector.tsx")
        assert routes(paths, "controller/bff/src/manager-bff.ts")
        assert routes(paths, "controller/bff/tests/managed-bff-behavior.test.mjs")
        assert routes(paths, "controller/integration/tests/read-binary-bff-manager-http.test.mjs")
        assert routes(paths, "controller/integration/tests/fixtures/manager-read-output-server.py")
        for mock_workflow in ("mock-cd.yml", "mock-cd-browser.yml"):
            assert routes(paths_for(read(mock_workflow), event), "controller/bff/src/manager-bff.ts")
            assert routes(paths_for(read(mock_workflow), event), "demo/tools/mock-cd.py")
            assert not routes(paths, "demo/tools/mock-cd.py")
            assert not routes(paths_for(read(mock_workflow), event), "controller/bff/tests/managed-bff-behavior.test.mjs")
            assert not routes(paths_for(read(mock_workflow), event), "controller/integration/tests/read-binary-bff-manager-http.test.mjs")
        assert routes(paths_for(read("mock-cd-browser.yml"), event), "demo/tools/mock-cd-browser-stack.py")
        assert not routes(paths_for(read("mock-cd.yml"), event), "demo/tools/mock-cd-browser-stack.py")
        for path in ("demo/tools/mock-cd.py", "demo/tools/mock-cd-browser-stack.py",
                     "controller/packaging/tools/control-station-runtime.py",
                     "controller/utilities/install/control-station-wheelhouse.py"):
            assert routes(paths_for(read("repository-contracts.yml"), event), path)
        for mock_source in ("software/mock/src/plasma_core/mock_flash/__init__.py",
                            "software/mock/src/plasma_core/mock_image_store/__init__.py",
                            "software/mock/src/plasma_core/mock_profile/__init__.py",
                            "software/mock/src/plasma_core/mock_profile_io/__init__.py",
                            "software/mock/src/plasma_interfaces/mock/__init__.py",
                            "software/mock/src/plasma_server/mock_resources/__init__.py",
                            "software/mock/src/plasma_server/mock_ppu/__init__.py",
                            "software/mock/src/plasma_server/mock_fleet_role/__init__.py",
                            "software/mock/src/plasma_server/mock_ppu/__main__.py",
                            "software/mock/src/plasma_server/mock_fleet_role/__main__.py",
                            "software/mock/src/plasma_web/mock_runtime_settings/__init__.py",
                            "software/mock/src/plasma_web/shared_image_mock_provider/__init__.py"):
            for workflow in ("z2-ps-release.yml", "python-tests.yml", "mock-cd.yml", "mock-cd-browser.yml"):
                assert routes(paths_for(read(workflow), event), mock_source), (workflow, event, mock_source)
        catalog_paths = paths_for(read("python-icpn-sqlite.yml"), event)
        for path in catalog:
            assert routes(catalog_paths, path), f"{event}: excluded PS module lacks Catalog owner: {path}"
    require_count(read("python-tests.yml"),
                  "if: steps.wheelhouse-scope.outputs.required == 'true'", 6,
                  owner="Controller wheelhouse test scope")
    require(read("web-tests.yml"), "node --test controller/web/tests/source-integration.test.mjs",
            owner="SWPC integration source-only Web contract")

    subprocess.run(["python3", str(ROOT / "tools/ci/merged-validation-evidence.py"), "self-test"], check=True)
    for workflow in ("mock-cd.yml", "web-tests.yml", "python-icpn-sqlite.yml"):
        contract = read(workflow)
        for event in ("pull_request", "push"):
            assert routes(paths_for(contract, event), "tools/ci/merged-validation-evidence.py"), (workflow, event)
        if workflow == "python-icpn-sqlite.yml":
            require(contract, "Verify affected Exact ICPNs against the Git base", owner=workflow)
        else:
            require(contract, "Verify merged PR validation evidence", owner=workflow)
        if workflow == "python-icpn-sqlite.yml":
            require(contract, "Upload Catalog component evidence", owner=workflow)
            require(contract, "github.ref == 'refs/heads/main' && github.run_attempt == 1", owner=workflow)
        else:
            require(contract, "Upload exact validation evidence", owner=workflow)
            require(contract, "github.event_name == 'push' && github.ref == 'refs/heads/main'", owner=workflow)
        require(contract, "pull-requests: read", owner=workflow)
    browser = read("mock-cd-browser.yml")
    require(browser, "Main Browser verification stays live", owner="Mock Browser safety")
    require(read("web-tests.yml"), "branches:\n      - main", owner="Web push only on main; PR owns branch validation")
    # Only reviewed hosted jobs opt into same-PR active reuse; Browser stays live.
    for workflow in ("mock-cd.yml", "web-tests.yml", "python-tests.yml", "ppu-release.yml"):
        require(read(workflow), "--previous-pr", owner=workflow)
        if workflow != "ppu-release.yml":
            for event in ("pull_request", "push"):
                for path in (".github/cbo-impact-shadow.py", ".github/cbo-impact-graph.json"):
                    assert routes(paths_for(read(workflow), event), path), (workflow, event, path)
    forbid(browser, "reuse-validation:", owner="Mock Browser safety")
    for workflow in ("python-tests.yml", "ppu-release.yml"):
        contract = read(workflow)
        require(contract, "Upload exact validation evidence", owner=workflow)
        require(contract, "promote-component", owner=workflow)
        require(contract, "promotion.json", owner=workflow)
        require(contract, "pull-requests: read", owner=workflow)
    require(read("python-tests.yml"), "if: steps.source-evidence.outputs.reuse != 'true'", owner="PS source reuse")
    require(read("ppu-release.yml"), "if: steps.packaging-evidence.outputs.reuse != 'true'", owner="PPU packaging reuse")
    require(read("repository-contracts.yml"), "Record complete CBO workflow routing inventory", owner="CI inventory")


def validate_research_product_isolation() -> None:
    """CIDA-B: Research is not Product; Product never depends on Research."""
    import importlib.util

    def load(name: str, path: str):
        spec = importlib.util.spec_from_file_location(name, ROOT / path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module

    def paths_for(workflow: str, event: str) -> list[str]:
        section = read(workflow).split(f"\n  {event}:", 1)[1]
        result, in_paths = [], False
        for line in section.splitlines():
            if line and not line.startswith("    "):
                break
            if line == "    paths:":
                in_paths = True
                continue
            if line.startswith("    ") and not line.startswith("      "):
                in_paths = False
            if in_paths and line.strip().startswith('- "'):
                result.append(line.strip().split('"', 2)[1])
        return result

    def routes(workflow: str, event: str, path: str) -> bool:
        text = read(workflow)
        if f"\n  {event}:" not in text:
            return False  # this event never runs the workflow
        patterns = paths_for(workflow, event)
        if not patterns:
            return True   # unfiltered event: every path runs it
        selected = False
        for pattern in patterns:
            if fnmatchcase(path, pattern.lstrip("!")):
                selected = not pattern.startswith("!")
        return selected

    wheelhouse = load("cida_wheelhouse", "controller/utilities/install/control-station-wheelhouse.py")
    cache = load("cida_component_cache", "tools/ci/component-artifact-cache.py")
    research_package = wheelhouse.RESEARCH_PACKAGE
    assert research_package == "catalog" and (ROOT / research_package / "qualification").is_dir()
    assert not (ROOT / research_package / "__init__.py").exists(), "Research root is a namespace, not a Product package"
    sources = wheelhouse.package_sources(ROOT / "software/python")
    assert not [p for p in sources if p.split(".", 1)[0] == research_package], "Research mapped into Product"
    # Product never imports Research (no lazy import, no fallback).
    research_stems = {path.stem for path in (ROOT / research_package).rglob("*.py")
                      if "tests" not in path.relative_to(ROOT / research_package).parts}
    research_modules: set[str] = set()
    for path in (ROOT / research_package).rglob("*.py"):
        parts = path.relative_to(ROOT).with_suffix("").parts
        research_modules |= {".".join(parts[:n]) for n in range(2, len(parts) + 1)}
    product_files = set()
    for directory in {*sources.values()}:
        product_files |= {p for p in Path(directory).rglob("*.py") if "__pycache__" not in p.parts}
    product_files |= {ROOT / "demo/tools/mock-cd.py", ROOT / "demo/tools/mock-cd-browser-stack.py"}
    for path in sorted(product_files):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""] if isinstance(node, ast.ImportFrom) and not node.level else [])
            for name in names:
                assert name.split(".", 1)[0] != research_package, f"Product imports Research: {path}: {name}"
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value.split(":", 1)[0] not in research_modules, f"Product names Research: {path}: {node.value}"
        if path.parent.name != "tests":
            assert path.stem not in research_stems or path.stem == "__init__", f"Research module resurrected in Product: {path}"
    # The Publisher's real import closure is Catalog CI's input, never Product CI's.
    closure = cache.catalog_import_closure(ROOT)
    research = [p for p in closure if p.startswith(research_package + "/")]
    shared = [p for p in closure if not p.startswith(research_package + "/")]
    assert research and shared
    product_workflows = ("python-tests.yml", "mock-cd.yml", "mock-cd-browser.yml", "z2-ps-release.yml",
                         "ppu-release.yml", "ppu-bootstrap.yml", "web-tests.yml")
    scenarios = {
        "research-crawler": "catalog/research/cida_fixture_crawler.py",
        "nxp-qualification": "catalog/qualification/nxp_cida_fixture_route_evidence.py",
        "st-qualification": "catalog/qualification/stm32cida_qualification.py",
        "microchip-qualification": "catalog/qualification/microchip_cida_fixture_route_evidence.py",
        "research-test": "catalog/tests/test_cida_fixture.py",
        "catalog-result": "data/device-catalog/production/icpn-v1-manifest.json",
    }
    for event in ("pull_request", "push"):
        for path in (*closure, *scenarios.values()):
            assert routes("python-icpn-sqlite.yml", event, path), (event, path)
        for path in (*research, *scenarios.values()):
            for workflow in product_workflows:
                assert not routes(workflow, event, path), (workflow, event, path)
        # Shared Product contracts (Data Model, Projection, SQLite reader) still
        # run the Product consumers as well as Catalog CI.
        for path in ("controller/storage/src/plasma_web/catalog_sqlite_repository/__init__.py",
                     "controller/storage/src/plasma_web/catalog_product_projection/__init__.py",
                     "software/python/plasma_web/device_catalog.py"):
            assert routes("python-icpn-sqlite.yml", event, path), (event, path)
            for workflow in ("python-tests.yml", "mock-cd.yml", "mock-cd-browser.yml"):
                assert routes(workflow, event, path), (workflow, event, path)
        # Runtime-only change: Runtime CI, not Catalog CI.
        runtime = "controller/manager/src/plasma_manager/asgi.py"
        assert routes("python-tests.yml", event, runtime) and not routes("python-icpn-sqlite.yml", event, runtime)


def validate_component_job_scope() -> None:
    """Execute the actual Workflow shell routers on synthetic Git commits."""
    def shell(workflow: str, step: str) -> str:
        section = read(workflow).split(f"      - name: {step}\n", 1)[1]
        block = section.split("        run: |\n", 1)[1]
        lines = []
        for line in block.splitlines():
            if line and not line.startswith("          "):
                break
            lines.append(line)
        return textwrap.dedent("\n".join(lines))

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        env = dict(os.environ, GIT_AUTHOR_NAME="CI fixture",
                   GIT_AUTHOR_EMAIL="ci@example.invalid", GIT_COMMITTER_NAME="CI fixture",
                   GIT_COMMITTER_EMAIL="ci@example.invalid")
        def git(*args: str) -> str:
            return subprocess.check_output(["git", *args], cwd=root, env=env, text=True).strip()
        git("init", "-q")
        git("commit", "--allow-empty", "-qm", "base")
        base = git("rev-parse", "HEAD")
        output = root / "scope-output"
        cases = (
            ("scripts/codex-cloud-worker.sh", False, False),
            ("demo/tools/mock-cd.py", False, False),
            ("tools/ci/component-artifact-cache.py", True, False),
            ("controller/utilities/install/control-station-wheelhouse.py", True, False),
            ("controller/packaging/tools/control-station-runtime.py", True, False),
            ("controller/packaging/tools/control-station-release.py", False, False),
            ("software/python/tests/test_unrelated.py", False, False),
            ("utilities/plasmactl/backends/plasmactl-integration", False, False),
            ("controller/manager/src/plasma_manager/asgi.py", True, False),
            ("controller/manager/tests/test_manager_asgi.py", True, False),
            ("controller/manager/tests/test_manager_sse.py", False, False),
            ("software/mock/src/plasma_server/mock_ppu/__init__.py", True, False),
            ("software/mock/src/plasma_server/mock_ppu/__main__.py", True, False),
            ("software/mock/src/plasma_server/mock_fleet_role/__main__.py", True, False),
            ("software/mock/src/plasma_web/mock_runtime_settings/__init__.py", True, False),
            ("software/mock/src/plasma_web/shared_image_mock_provider/__init__.py", True, False),
            ("controller/storage/src/plasma_web/catalog_sqlite_repository/__init__.py", True, False),
            ("controller/storage/src/plasma_web/catalog_sqlite_repository/__main__.py", True, False),
            ("controller/storage/src/plasma_web/catalog_product_projection/__init__.py", True, False),
            ("controller/storage/src/plasma_web/catalog_sqlite_selector/__init__.py", True, False),
            ("controller/web/app/devices/ic-selector.tsx", False, True),
            ("controller/bff/tests/managed-bff-behavior.test.mjs", False, True),
            ("controller/integration/tests/fixtures/manager-read-output-server.py", False, True),
            # CIDA-B: Research never re-keys or re-runs the Controller wheelhouse.
            ("catalog/research/cida_fixture_crawler.py", False, False),
            ("catalog/qualification/nxp_cida_fixture_route_evidence.py", False, False),
            ("catalog/qualification/stm32cida_qualification.py", False, False),
            ("catalog/qualification/microchip_cida_fixture_route_evidence.py", False, False),
            ("catalog/catalog_engineering_repository.py", False, False),
            ("catalog/tests/test_cida_fixture.py", False, False),
        )
        wheel = shell("python-tests.yml", "Scope Controller wheelhouse acceptance")
        web = shell("web-tests.yml", "Scope Web build versus integration-source contract")
        for path, wheel_expected, web_expected in cases:
            git("reset", "--hard", base)
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("fixture")
            git("add", path)
            git("commit", "-qm", path)
            for code, key, expected in ((wheel, "required", wheel_expected), (web, "web", web_expected)):
                output.write_text("")
                summary = root / "step-summary"
                subprocess.run(["bash", "-c", code], cwd=root,
                               env=dict(env, EVENT_NAME="push", BASE_SHA=base, PR_HEAD_SHA="",
                                        GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(summary)), check=True)
                actual = output.read_text().strip()
                assert actual == f"{key}={str(expected).lower()}", (path, actual)
        microchip = shell("device-catalog-microchip-l1-admission-v1.yml", "Scope Microchip original-source replay")
        microchip_tests = (
            "catalog/tests/test_route_evidence_admission.py",
            "catalog/tests/test_microchip_pic32mx_893_l1_admission.py",
            "catalog/tests/test_microchip_saml1x_route_evidence.py",
        )
        for changed_paths, expected in (
            *(( (path,), False) for path in microchip_tests),
            (microchip_tests, False),
            ((), True),
            (("catalog/qualification/programming_qualification.py",), False),
            (("catalog/qualification/route_evidence_admission.py",), False),
            (("data/device-catalog/research/microchip_l1_admission_queue_v1.py",), True),
            (("data/device-catalog/research/microchip-pic32mx-893-commercial-l1-v1.csv",), True),
            ((microchip_tests[0], "data/device-catalog/research/microchip-pic32mx-85-devid-route-v1.json"), True),
            (("unknown-input",), False),
            ((microchip_tests[0], "unknown-input"), False),
        ):
            git("reset", "--hard", base)
            for path in changed_paths:
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("fixture")
                git("add", path)
            git("commit", "--allow-empty", "-qm", "Microchip replay scope fixture")
            for event, comparison_base, required in (
                ("pull_request", base, expected),
                ("pull_request", "0"*40, True),
                ("workflow_dispatch", base, True),
            ):
                output.write_text("")
                subprocess.run(["bash", "-c", microchip], cwd=root,
                               env=dict(env, EVENT_NAME=event, BASE_SHA=comparison_base,
                                        HEAD_SHA=git("rev-parse", "HEAD"), GITHUB_OUTPUT=str(output)), check=True)
                assert output.read_text().strip() == f"required={str(required).lower()}", (changed_paths, event)
        # Unavailable comparison must fail closed to full validation.
        for code, key in ((wheel, "required"), (web, "web")):
            output.write_text("")
            subprocess.run(["bash", "-c", code], cwd=root,
                           env=dict(env, EVENT_NAME="push", BASE_SHA="0"*40, PR_HEAD_SHA="",
                                    GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(root / "step-summary")), check=True)
            assert output.read_text().strip() == f"{key}=true"


def validate_python_suite_split() -> None:
    """The parallel suites lose no file, and only a proven skip is accepted."""
    suites = ("general", "integration", "ps-ppu")
    source = read("python-tests.yml")
    tests = ROOT / "software/python/tests"
    config = (tests / "conftest.py").read_text(encoding="utf-8")
    values = {node.targets[0].id: node.value for node in ast.parse(config).body
              if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)}
    listed = {suite: set(ast.literal_eval(values[name].args[0])) for suite, name in (
        ("integration", "_CI_INTEGRATION_FILES"), ("ps-ppu", "_CI_PS_PPU_FILES"))}
    assert not listed["integration"] & listed["ps-ppu"]
    for name in listed["integration"] | listed["ps-ppu"]:
        assert (tests / name).is_file(), f"conftest.py lists a missing test file: {name}"
    for suite in suites:
        require_count(source, f"--plasma-ci-suite={suite} ", 1, owner="Python CI suite routing")
    policy = json.loads((ROOT / ".github/cbo-impact-graph.json").read_text(encoding="utf-8"))
    jobs = {"test", "test-integration", "test-ps-ppu"}
    assert set(policy["active_reuse"]["jobs"][".github/workflows/python-tests.yml"]) == jobs

    def script(step: str) -> str:
        block = source.split(f"      - name: {step}\n", 1)[1].split("        run: |\n", 1)[1]
        lines = []
        for line in block.splitlines():
            if line and not line.startswith("          "):
                break
            lines.append(line)
        return textwrap.dedent("\n".join(lines))

    manager = "controller/manager/src/plasma_manager/"
    with tempfile.TemporaryDirectory() as temp:
        root, output = Path(temp) / "repo", Path(temp) / "output"
        env = dict(os.environ, GIT_AUTHOR_NAME="CI fixture", GIT_AUTHOR_EMAIL="ci@example.invalid",
                   GIT_COMMITTER_NAME="CI fixture", GIT_COMMITTER_EMAIL="ci@example.invalid",
                   GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(Path(temp) / "summary"))

        def git(*args: str) -> str:
            return subprocess.check_output(["git", "-C", str(root), *args], env=env, text=True).strip()

        def write(path: str, text: str) -> None:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(text, encoding="utf-8")

        subprocess.run(["git", "init", "-q", str(root)], check=True)
        for path in ("poller.py", "persistence.py", "programming.py", "owner_authorization.py"):
            write(manager + path, path + "\nshared text for rename detection\n")
        for path in ("software/python/tests/test_manager_sse.py", "software/python/tests/conftest.py",
                     "software/python/plasma_core/protocol.py", "ps/runtime/ppu_site_worker.py", "docs/a.md"):
            write(path, "base\n")
        git("add", ".")
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD")

        def required(changes: dict[str, str | None], event: str = "pull_request", head: str | None = None) -> str:
            git("checkout", "-q", "--detach", base)
            for path, text in changes.items():
                git("rm", "-q", path) if text is None else write(path, text)
            git("add", "-A")
            git("commit", "--allow-empty", "-qm", "candidate")
            tip = git("rev-parse", "HEAD")
            git("checkout", "-q", "--detach", base)
            git("merge", "-q", "--no-ff", "-m", "merge", tip)
            output.write_text("")
            subprocess.run(["bash", "-c", script("Scope PS/PPU tests for a Controller-only PR")], cwd=root, check=True,
                           env=dict(env, GITHUB_EVENT_NAME=event, PR_HEAD_SHA=tip if head is None else head))
            return output.read_text().strip()

        poller = {manager + "poller.py": "changed\n"}
        for changes in (poller, {**poller, "software/python/tests/test_manager_sse.py": "changed\n"},
                        {**poller, "controller/manager/tests/test_manager_new.py": "new\n"}):
            assert required(changes) == "ps-ppu=false", changes
        for name, extra in {
            "safety contract": {manager + "programming.py": "changed\n"},
            "authorization": {manager + "owner_authorization.py": "changed\n"},
            "shared source": {"software/python/plasma_core/protocol.py": "changed\n"},
            "PPU source": {"ps/runtime/ppu_site_worker.py": "changed\n"},
            "shared fixture": {"software/python/tests/conftest.py": "changed\n"},
            "PPU test": {"software/python/tests/test_client_server.py": "new\n"},
            "documentation read by PPU tests": {"docs/a.md": "changed\n"},
            "workflow": {".github/workflows/python-tests.yml": "new\n"},
            "new Manager module": {manager + "unknown.py": "new\n"},
            "deleted Manager module": {manager + "persistence.py": None},
            "renamed Manager module": {manager + "persistence.py": None,
                                       manager + "observation.py": "persistence.py\nshared text for rename detection\n"},
            "unusual name": {"software/python/tests/test_manager_\n.py": "new\n"},
        }.items():
            assert required({**poller, **extra}) == "ps-ppu=true", name
        assert required({}) == "ps-ppu=true", "empty comparison"
        assert required(poller, event="push") == "ps-ppu=true", "main"
        assert required(poller, head="0" * 40) == "ps-ppu=true", "unproven PR head"
        assert required(poller, head="") == "ps-ppu=true", "missing PR head"

    def verdict(event: str = "pull_request", scope: dict | None = None, **changes: tuple[str, str]) -> bool:
        needs = {"scope": {"result": "success", "outputs": {"product": "true", "ps-ppu": "true"}, **(scope or {})},
                 "swd-openocd-native": {"result": "success", "outputs": {}}}
        for job in jobs:
            result, outcome = changes.get(job.replace("-", "_"), ("success", "success"))
            needs[job] = {"result": result, "outputs": {"tests": outcome} if outcome else {}}
        if "native" in changes:
            needs["swd-openocd-native"]["result"] = changes["native"][0]
        return subprocess.run(["bash", "-e", "-c", script("Require every Python test job")], capture_output=True,
                              env=dict(os.environ, NEEDS=json.dumps(needs), GITHUB_EVENT_NAME=event)).returncode == 0

    skipped, controller_only = ("skipped", ""), {"outputs": {"product": "true", "ps-ppu": "false"}}
    assert verdict() and verdict(test=("success", "reused"))
    assert verdict(scope=controller_only, test_ps_ppu=skipped)
    assert verdict(scope={"outputs": {"product": "false", "ps-ppu": "true"}}, test=skipped,
                   test_integration=skipped, test_ps_ppu=skipped, native=skipped)
    for job in ("test", "test_integration", "test_ps_ppu"):
        for state in (("failure", "failure"), ("cancelled", "cancelled"), skipped,
                      ("success", "skipped"), ("success", "")):
            assert not verdict(**{job: state}), (job, state)
    assert not verdict(native=("failure", "")) and not verdict(native=skipped)
    assert not verdict(event="push", scope=controller_only, test_ps_ppu=skipped)
    assert not verdict(scope=controller_only, test=skipped)
    assert not verdict(scope={"result": "failure", "outputs": {}}, test=skipped, test_integration=skipped,
                       test_ps_ppu=skipped, native=skipped)


def main() -> int:
    validate_catalog_family_trigger_parity()
    validate_python_suite_split()
    validate_workstream_registry()
    validate_p1_path_filter_contracts()
    validate_component_build_boundaries()
    validate_component_job_scope()
    validate_research_product_isolation()


    python_tests = read("python-tests.yml")
    pl_host = read("pl-z2-swd-gpio.yml")
    repository_contracts = read("repository-contracts.yml")
    ppu_release = read("ppu-release.yml")
    z2_release = read("z2-ps-release.yml")
    ai_support = read("ic-support-validation.yml")
    openocd_qualification = read("openocd-software-qualification.yml")
    engine_workflow = read("plasma-openocd-engine.yml")
    ppu_network_trigger = (ROOT / "tools/ci/ppu-network-trigger.py").read_text(encoding="utf-8")

    # Device Catalog owns user-selectable ICPN inventory. A data-only catalog
    # expansion must not fan out into the generic software or release domains.
    for token in (
        '"data/device-catalog/production/**"',
        '"data/device-catalog/research/*-commercial-icpn.csv"',
    ):
        forbid(python_tests, token, owner="SW/PPU Python/PL")
    forbid(ppu_release, '"data/device-catalog/production/**"', owner="SW/PPU PPU release")
    forbid(z2_release, '"data/device-catalog/production/**"', owner="SW/PPU Z2 release")

    # REPO governance tests are not SW/PPU source tests. Because python-tests
    # still owns the broad scripts/tests/** software-helper surface, explicitly
    # exclude this repository-boundary guard on both push and pull_request.
    require_count(
        python_tests,
        '"!scripts/tests/test-ci-domain-boundaries.py"',
        2,
        owner="SW/PPU Python/PL",
    )

    # Persistent L4 workflow policy is part of PPU qualification, not the
    # generic Python source-test trigger surface. Keep its dedicated security
    # test and workflow path bound to the PPU release gate, and route workflow
    # changes through repository CI-boundary governance as well.
    require(
        z2_release,
        '".github/workflows/persistent-integration-host.yml"',
        owner="SW/PPU persistent L4 qualification",
    )
    require(
        ppu_release,
        "software/python/tests/test_persistent_integration_host_security.py",
        owner="SW/PPU persistent L4 qualification",
    )
    require_count(
        repository_contracts,
        '".github/workflows/persistent-integration-host.yml"',
        3,
        owner="REPO persistent L4 governance",
    )

    # Python CI suites must be disjoint; generic SW/PPU tests cannot silently
    # absorb product packaging or ICPN/SQLite qualification.
    require(python_tests, "--plasma-ci-suite=general", owner="Python CI suite routing")
    icpn_tests = read("python-icpn-sqlite.yml")
    for anchor in ("HEAD^1", "HEAD^2", "refs/remotes/origin/main",
                   'git merge-base --is-ancestor "$DELTA_BASE" "$base"'):
        require(icpn_tests, anchor, owner="ICPN exact Git PR authority")
    require(icpn_tests, 'control-station-runtime.py validate-catalog-delta --base-sha "$base"',
            owner="ICPN Git accepted Exact delta")
    require(icpn_tests, 'control-station-runtime.py publish-catalog --output "$payload/product.sqlite3"',
            owner="ICPN direct Git projection")
    require(icpn_tests, '--plasma-ci-suite=icpn-sqlite', owner="ICPN SQLite suite")
    require(icpn_tests, 'pytest -q catalog/tests', owner="ICPN Research safety suite")
    for token in ('"data/device-catalog/**"', '"controller/storage/src/**"', '"catalog/qualification/**"',
                  '"catalog/research/**"', '"catalog/tests/**"'):
        require(icpn_tests, token, owner="ICPN SQLite path-filtered ownership")
    for token in ("CTD_EXACT_QUALIFICATION_SCOPE", "prepare-pytest", "promote-component --component icpn-catalog",
                  "restore --component icpn-catalog"):
        forbid(icpn_tests, token, owner="ICPN no historical qualification dependency")
    forbid(icpn_tests, '"software/python/**"', owner="ICPN SQLite no blanket PS trigger")
    require_count(
        repository_contracts.split("\nconcurrency:", 1)[0],
        '".github/workflows/python-icpn-sqlite.yml"',
        2,
        owner="ICPN SQLite workflow governance",
    )

    # Long-session Repeat / History / Journal performance contracts belong to
    # their own SW/PPU Batch Stress suite, not the routine Python PR suite.
    batch_stress = read("python-batch-stress.yml")
    require(batch_stress, "--plasma-ci-suite=batch-stress", owner="Batch Stress suite")
    require(batch_stress, "  workflow_dispatch:", owner="Batch Stress manual entry")
    for source_path in (
        "controller/manager/src/plasma_manager/programming_batch.py",
        "controller/manager/src/plasma_manager/programming.py",
        "software/python/tests/test_programming_batch_repeat.py",
        "software/python/tests/test_programming_batch_coordinator.py",
    ):
        require(batch_stress, f'"{source_path}"', owner="Batch Stress source routing")
    forbid(batch_stress, '"software/python/**"', owner="Batch Stress no blanket PS trigger")
    require_count(
        repository_contracts,
        '".github/workflows/python-batch-stress.yml"',
        2,
        owner="Batch Stress workflow governance",
    )
    suite_config = (ROOT / "software/python/tests/conftest.py").read_text(encoding="utf-8")
    for case in (
        "test_t04_repeat_100_accumulates_every_cycle",
        "test_long_session_keeps_every_cycle_with_bounded_memory_and_journal",
        "test_t21_status_and_history_reads_stay_bounded",
    ):
        require(suite_config, f'"{case}"', owner="Batch Stress selection")

    # Preserve positive ownership so trigger cleanup cannot be satisfied by
    # accidentally deleting the workflows' real source boundaries.
    # PS ownership: python-tests listens to software/python/** only.
    # PL ownership: dedicated pl-*.yml (pl-z2-swd-gpio covers pl/** host tests).
    require(python_tests, '"software/python/**"', owner="SW/PPU Python/PS")
    for pl_path in ('"pl/rtl/**"', '"pl/7010/**"', '"pl/7020/**"', '"pl/projects/**"', '"pl/tests/**"'):
        forbid(python_tests, pl_path, owner="SW/PPU Python/PS")
    forbid(python_tests, "software/python/tests pl/tests", owner="SW/PPU Python/PS")
    require(python_tests, "python -m pytest -q software/python/tests", owner="SW/PPU Python/PS")
    require(pl_host, '"pl/**"', owner="SW/PPU PL host contracts")
    require(pl_host, "python3 -m pytest -q pl/tests", owner="SW/PPU PL host contracts")
    require(z2_release, '"scripts/ppu-release.py"', owner="SW/PPU PPU release")
    require(z2_release, '"tools/ci/ppu-network-trigger.py"', owner="SW/PPU PPU network routing")
    require(ppu_release, "python tools/ci/ppu-network-trigger.py", owner="PPU network scope execution")
    require(ppu_release, "route-ppu-network:", owner="SW/PPU PPU network routing")
    require_count(
        ppu_release,
        "if: needs.route-ppu-network.outputs.network_changed == 'true'",
        4,
        owner="SW/PPU PPU network routing",
    )
    require(
        ppu_network_trigger,
        '"catalog/qualification/openocd_software_qualification.py"',
        owner="SW/PPU PPU network routing self-test",
    )
    require(
        ppu_network_trigger,
        '"release/openocd-qualification/openocd-0.12.0-stm32f103-v6.json"',
        owner="SW/PPU PPU network routing self-test",
    )
    require(
        ppu_network_trigger,
        '"software/python/plasma_web/ppu_network_activation.py"',
        owner="SW/PPU PPU network routing self-test",
    )
    require(
        repository_contracts,
        '"tools/ci/ppu-network-trigger.py"',
        owner="REPO PPU network routing governance",
    )
    require(z2_release, '"software/python/plasma_server/**"', owner="SW/PPU PPU release")
    require(ppu_release, "  workflow_call:", owner="PPU sole producer")
    forbid(ppu_release, "  pull_request:", owner="PPU sole producer")
    forbid(ppu_release, "  push:", owner="PPU sole producer")
    require_count(z2_release, "uses: ./.github/workflows/ppu-release.yml", 1,
                  owner="PPU sole automatic producer")
    require_count(ppu_release, "python scripts/ppu-runtime.py build", 1, owner="PPU build once")
    require_count(ppu_release, "python scripts/ppu-release.py", 1, owner="PPU package once")
    forbid(z2_release, "python scripts/ppu-runtime.py build", owner="Kit consumer only")
    forbid(z2_release, "python scripts/ppu-release.py", owner="Kit consumer only")
    require_count(ppu_release, "--release-sha256", 2, owner="Network consumers")
    require(z2_release, "needs.ppu-release.outputs.archive_sha256", owner="Kit digest binding")
    require(z2_release, "needs.ppu-release.outputs.artifact_name", owner="Kit same-run artifact")
    require(z2_release, '"scripts/z2-python-runtime.py"', owner="SW/PPU Z2 release")
    require(z2_release, '"software/python/plasma_server/**"', owner="SW/PPU Z2 release")

    # AI IC Support is a manufacturer-evidence / programming-method research
    # domain. It may bind a precise benchmark catalog input, but it must not own
    # software runtime, OpenOCD execution or execution-admission validation.
    require(ai_support, "name: AI IC Support research validation", owner="AI IC Support")
    require(ai_support, '"data/ic-support/**"', owner="AI IC Support")
    require(
        ai_support,
        '"data/device-catalog/research/stm32f1-commercial-icpn.csv"',
        owner="AI IC Support",
    )
    require(
        ai_support,
        '"data/device-catalog/research/stm32f1-commercial-icpn-v2.csv"',
        owner="AI IC Support",
    )

    forbidden_ai_tokens = (
        '"data/device-catalog/production/icpn-v1-manifest.json"',
        '"data/device-catalog/research/stm32f2-commercial-icpn.csv"',
        '"data/device-catalog/research/stm32f3-commercial-icpn.csv"',
        '"data/device-catalog/research/stm32f4-commercial-icpn.csv"',
        '"catalog/research/ic_support.py"',
        '"software/python/plasma_interfaces/openocd.py"',
        '"software/python/plasma_interfaces/openocd_plan.py"',
        '"software/python/plasma_interfaces/openocd_executor.py"',
        '"software/python/plasma_server/execution_router.py"',
        '"software/python/plasma_server/site_manager.py"',
        "python -m pip install -e software/python",
        "python -m catalog.research.ic_support --summary",
        "catalog/tests/test_ic_support_resolver.py",
        "software/python/tests/test_openocd_plan.py",
        "software/python/tests/test_openocd_executor.py",
        "software/python/tests/test_execution_router.py",
    )
    for token in forbidden_ai_tokens:
        forbid(ai_support, token, owner="AI IC Support")

    # ADR-0002 Phase 2 software qualification is a SW/PPU-owned promotion
    # boundary. It may consume only explicit research/catalog inputs and must
    # never turn the entire AI IC Support tree into runtime authority.
    require(
        openocd_qualification,
        "name: OpenOCD software qualification",
        owner="SW/PPU OpenOCD software qualification",
    )
    for token in (
        '"release/plasma-openocd-engine.json"',
        '"release/openocd-qualification/*stm32f1*.json"',
        '"catalog/qualification/openocd_software_qualification.py"',
        '"catalog/research/test_openocd_software_qualification_v1.py"',
        '"data/device-catalog/research/stm32f1-commercial-icpn.csv"',
        '"data/device-catalog/research/stm32f1-commercial-icpn-v2.csv"',
        '"data/device-catalog/research/stm32f1-ordering-authority-v2.4.json"',
        '"data/ic-support/profiles/memory-geometry/stm32f103r8-64k-v0.json"',
        '"data/ic-support/profiles/memory-geometry/stm32f103rb-128k-v0.json"',
        '"data/ic-support/profiles/memory-geometry/stm32f103v8-64k-v0.json"',
        '"data/ic-support/profiles/memory-geometry/stm32f103vb-128k-v0.json"',
        '"data/ic-support/openocd-comparison/stm32f103c8t6-openocd-v0.12.0-v1.json"',
        '"data/ic-support/benchmarks/stm32f103c/vendor-neutral-admission-contract-v1.json"',
        '"data/ic-support/profiles/programming/stm32f1*.json"',
        '"catalog/research/test_stm32f103_low_density_v10_candidate.py"',
        '"data/ic-support/bindings/stm32f103c-pilot-v0.json"',
    ):
        require(
            openocd_qualification,
            token,
            owner="SW/PPU OpenOCD software qualification",
        )
    for token in (
        '"release/openocd-qualification/**"',
        '"data/ic-support/**"',
        '"data/device-catalog/research/*-commercial-icpn.csv"',
    ):
        forbid(
            openocd_qualification,
            token,
            owner="SW/PPU OpenOCD software qualification",
        )
    require_count(
        repository_contracts,
        '".github/workflows/openocd-software-qualification.yml"',
        3,
        owner="REPO OpenOCD qualification governance",
    )

    def event_paths(workflow: str, event: str) -> list[str]:
        section = workflow.split(f"  {event}:", 1)[1]
        lines = []
        for line in section.splitlines()[1:]:
            if line.startswith("  ") and not line.startswith("    "):
                break
            lines.append(line)
        return [line.strip().split('"', 2)[1] for line in lines
                if line.strip().startswith('- "')]

    # The Engine workflow is reusable/manual only. The sole automatic caller
    # owns the union of release and Engine inputs; its scope selects actual
    # Engine qualification independently of ordinary Catalog changes.
    engine_scope = engine_workflow.split("          patterns = (", 1)[1].split("          )", 1)[0]
    engine = [line.strip().strip(",").strip('"') for line in engine_scope.splitlines() if line.strip()]
    require(engine_workflow, "  workflow_call:", owner="Engine single producer")
    forbid(engine_workflow, "  pull_request:", owner="Engine single producer")
    forbid(engine_workflow, "  push:", owner="Engine single producer")
    require(z2_release, "uses: ./.github/workflows/plasma-openocd-engine.yml",
            owner="Z2 sole Engine producer")
    forbid(z2_release, 'bash scripts/build-plasma-openocd.sh "$RUNNER_TEMP/compile"',
           owner="Z2 no duplicate compile")
    for event in ("pull_request", "push"):
        release = event_paths(z2_release, event)
        for pattern in engine:
            if pattern not in release:
                raise SystemExit(f"{event}: Engine input not routed by Z2: {pattern}")
        catalog = event_paths(icpn_tests, event)
        cases = {
            "data/device-catalog/production/icpn-v1-manifest.json": (True, False),
            "data/ic-support/profiles/programming/stm32f1-xl-density-flash-v0.json": (True, False),
            "data/ic-support/profiles/memory-geometry/stm32f103c8-64k-v0.json": (True, False),
            "release/plasma-openocd-engine.json": (True, True),
            "data/ic-support/target/new-target.cfg": (True, True),
            "release/openocd-qualification/new-family-source-lock-v1.json": (True, False),
            "release/openocd-qualification/stm32f103-xl-target-config-source-lock-v2.json": (True, True),
            "software/native/swd/new-driver.c": (False, True),
        }
        qualification = event_paths(openocd_qualification, event)
        for path, (catalog_expected, engine_expected) in cases.items():
            catalog_seen = any(fnmatchcase(path, pattern) for pattern in catalog + qualification)
            engine_seen = any(fnmatchcase(path, pattern) for pattern in engine)
            if (catalog_seen, engine_seen) != (catalog_expected, engine_expected):
                raise SystemExit(f"{event} routing mismatch: {path}: "
                                 f"{catalog_seen}, {engine_seen}")
    require(engine_workflow, "  workflow_dispatch:", owner="Engine manual dispatch")
    require(icpn_tests, "Validate reusable SHA-pinned Engine evidence",
            owner="Catalog evidence consumer")

    # Exercise the actual Catalog evidence consumer with isolated corruptions.
    validator_path = ROOT / "catalog/tools/validate-engine-qualification-evidence.py"
    spec = importlib.util.spec_from_file_location("engine_evidence", validator_path)
    assert spec and spec.loader
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)
    with tempfile.TemporaryDirectory() as temp:
        clone = Path(temp)
        for relative in ("release/plasma-openocd-engine.json",
                         "release/plasma-openocd-engine-artifacts.json",
                         "data/ic-support/target/plasma_stm32f103xl.cfg"):
            destination = clone / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / relative, destination)
        shutil.copytree(ROOT / "release/openocd-qualification",
                        clone / "release/openocd-qualification")
        validator.ROOT = clone
        validator.validate()
        assert validator.qualified_artifact_run() is not None
        evidence_file = clone / "release/openocd-qualification/engine-evidence-v1.json"
        original = evidence_file.read_text()
        evidence_file.unlink()
        try:
            validator.validate()
        except (ValueError, FileNotFoundError):
            pass
        else:
            raise SystemExit("missing Engine evidence accepted")
        evidence_file.write_text(original)
        changed = json.loads(original)
        changed["artifacts"]["armv7l"]["artifact_sha256"] = "0" * 64
        evidence_file.write_text(json.dumps(changed))
        assert validator.qualified_artifact_run() is None
        try:
            validator.validate()
        except ValueError:
            pass
        else:
            raise SystemExit("mismatched Engine artifact accepted")
        evidence_file.write_text(original)
        # Historical x86 must not force a current x86 pin rebuild, but its
        # report bytes remain mandatory and immutable by digest.
        pin_file = clone / "release/plasma-openocd-engine-artifacts.json"
        original_pins = pin_file.read_text()
        pins = json.loads(original_pins)
        pins["artifacts"]["x86_64"]["artifact_sha256"] = "f" * 64
        pin_file.write_text(json.dumps(pins))
        validator.validate()
        pin_file.write_text(original_pins)
        historical = clone / "release/openocd-qualification/engine-evidence/x86_64.json"
        original_historical = historical.read_bytes()
        historical.write_bytes(original_historical + b" ")
        try:
            validator.validate()
        except ValueError:
            pass
        else:
            raise SystemExit("corrupt historical x86 evidence accepted")
        historical.write_bytes(original_historical)
        changed = json.loads(original)
        changed["source_reviewed_capabilities"].pop()
        evidence_file.write_text(json.dumps(changed))
        try:
            validator.validate()
        except ValueError:
            pass
        else:
            raise SystemExit("missing Target CFG/Flash Driver capability accepted")

    print("CI workstream/domain-boundary contract PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
