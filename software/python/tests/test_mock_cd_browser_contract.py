from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
STACK = ROOT / "demo" / "tools" / "mock-cd-browser-stack.py"
WORKFLOW = ROOT / ".github" / "workflows" / "mock-cd-browser.yml"
CONFIG = ROOT / "controller" / "web" / "e2e" / "playwright.mock-cd.config.ts"
DEFAULT_CONFIG = ROOT / "controller" / "web" / "e2e" / "playwright.config.ts"
SPEC = ROOT / "controller" / "web" / "e2e" / "tests" / "mock-cd-runtime.spec.ts"
TESTS = ROOT / "controller" / "web" / "e2e" / "tests"
ASSET_CACHE_SPEC = TESTS / "engineering-programming-asset-cache-runtime.spec.ts"
MULTI_PPU_SPEC = TESTS / "production-multi-ppu-runtime.spec.ts"
SETTINGS_SPEC = TESTS / "mock-runtime-settings-runtime.spec.ts"
PARITY_SPEC = TESTS / "programming-job-real-stack-parity.spec.ts"
HELPERS = TESTS / "mock-cd-managed-helpers.ts"
REAL_STACK_SPECS = (SPEC, ASSET_CACHE_SPEC, MULTI_PPU_SPEC, SETTINGS_SPEC, PARITY_SPEC)


def test_browser_stack_reuses_canonical_mock_cd_harness() -> None:
    source = STACK.read_text(encoding="utf-8")
    compile(source, str(STACK), "exec")
    assert 'BASELINE_HARNESS = ROOT / "demo" / "tools" / "mock-cd.py"' in source
    assert "load_baseline_harness()" in source
    assert "cd.PPUS" in source
    assert "cd.validate_web_fleet" in source
    # U10: the Mock PPUs (Runtime + real Bootstrap + G13 Gateway) and the
    # Manager Programming Engine come from the canonical harness.
    assert "cd.start_managed_ppus(" in source
    assert "cd.start_manager(" in source
    assert "cd.wait_enrolled(" in source
    assert '"state": "ready"' in source
    # Read downloads are served from the Job output directory the Runtime writes.
    # Built-in Mock PPU: the product launcher provisions and starts each PPU.
    harness = (ROOT / "demo" / "tools" / "mock-cd.py").read_text(encoding="utf-8")
    assert '"plasma_server.mock_ppu", "serve"' in harness
    launcher = (ROOT / "software/mock/src/plasma_server/mock_ppu/__init__.py").read_text(encoding="utf-8")
    assert '"output": root / f"{self.device_id}-output"' in launcher
    assert '"--output-root", str(paths["output"])' in launcher
    # start_manager still validates the two-PPU Fleet before anything else.
    assert "validate_manager_fleet(manager_fleet)" in harness


def test_browser_workflow_is_mock_only_and_fail_closed() -> None:
    source = WORKFLOW.read_text(encoding="utf-8")
    assert "Mock CD Browser Runtime Acceptance" in source
    assert "demo/tools/mock-cd-browser-stack.py" in source
    assert "playwright.mock-cd.config.ts" in source
    assert "runtime.json" in source
    # U10: the managed scenarios and the env the managed specs read.
    assert '"schema_version": 4' in source
    for scenario in (
        "managed_ppu_offline_recovery",
        "emode_managed_per_site_erase_program_verify_read_download",
        "emode_managed_batch_noncontiguous_sites_x_operations",
        "emode_1mib_image_once_per_batch_resource_set_activated_once_reused",
        "pmode_multi_ppu_batch_shared_image_epv",
        "pmode_abort_is_stop_queuing_started_jobs_complete",
        "mock_runtime_settings_via_manager_relay",
        "pmode_emode_programming_job_parity_1200_1680",
    ):
        assert scenario in source
    assert "engineering_1mib_programming_asset_cache_reuse_and_reconnect" not in source
    for env in ("MOCK_CD_HARNESS_CONTROL_URL", "MOCK_CD_PPU_A_ALIAS", "MOCK_CD_PPU_B_ALIAS",
                "MOCK_CD_ROUTE_ICPN", "MOCK_CD_FLASH_BASE", "MOCK_CD_FLASH_SIZE"):
        assert f"{env}=" in source
    for spec in REAL_STACK_SPECS + (HELPERS,):
        assert f"controller/web/e2e/tests/{spec.name}" in source
    assert "continue-on-error: true" in source
    assert "Enforce browser acceptance result" in source
    assert "mock-cd-browser-acceptance" in source
    for forbidden in ("ssh ", "systemctl", "plasmactl deploy", "self-hosted"):
        assert forbidden not in source


def test_real_stack_specs_never_fake_or_bypass_plasma_apis() -> None:
    for spec in REAL_STACK_SPECS + (HELPERS,):
        source = spec.read_text(encoding="utf-8")
        assert "page.route(" not in source, spec.name
        # The retired Browser-owned Engineering / Batch / asset paths are only
        # ever observed to prove they are unused, never called.
        assert 'request.post("/api/batches' not in source, spec.name
        assert "Engineering Gateway URL\")).fill" not in source, spec.name


def test_browser_playwright_configs_keep_real_stack_suite_isolated() -> None:
    source = CONFIG.read_text(encoding="utf-8")
    assert "playwright.mock-cd.config.ts" not in source
    assert "webServer:" not in source
    assert "MOCK_CD_WEB_URL" in source
    assert "mock-cd-runtime.spec.ts" in source
    assert "engineering-programming-asset-cache-runtime.spec.ts" in source
    assert 'trace: "retain-on-failure"' in source
    assert 'video: "retain-on-failure"' in source

    default_source = DEFAULT_CONFIG.read_text(encoding="utf-8")
    assert '"mock-cd-runtime.spec.ts"' in default_source
    assert '"engineering-programming-asset-cache-runtime.spec.ts"' in default_source
