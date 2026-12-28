import { expect, test } from "@playwright/test";
import { mockFleet, mockManager } from "./managed-programming-helpers";
import { chooseTestTarget, commitProductionSites, programmingJob } from "./production-console-helpers";
import { programmingJob as sharedProgrammingJob, programmingJobAction } from "./programming-job-test-helpers";

// Browser-only UI evidence. These fixtures simulate enrolled physical PPUs;
// these screenshots are not hardware qualification or physical execution.
for (const width of [1200, 1440, 1680]) {
  for (const locale of ["zh-TW", "en-US"] as const) {
    test(`PUI-03 visual evidence ${width}px ${locale}`, async ({ page }, testInfo) => {
      test.setTimeout(120_000);
      await page.setViewportSize({ width, height: 900 });
      await page.addInitScript(({ locale }) => {
        localStorage.setItem("plasma-locale", locale);
        if (!localStorage.getItem("plasma-theme")) localStorage.setItem("plasma-theme", "light");
      }, { locale });
      await mockManager(page, { ppus: mockFleet(1, [8, 8]) });
      for (const mode of ["production", "engineering"] as const) {
        await page.goto(mode === "production" ? "/fleet" : "/engineering");
        await expect(page.locator("html")).toHaveAttribute("lang", locale);
        if (mode === "production") {
          await commitProductionSites(page, "mock-facility-01", "mock-facility-01-ppu-01", [1, 2, 3, 4, 5, 6, 7, 8]);
          await chooseTestTarget(page);
        } else {
          await page.locator(".engineeringSidebar nav").getByRole("button", { name: /^(Programming|燒錄)$/ }).click();
          await expect(page.getByLabel("Engineering PPU", { exact: true })).toBeVisible();
          await chooseTestTarget(page, "engineering");
        }
        const job = mode === "production" ? programmingJob(page) : sharedProgrammingJob(page, "engineering");
        for (const theme of ["light", "dark"] as const) {
          await page.getByRole("group", { name: "Theme" }).getByRole("button", { name: theme === "light" ? "Light" : "Dark", exact: true }).click();
          await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
          await expect(job).toBeVisible();
          await expect(programmingJobAction(job, "start")).toBeVisible();
          await page.evaluate(() => document.fonts.ready);
          const name = `pui02-${mode}-${locale}-${theme}-${width}`;
          await testInfo.attach(name, { body: await page.screenshot({ fullPage: true }), contentType: "image/png" });
          const log = page.locator(".operatorLogCard");
          await log.getByRole("button", { name: locale === "zh-TW" ? "歷史" : "History", exact: true }).click();
          await expect(log.getByRole("group", { name: "Controller history (UTC)" })).toBeVisible();
          await testInfo.attach(`pui03-history-${mode}-${locale}-${theme}-${width}`, { body: await log.screenshot(), contentType: "image/png" });
          await log.getByRole("button", { name: locale === "zh-TW" ? "即時" : "Live", exact: true }).click();
        }
      }
    });
  }
}
