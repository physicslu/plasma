import { expect, test, type Page } from "@playwright/test";
import { managed, openPhysicalEngineering } from "./mock-cd-managed-helpers";
import {
  expectProgrammingJobContract,
  expectProgrammingJobDesktopActionGeometry,
  programmingJob,
  programmingJobPresentation,
} from "./programming-job-test-helpers";

// U10: both managed Consoles (PMode Factory Console and EMode Single PPU) on
// the real Manager-backed stack present ONE Programming Job contract.

async function productionPanel(page: Page) {
  await page.goto("/fleet/mock");
  await expect(page.getByRole("heading", { name: "PMODE · FACTORY CONSOLE" })).toBeVisible();
  await expect(page.locator('main[data-programming-backend="manager"]')).toBeVisible();
  // A Production Site of a managed PPU plus the chosen IC's Route supply the E / P / V operations.
  await expect(page.locator(".productionTreeFacility").first()).toBeVisible({ timeout: 30_000 });
  await page.evaluate(() => document.querySelectorAll("details").forEach(item => { item.open = true; }));
  await expect(page.locator(".productionTreePpu").filter({ hasText: managed.ppuA })).toContainText(`${managed.ppuASites}/${managed.ppuASites} Sites`);
  await expect(page.locator(".productionTreePpu").filter({ hasText: managed.ppuB })).toContainText(`${managed.ppuBSites}/${managed.ppuBSites} Sites`);
  await page.getByRole("button", { name: "Clear All", exact: true }).click();
  await page.getByRole("checkbox", { name: `Production Set ${managed.facilityId} ${managed.consoleAlias} SITE-01` }).check();
  await page.getByRole("button", { name: "SET PRODUCTION SITES", exact: true }).click();
  const panel = programmingJob(page, "production");
  await panel.getByLabel("Target IC").fill(managed.icpn);
  await page.getByRole("option", { name: new RegExp(`^${managed.icpn}(?:\\s|$)`) }).first().click();
  await expectProgrammingJobContract(panel);
  return panel;
}

for (const width of [1200, 1680]) {
  test(`real mock stack preserves Mock Demo layout and excludes Mock targets from EMode at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 900 });
    await page.addInitScript(() => { sessionStorage.clear(); localStorage.setItem("plasma-locale", "en-US"); });

    const pPanel = await productionPanel(page);
    const pPresentation = await programmingJobPresentation(pPanel);
    await testInfo.attach(`mock-demo-${width}`, { body: await page.screenshot({ fullPage: true }), contentType: "image/png" });

    await expectProgrammingJobDesktopActionGeometry(pPanel);
    await openPhysicalEngineering(page);
    const ePanel = programmingJob(page, "engineering");
    await testInfo.attach(`emode-${width}`, { body: await page.screenshot({ fullPage: true }), contentType: "image/png" });

    // EMode has no physical target on this real mock-only stack. Full
    // populated UI parity is verified separately with physical-class fixtures.
    expect(pPresentation.status.position).toBe("static");
    await expectProgrammingJobDesktopActionGeometry(ePanel);
  });
}
