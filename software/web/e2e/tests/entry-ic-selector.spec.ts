import { expect, test } from "@playwright/test";
import { readFile } from "node:fs/promises";

test("entry portal exposes IC lookup as card 03 and global navigation does not duplicate it", async ({ page }) => {
  await page.goto("/demo");

  const productNav = page.getByRole("navigation", { name: "產品模式" });
  await expect(productNav).toBeVisible();
  await expect(productNav.getByRole("link", { name: "IC Selector", exact: true })).toHaveCount(0);
  await expect(page.locator(".globalUtilityNav")).toHaveCount(0);

  const icLookup = page.locator('a.demoCard.utility[href="/devices"]');
  await expect(icLookup).toBeVisible();
  await expect(icLookup.getByText("03", { exact: true })).toBeVisible();
  await expect(icLookup.getByRole("heading", { name: "IC Selector" })).toBeVisible();
  await expect(icLookup.getByText("查詢 IC 料號 →", { exact: true })).toBeVisible();

  await icLookup.click();
  await expect(page).toHaveURL(/\/devices$/);
  await expect(page.getByRole("heading", { name: "IC Selector" })).toBeVisible();
  await expect(page.getByRole("navigation", { name: "產品模式" }).getByRole("link", { name: "IC Selector", exact: true })).toHaveCount(0);

  const theme = page.getByRole("group", { name: "Theme" });
  await expect(theme).toBeVisible();
  await expect(theme.getByRole("button", { name: "Light" })).toBeVisible();
  await expect(theme.getByRole("button", { name: "Dark" })).toBeVisible();
  await theme.getByRole("button", { name: "Dark" }).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
});


test("IC Selector first enriched result renders without page error and pagination reaches later rows", async ({ page }) => {
  const pageErrors: Error[] = [];
  page.on("pageerror", error => pageErrors.push(error));

  const makeResult = (identifier: string, enriched = false) => ({
    vendor: "STMicroelectronics",
    family: "STM32F1",
    subfamily: "STM32F103",
    plasma_series: "STM32F1",
    identifier,
    identifier_kind: "manufacturer_part_number",
    icpn: identifier,
    package: "LQFP",
    pin_count: "48",
    flash_size: "64 KiB",
    temperature_grade: "-40 to 85 C",
    option_suffix: null,
    base_device: "STM32F103C8",
    cpu_architectures: [],
    backend: {
      type: "openocd",
      distribution: "upstream-openocd",
      target_config: "tcl/target/stm32f1x.cfg",
      mapping_status: "mapped",
      mapping_method: "exact",
    },
    catalog_verification: {
      status: "verified_official",
      source_type: "manufacturer",
      source_authority: "STMicroelectronics",
      source_reference: "e2e",
    },
    physical_validation: {
      engineering_status: "no_evidence",
      ppu_status: "no_evidence",
      socket_status: "no_evidence",
    },
    catalog: {
      scope: "production_admitted",
      version: "1.0.0",
      revision_sha256: "a".repeat(64),
    },
    catalog_origin: "e2e",
    backend_candidate: null,
    backend_source_reference: null,
    backend_providers: [],
    manufacturer_device_basic_profile: {
      schema_version: "1.0.0",
      status: "manufacturer_device_basic_available",
      profile_id: "stm32f1-device-basic-v1",
      icpn: identifier,
      manufacturer: "STMicroelectronics",
      family: "STM32F1",
      series: "STM32F103",
      base_device: "STM32F103C8",
      package: "LQFP",
      pin_count: "48",
      flash_size: "64 KiB",
      ram_size: "20 KiB",
      operating_vdd_v: { min: 2, max: 3.6 },
      io_supply_v: null,
      vdda_v: null,
      operating_temperature_c: { min: -40, max: 85 },
      evidence: {
        authority: "STMicroelectronics official",
        source_surface: "st_product_selector",
        selector_url: "https://www.st.com/en/microcontrollers-microprocessors/stm32f103/products.html",
        observed_at_utc: "2026-10-13",
        content_lock: null,
        evidence_strength: "official_product_selector_observation",
      },
      programming_profile_authority: false,
      hardware_runtime_ready: false,
      physical_programming_qualified: false,
    },
    selected_profile: enriched ? {
      schema_version: "1.0.0",
      status: "manufacturer_profile_available",
      icpn: identifier,
      manufacturer_baseline: {
        baseline_id: "e2e-manufacturer-only-v1",
        status: "frozen_manufacturer_only",
        sha256: "b".repeat(64),
        authority: "manufacturer_official_only",
        sources: [],
      },
      catalog_identity: {
        base_device: "STM32F103C8",
        package: "LQFP48",
        pin_count: 48,
        flash_size: "64 KiB",
      },
      device: {
        identity: {
          ambient_temperature_c: { min: -40, max: 85 },
        },
        operating_electrical: {
          vdd_v: { min: 2, max: 3.6 },
          io_supply_v: { min: 2, max: 3.6 },
          vdda_v: { min: 2, max: 3.6 },
        },
        memory_map: {
          main_flash: {
            start: "0x08000000",
            end: "0x0800FFFF",
            size_bytes: 65536,
            page_size_bytes: 1024,
            page_count: 64,
          },
          sram: {
            start: "0x20000000",
            end: "0x20004FFF",
            size_bytes: 20480,
          },
        },
      },
      programming: {
        interfaces: {
          SWD: {
            clock_hz: {
              manufacturer_min: null,
              manufacturer_max: null,
              manufacturer_recommended: null,
              status: "not_specified_by_locked_manufacturer_sources",
            },
            required_signal_pins: [
              { signal: "SWDIO", mcu_pin: "PA13" },
              { signal: "SWCLK", mcu_pin: "PA14" },
            ],
          },
          system_bootloader: {
            status: "known_interface_not_expanded_in_v1",
            boot_source: "system_memory",
            transport_detail: "requires separate documentation",
          },
        },
        electrical: {
          vdd_programming_v: { min: 2, max: 3.6 },
          external_vpp: { required: false },
        },
        flash_geometry: {
          erase_unit: "page",
          erase_unit_bytes: 1024,
          program_unit: "halfword",
          program_unit_bytes: 2,
          program_alignment_bytes: 2,
          mass_erase_supported: true,
          verify_by_readback: true,
        },
        flash_controller: {},
        special_constraints: [],
        program_model: {
          normal_write_flow: ["unlock", "erase", "program", "verify"],
          not_yet_modeled: [],
          operations: {},
        },
      },
      plasma_compatibility: {
        site_electrical_compatibility: "not_evaluated",
        socket_compatibility: "not_evaluated",
        hardware_runtime_ready: false,
        physical_programming_qualified: false,
      },
      ic_support: {
        binding_set_id: "e2e",
        binding_status: "validated",
        profiles: {},
      },
    } : null,
  });

  await page.route("**/api/manager/devices/search**", async route => {
    const url = new URL(route.request().url());
    const query = url.searchParams.get("q") ?? "";
    const limit = Number(url.searchParams.get("limit") ?? "30");
    const offset = Number(url.searchParams.get("offset") ?? "0");
    if (!query) {
      await route.fulfill({
        contentType: "application/json",
        body: JSON.stringify({
          ok: true,
          query,
          catalog_size: 4641,
          count: 0,
          total_count: 0,
          limit,
          offset,
          results: [],
        }),
      });
      return;
    }
    const all = Array.from({ length: 31 }, (_, index) => {
      const result = makeResult(index === 0 ? "STM32F103C8T6" : `STM32F103TEST${String(index).padStart(2, "0")}`, index === 0);
      // Synthetic UI states exercise display only, not real Catalog qualification.
      if (index === 4) return { ...result, catalog_level: 3, physical_validation: { ...result.physical_validation, ppu_status: "engineering_verified" } };
      if (index === 5) return { ...result, catalog_level: 3, physical_validation: { ...result.physical_validation, ppu_status: "family_ready" } };
      if (index === 6) return { ...result, catalog_level: 1 };
      if (index === 1) return { ...result, backend: { ...result.backend, mapping_status: "rejected", target_config: "" } };
      if (index === 2) return { ...result, backend: { ...result.backend, mapping_status: "no_mapping", target_config: "" } };
      if (index === 3) return { ...result, backend: { ...result.backend, mapping_status: "unknown_future_state", target_config: "" } };
      return result;
    });
    const results = all.slice(offset, offset + limit);
    await route.fulfill({
      contentType: "application/json",
      body: JSON.stringify({
        ok: true,
        query,
        catalog_size: 4641,
        count: results.length,
        total_count: all.length,
        limit,
        offset,
        results,
      }),
    });
  });

  await page.goto("/devices");
  const search = page.getByRole("textbox", { name: "Search admitted ICPN" });
  await search.fill("STM32F");

  await expect(page.getByText("顯示 1–30 / 共 31 筆")).toBeVisible();
  const direct = page.getByRole("listitem").nth(4).locator(".icSelectorStatusRow > span");
  const family = page.getByRole("listitem").nth(5).locator(".icSelectorStatusRow > span");
  const candidate = page.getByRole("listitem").nth(6).locator(".icSelectorStatusRow > span");
  await expect(direct).toHaveText(["官方 IC", "L3 Verified", "PPU Ready · HIL", "Socket 未驗證"]);
  await expect(family).toHaveText(["官方 IC", "L3 Verified", "PPU Ready · Family Ready", "Socket 未驗證"]);
  await expect(candidate).toHaveText(["官方 IC", "L1 Candidate", "PPU 未驗證", "Socket 未驗證"]);
  // Compare vertical centers rather than top edges: glyph metrics can
  // produce different heights within the same center-aligned flex row.
  // Check horizontal ordering as well, so wrapped badges cannot pass.
  for (const badges of [direct, family]) {
    const bounds = await badges.evaluateAll(items => items.map(item => {
      const rect = item.getBoundingClientRect();
      return { left: rect.left, right: rect.right, centerY: rect.top + rect.height / 2 };
    }));
    const centers = bounds.map(rect => rect.centerY);
    expect(Math.max(...centers) - Math.min(...centers)).toBeLessThanOrEqual(1);
    for (let i = 1; i < bounds.length; i++) {
      expect(bounds[i].left).toBeGreaterThanOrEqual(bounds[i - 1].right);
    }
  }
  await page.setViewportSize({ width: 390, height: 844 });
  const narrow = page.getByRole("listitem").nth(5);
  expect(await narrow.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.getByRole("listitem").first().click();
  await expect(page.getByRole("heading", { name: "STM32F103C8T6" })).toBeVisible();
  const deviceInfo = page.locator('[data-profile-section="device"]');
  // ICPN is displayed once as the selected detail heading, not repeated in the device table.
  await expect(deviceInfo.getByText("STM32F103C8T6", { exact: true })).toHaveCount(0);
  await expect(deviceInfo.getByText("STM32F103C8", { exact: true })).toHaveCount(0);
  await expect(deviceInfo.getByText("LQFP", { exact: true })).toBeVisible();
  await expect(deviceInfo.getByText("48", { exact: true })).toBeVisible();
  await expect(deviceInfo.getByText("64 KiB", { exact: true })).toBeVisible();
  await expect(deviceInfo.getByText("20 KiB", { exact: true })).toBeVisible();
  await expect(deviceInfo.getByText("2–3.6 V", { exact: true })).toBeVisible();
  await expect(deviceInfo.getByText("-40–85 °C", { exact: true })).toBeVisible();
  await expect(deviceInfo.getByText("Memory Map", { exact: true })).toHaveCount(0);
  const technical = page.locator('[data-detail-group="programming-technical"]');
  const advanced = page.locator('[data-detail-group="advanced"]');
  await expect(technical).not.toHaveAttribute("open", "");
  await expect(advanced).not.toHaveAttribute("open", "");
  await expect(page.getByText("Known Interface Not Expanded In V1")).toBeHidden();
  await technical.locator("summary").first().click();
  await expect(page.getByText("Known Interface Not Expanded In V1")).toBeVisible();
  await expect(technical.getByText("Production Target CFG", { exact: true })).toBeVisible();
  await expect(technical).toContainText("tcl/target/stm32f1x.cfg");
  await technical.locator("summary").first().click();
  await advanced.locator("summary").first().click();
  const deviceEvidence = advanced.locator('[data-evidence-group="device"]');
  await expect(deviceEvidence).not.toHaveAttribute("open", "");
  await deviceEvidence.locator("summary").click();
  await expect(deviceEvidence.getByText("STM32F103C8", { exact: true })).toBeVisible();
  await expect(deviceEvidence.getByText("I/O Supply", { exact: true })).toBeVisible();
  await expect(deviceEvidence.getByText("VDDA", { exact: true })).toBeVisible();
  const unavailableBasicFields = deviceEvidence.locator("dl > div").filter({ has: page.getByText(/^(I\/O Supply|VDDA)$/) });
  await expect(unavailableBasicFields).toHaveCount(2);
  await expect(unavailableBasicFields.filter({ hasText: "—" })).toHaveCount(2);
  await advanced.locator("summary").first().click();
  const binding = page.locator("[data-production-cfg-binding]");
  await expect(binding).toHaveCount(1);
  await expect(binding).toContainText("PLASMA CFG · 已綁定");
  await expect(binding).not.toContainText("tcl/target/stm32f1x.cfg");
  for (const [index, expected] of [[1, "PLASMA CFG · 已拒絕"], [2, "PLASMA CFG · 未綁定"], [3, "PLASMA CFG · 未知狀態"]] as const) {
    await page.getByRole("listitem").nth(index).click();
    await expect(binding).toHaveCount(1);
    await expect(binding).toContainText(expected);
    await expect(page.locator(".icSelectorProfileUnavailable")).toContainText("不能從 CFG mapping 推論燒錄支援");
  }
  await expect(binding).toContainText("unknown_future_state");
  expect(pageErrors).toEqual([]);

  await page.getByRole("button", { name: "下一頁 →" }).click();
  await expect(page.getByText("顯示 31–31 / 共 31 筆")).toBeVisible();
  await expect(page.getByText("第 2 / 2 頁")).toBeVisible();
  await expect(page.getByRole("listitem")).toHaveCount(1);
  await expect(page.getByText("尚未選擇 ICPN")).toBeVisible();

  await page.getByRole("button", { name: "← 上一頁" }).click();
  await expect(page.getByText("顯示 1–30 / 共 31 筆")).toBeVisible();
  expect(pageErrors).toEqual([]);
});

test("IC Management local save survives reload and appears only in Selector lookup", async ({ page }) => {
  let local: Array<{ record: Record<string, string>; profile: Record<string, unknown>; revision: number; origin: string; verification: string }> = [];
  const history = { active_revision: "a".repeat(64), revisions: [{ revision: "a".repeat(64), count: 1 }], audit: [] };
  await page.route("**/api/manager/catalog/management**", async route => {
    const request = route.request();
    const action = new URL(request.url()).pathname.split("/").pop();
    if (request.method() === "POST" && (action === "validate" || action === "local")) {
      const entries = request.postDataJSON().entries as typeof local;
      const changes = entries.map(entry => {
        const previous = local.find(item => item.record.vendor === entry.record.vendor && item.record.identifier === entry.record.identifier);
        const unchanged = previous && JSON.stringify(previous.record) === JSON.stringify(entry.record) && JSON.stringify(previous.profile) === JSON.stringify(entry.profile);
        return { ...entry, revision: previous ? previous.revision + (unchanged ? 0 : 1) : 1, change: unchanged ? "UNCHANGED" : previous ? "UPDATED" : "ADDED", origin: "LOCAL", verification: "UNVERIFIED" };
      });
      if (action === "local") local = changes;
      await route.fulfill({ json: { ok: true, changes } });
    } else {
      await route.fulfill({ json: { ok: true, local, history, evidence: [] } });
    }
  });
  await page.goto("/ic-management");
  await expect(page.getByRole("heading", { name: "IC Management" })).toBeVisible();
  await page.getByLabel("vendor", { exact: true }).fill("LocalVendor");
  await page.getByLabel("identifier", { exact: true }).fill("LOCAL123");
  await page.getByLabel("family", { exact: true }).fill("Demo");
  await page.getByLabel("Profile ID").fill("custom-v1");
  await page.getByRole("button", { name: "Validate", exact: true }).click();
  await expect(page.getByLabel("Changes preview")).toContainText("ADDED · LocalVendor LOCAL123");
  await page.getByRole("button", { name: "Save local changes" }).click();
  await page.reload();
  await expect(page.getByText("CUSTOMER IC / UNVERIFIED · r1")).toBeVisible();
  const jsonDownload = page.waitForEvent("download");
  await page.getByRole("button", { name: "Export JSON", exact: true }).click();
  const exportedJson = await readFile(await (await jsonDownload).path(), "utf8");
  expect(JSON.parse(exportedJson).local[0].record.identifier).toBe("LOCAL123");
  await page.locator('input[type="file"]').setInputFiles({ name: "roundtrip.json", mimeType: "application/json", buffer: Buffer.from(exportedJson) });
  await expect(page.locator(".managementMessage")).toContainText("1 rows loaded");
  await page.getByRole("button", { name: "Validate", exact: true }).click();
  await expect(page.getByLabel("Changes preview")).toContainText("UNCHANGED · LocalVendor LOCAL123 · r1");
  const csvDownload = page.waitForEvent("download");
  await page.getByRole("button", { name: "Export CSV", exact: true }).click();
  const exportedCsv = await readFile(await (await csvDownload).path(), "utf8");
  expect(exportedCsv).toContain("LOCAL123");
  await page.locator('input[type="file"]').setInputFiles({ name: "roundtrip.csv", mimeType: "text/csv", buffer: Buffer.from(exportedCsv) });
  await expect(page.locator(".managementMessage")).toContainText("1 rows loaded");
  await page.getByRole("button", { name: "Validate", exact: true }).click();
  await expect(page.getByLabel("Changes preview")).toContainText("UNCHANGED · LocalVendor LOCAL123 · r1");
  await page.route("**/api/manager/devices/search**", async route => {
    await route.fulfill({ json: { ok: true, scope: "customer_ic_selector", catalog_size: 0, count: 0, total_count: 0, limit: 30, offset: 0, levels: [1, 2, 3], results: [], local_results: local } });
  });
  await page.getByRole("link", { name: "Open IC Selector" }).click();
  await page.getByRole("textbox", { name: "Search admitted ICPN" }).fill("LOCAL123");
  await expect(page.getByText(/^(CUSTOMER · UNVERIFIED|客戶自建 · 未驗證) · r1$/)).toBeVisible();
});


test("IC Selector history adapts to language, theme and narrow viewports", async ({ page }) => {
  await page.addInitScript(() => {
    if (!localStorage.getItem("plasma.ic-selector.search-history.v1")) {
      localStorage.setItem("plasma.ic-selector.search-history.v1", JSON.stringify(["STM32F103C8T6", "STM32F1"]));
    }
  });
  await page.goto("/devices");
  const search = page.getByRole("textbox", { name: "Search admitted ICPN" });
  const history = page.locator(".icSelectorHistory");
  const theme = page.getByRole("group", { name: "Theme" });
  const language = page.getByRole("group", { name: "Language" });
  const palette = () => history.evaluate(element => {
    const style = getComputedStyle(element);
    const first = element.querySelector(".icSelectorHistoryRow button")!;
    return { background: style.backgroundColor, text: getComputedStyle(first).color };
  });
  await theme.getByRole("button", { name: "Light", exact: true }).click();
  await language.getByRole("button", { name: "繁中", exact: true }).click();
  await search.click();
  await expect(history).toBeVisible();
  await expect(history).toContainText("最近搜尋紀錄");
  await expect(history.getByRole("button", { name: "清除全部" })).toBeVisible();
  const light = await palette();
  await theme.getByRole("button", { name: "Dark", exact: true }).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await language.getByRole("button", { name: "EN", exact: true }).click();
  await search.click();
  await expect(history).toContainText("Recent searches");
  await expect(history.getByRole("button", { name: "Clear all" })).toBeVisible();
  const dark = await palette();
  expect(dark.background).not.toBe(light.background);
  expect(dark.text).not.toBe(light.text);
  await expect(history.locator(".icSelectorHistoryRow")).toHaveCount(2);
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(search).toBeVisible();
  await expect(history).toBeVisible();
  expect(await history.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
  await expect(history.getByRole("button", { name: "Remove search STM32F103C8T6" })).toBeVisible();
  await language.getByRole("button", { name: "繁中", exact: true }).click();
  await search.click();
  await expect(history).toContainText("最近搜尋紀錄");
});
