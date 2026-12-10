import { expect, test, type Page } from "@playwright/test";
import { FIRMWARE, mockFleet, mockManager } from "./managed-programming-helpers";
import { chooseTestTarget, factoryConsoleHeading, programmingJob } from "./production-console-helpers";
import { confirmProgrammingStart, programmingJobStatusValue } from "./programming-job-test-helpers";

// U10: the Console is Manager-managed only. Three Facilities × four PPUs
// (2/4/6/8 Sites) come from the Mock Manager Registry / Fleet.
async function installProductionCatalog(page: Page) {
  await mockManager(page, { ppus: mockFleet() });
}

async function expectConstrainedProgrammingJob(page: Page) {
  const job = programmingJob(page);
  await expect(job).toBeVisible();

  const layout = await job.evaluate(element => {
    const panel = element.getBoundingClientRect();
    const grid = element.querySelector<HTMLElement>("[data-programming-job-fields]")!;
    const operations = element.querySelector<HTMLElement>('[data-programming-job-field="operations"] [role="group"]')!;
    const actionBar = element.querySelector<HTMLElement>("[data-programming-job-actions]")!;
    const operationTops = [...operations.querySelectorAll<HTMLElement>("label")].map(label => label.getBoundingClientRect().top);
    const actions = [...actionBar.querySelectorAll<HTMLElement>("button")].map(button => button.getBoundingClientRect());
    return {
      gridColumns: getComputedStyle(grid).gridTemplateColumns.split(" ").filter(Boolean).length,
      operationWrap: getComputedStyle(operations).flexWrap,
      operationTopSpread: Math.max(...operationTops) - Math.min(...operationTops),
      panelLeft: panel.left,
      panelRight: panel.right,
      actionLefts: actions.map(rect => rect.left),
      actionRights: actions.map(rect => rect.right),
      scrollWidth: element.scrollWidth,
      clientWidth: element.clientWidth,
    };
  });

  expect(layout.gridColumns).toBeGreaterThanOrEqual(1);
  expect(layout.operationWrap).toBe("nowrap");
  expect(layout.operationTopSpread).toBeLessThanOrEqual(1);
  expect(Math.min(...layout.actionLefts)).toBeGreaterThanOrEqual(layout.panelLeft - 1);
  expect(Math.max(...layout.actionRights)).toBeLessThanOrEqual(layout.panelRight + 1);
  expect(layout.scrollWidth).toBeLessThanOrEqual(layout.clientWidth + 1);
}

async function openProduction(page: Page, viewport: { width: number; height: number }) {
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
  await page.setViewportSize(viewport);
  await installProductionCatalog(page);
  await page.goto("/fleet");
  await expect(page.getByRole("heading", { name: factoryConsoleHeading })).toBeVisible();
}

test("Production Programming Job stays contained on iPad landscape", async ({ page }) => {
  await openProduction(page, { width: 1194, height: 834 });
  await expectConstrainedProgrammingJob(page);

  const selection = page.getByRole("region", { name: "SYSTEM SETUP & TARGETING" });
  await selection.getByRole("button", { name: /收起|Hide/ }).click();
  await expect(selection.locator(".operatorPanelBody")).toBeHidden();
  await expectConstrainedProgrammingJob(page);
});

test("Production Programming Job follows a constrained content column at a wide viewport", async ({ page }) => {
  await openProduction(page, { width: 1440, height: 900 });

  const shell = page.locator(".factoryConsoleShell");
  await shell.evaluate(element => {
    const node = element as HTMLElement;
    node.style.width = "1040px";
    node.style.maxWidth = "1040px";
    node.style.marginLeft = "0";
  });

  await expect.poll(() => shell.evaluate(element => element.clientWidth)).toBeLessThanOrEqual(1040);
  await expectConstrainedProgrammingJob(page);
});


test("64-Site operation view increases visible Site density without changing the committed selection", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1920, height: 1080 });
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
  const counters = await mockManager(page, { ppus: mockFleet(1, Array(8).fill(8)) });
  await page.goto("/fleet");
  await expect(page.getByRole("heading", { name: factoryConsoleHeading })).toBeVisible();
  await page.getByRole("button", { name: "Select all Sites on all PPUs", exact: true }).click();
  await page.getByRole("button", { name: "SET PRODUCTION SITES", exact: true }).click();
  const live = page.locator(".factoryLiveStatus");
  const cards = live.locator(".factorySiteLedCard");
  await expect(live.locator(".factoryPpuRow")).toHaveCount(8);
  await expect(cards).toHaveCount(64);
  await expect(live.locator('[data-batch-selected="true"]')).toHaveCount(64);
  const summary = page.getByRole("region", { name: "Production Batch Summary" });
  const job = programmingJob(page);
  const visibleCards = () => cards.evaluateAll(nodes => nodes.filter(node => {
    const r = node.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && r.top >= 0 && r.bottom <= window.innerHeight;
  }).length);
  await page.evaluate(() => window.scrollTo(0, 0));
  const expanded = await visibleCards();
  await page.getByRole("button", { name: "Operation View", exact: true }).click();
  await expect(page.locator(".productionSiteSelection")).toBeHidden();
  await expect(job.locator("[data-programming-job-fields]")).toHaveCount(0);
  await expect(job.locator('[data-programming-job-action="start"]')).toBeVisible();
  await expect(job.locator('[data-programming-job-action="abort"]')).toBeVisible();
  await expect(summary).toBeVisible();
  await page.evaluate(() => window.scrollTo(0, 0));
  const collapsed = await visibleCards();
  expect(collapsed).toBeGreaterThan(expanded);
  expect(collapsed).toBe(64);
  await testInfo.attach("64-site-viewport-counts", { body: JSON.stringify({ expanded, collapsed, total: 64 }), contentType: "application/json" });
  await page.screenshot({ path: testInfo.outputPath("64-site-operation-view.png"), fullPage: false });
  await page.getByRole("button", { name: "繁中", exact: true }).click();
  await expect(page.getByRole("button", { name: "展開全部設定", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "展開全部設定", exact: true }).click();
  await expect(job).toContainText("目標 IC");
  await expect(job).toContainText("1.25 MiB");
  await page.getByRole("button", { name: "EN", exact: true }).click();
  await expect(job).toContainText("Target IC");
  await expect(live.locator('[data-batch-selected="true"]')).toHaveCount(64);
  expect(counters.issued).toHaveLength(0);
  expect(counters.batches).toHaveLength(0);
});


test("64-Site Running transition automatically enters Operation View and keeps all Sites visible", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1920, height: 1080 });
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
  // Hold all mock lanes in the observable RUNNING state until measurements
  // finish; release the same scripts afterward, not a fake terminal verdict.
  const script = { runningPolls: 10000 };
  const counters = await mockManager(page, { ppus: mockFleet(1, Array(8).fill(8)),
    concurrentLanes: true, script: () => script });
  await page.goto("/fleet");
  await expect(page.getByRole("heading", { name: factoryConsoleHeading })).toBeVisible();
  await page.getByRole("button", { name: "Select all Sites on all PPUs", exact: true }).click();
  await page.getByRole("button", { name: "SET PRODUCTION SITES", exact: true }).click();
  const live = page.locator(".factoryLiveStatus");
  const cards = live.locator(".factorySiteLedCard");
  const selectedCards = live.locator('[data-batch-selected="true"]');
  const job = programmingJob(page);
  const toggle = page.locator('.programmingOperationViewToggle[aria-pressed]');
  const summary = page.getByRole("region", { name: "Production Batch Summary" });
  const visibleCards = () => cards.evaluateAll(nodes => nodes.filter(node => {
    const r = node.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && r.top >= 0 && r.bottom <= window.innerHeight
      && r.left >= 0 && r.right <= window.innerWidth;
  }).length);
  await expect(live.locator(".factoryPpuRow")).toHaveCount(8);
  await expect(cards).toHaveCount(64);
  await expect(selectedCards).toHaveCount(64);
  await chooseTestTarget(page);
  await job.getByLabel("Production Programming Image file").setInputFiles({
    name: "app.bin", mimeType: "application/octet-stream", buffer: FIRMWARE,
  });
  await expect(toggle).toHaveAttribute("aria-pressed", "false");
  await expect(job.locator("[data-programming-job-fields]")).toBeVisible();
  await page.evaluate(() => window.scrollTo(0, 0));
  const expanded = await visibleCards();
  const start = job.locator('[data-programming-job-action="start"]');
  const abort = job.locator('[data-programming-job-action="abort"]');
  await expect(start).toBeEnabled();
  await confirmProgrammingStart(start);
  await expect(programmingJobStatusValue(job)).toHaveText("RUNNING");
  // No manual Operation View click before this assertion.
  await expect(toggle).toHaveAttribute("aria-pressed", "true");
  await expect(page.locator(".productionSiteSelection")).toBeHidden();
  await expect(job.locator("[data-programming-job-fields]")).toHaveCount(0);
  await expect(cards).toHaveCount(64);
  await expect(live.locator('[data-site-state="running"][data-batch-selected="true"]')).toHaveCount(64);
  await expect(selectedCards).toHaveCount(64);
  await expect(start).toBeVisible();
  await expect(abort).toBeEnabled();
  await expect(summary).toBeVisible();
  await page.evaluate(() => window.scrollTo(0, 0));
  await expect.poll(visibleCards).toBe(64);
  const collapsed = await visibleCards();
  expect(collapsed).toBeGreaterThan(expanded);
  await testInfo.attach("64-site-running-viewport-counts", { body: JSON.stringify({ expanded, collapsed, total: 64, state: "RUNNING" }), contentType: "application/json" });
  await page.screenshot({ path: testInfo.outputPath("64-site-running-operation-view.png"), fullPage: false });
  expect(counters.batches).toHaveLength(1);
  expect(counters.issued).toHaveLength(1);
  expect(counters.jobs).toHaveLength(64);
  const targets = counters.batches[0].body.targets as Array<{ ppu_alias: string; site_ids: number[] }>;
  expect(targets).toHaveLength(8);
  expect(targets.every(target => target.site_ids.length === 8)).toBe(true);

  script.runningPolls = 0;
  await expect(programmingJobStatusValue(job)).toHaveText("SUCCESS", { timeout: 30_000 });
  await expect(toggle).toHaveAttribute("aria-pressed", "true");
  await expect(selectedCards).toHaveCount(64);
  await expect(summary).toContainText("100.0%");
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-pressed", "false");
  await expect(job.getByLabel("Target IC", { exact: true })).toHaveValue("STM32F103C8T6");
  await expect(job.locator("[data-image-source]")).toContainText("app.bin");
  expect(counters.batches).toHaveLength(1);
  expect(counters.jobs).toHaveLength(64);
});
