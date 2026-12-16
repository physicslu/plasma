import { confirmProgrammingStart } from "./programming-job-test-helpers";
import { readFile } from "node:fs/promises";
import { expect, test, type Page } from "@playwright/test";
import { FIRMWARE, batchFinished, legacyRequests, mockManager, runResult, type MockPpu } from "./managed-programming-helpers";
import {
  programmingJob,
  programmingJobAction,
  programmingJobOperation,
} from "./programming-job-test-helpers";

// U10: Manager-managed only. Mock Manager / Mock PPUs at the Browser boundary;
// the Engineering session, its provenance log lines and the PPU-local Batch
// engine are gone. The operator audit contract is unchanged: every operator
// action is reconstructable from the Engineering Job Log, filters only hide
// entries on screen, and Download .log keeps the full evidence.

const facilityId = "lab";
const ppu1: MockPpu = { alias: "bench-a", ppuId: "bench-a-01", facilityId, enabledSites: [1, 2], siteCount: 2 };
const ppu2: MockPpu = { alias: "bench-b", ppuId: "bench-b-01", facilityId, enabledSites: [1, 2], siteCount: 2 };

async function openProgramming(page: Page) {
  await page.goto("/engineering");
  await page.getByRole("button", { name: "Programming", exact: true }).click();
  await expect(page.getByTestId("managed-backend")).toContainText("ONLINE");
  await expect(page.locator(".channelTable tbody tr")).toHaveCount(2);
}

test("Engineering audit log reconstructs operator actions and filters without truncating downloaded evidence", async ({ page }) => {
  const counters = await mockManager(page, { ppus: [ppu1, ppu2] });

  await openProgramming(page);
  const log = page.getByLabel("Engineering job log");
  const job = programmingJob(page, "engineering");
  await expect(log).toContainText("[NET] [MANAGER] Registry · 1 Facilities · 2 PPUs · 4 Sites");

  await page.getByLabel("Engineering PPU", { exact: true }).selectOption(ppu2.alias);
  await expect(log).toContainText(`USR OPERATOR.TARGET_SELECTED PPU ${ppu2.alias} [TARGET] SELECT · PPU ${ppu2.alias}`);

  await job.getByLabel("Target IC", { exact: true }).fill("STM32F103");
  await job.getByRole("option", { name: /STM32F103C8T6/ }).click();
  await expect(log).toContainText(`USR OPERATOR.IC_SELECTED PPU ${ppu2.alias} [TARGET IC] SELECT · STMicroelectronics / STM32F103C8T6`);

  await page.getByLabel("Select SITE 1 for programming").check();
  await page.getByLabel("Select SITE 2 for programming").check();
  await page.getByLabel("Select SITE 2 for programming").uncheck();
  await expect(log).toContainText("USR OPERATOR.SITES_SELECTED PPU bench-b [SITE] SELECTION · SITE-01, SITE-02");
  await expect(log.locator("span").first()).toContainText("OPERATOR.SITES_SELECTED PPU bench-b [SITE] SELECTION · SITE-01");

  await page.getByLabel("Engineering Programming Image file").setInputFiles({
    name: "operator-audit.bin",
    mimeType: "application/octet-stream",
    buffer: FIRMWARE,
  });
  await expect(log).toContainText("USR OPERATOR.IMAGE_SELECTED PPU bench-b [IMG] SELECT IMAGE · operator-audit.bin · 4096 B");
  // Persisted by the Manager production log, not a local [NOT SAVED] fallback.
  expect(counters.operatorEvents.map(entry => entry.event)).toContain("IMAGE_SELECTED");
  await expect(log).not.toContainText("[NOT SAVED]");

  await programmingJobOperation(job, "verify").uncheck();
  await expect(log).toContainText("USR OPERATOR.OPERATIONS_SELECTED PPU bench-b [OPS] ERASE → PROGRAM");
  await confirmProgrammingStart(programmingJobAction(job, "start"));

  await expect(log).toContainText(batchFinished("PASS"), { timeout: 20_000 });
  expect(counters.batches).toHaveLength(1);
  expect(legacyRequests(counters)).toEqual([]);
  // D1: the Batch and its Run are the Manager's own lines.
  await expect(log).toContainText(/USR BATCH\.ACCEPTED BATCH [0-9a-f]{32} ACCEPTED 1 Sites ICPN STM32F103C8T6/);
  await expect(log).toContainText(runResult("PASS", "", "1"));

  await expect(page.getByText("DAT", { exact: true })).toBeVisible();
  const logHeight = await log.evaluate(element => Number.parseFloat(getComputedStyle(element).height));
  expect(logHeight).toBeGreaterThanOrEqual(260);

  await page.getByLabel("Engineering log filter NET").uncheck();
  await page.getByLabel("Engineering log filter PPU").uncheck();
  await page.getByLabel("Engineering log filter DAT").uncheck();
  await page.getByLabel("Engineering log filter BAT").uncheck();
  await page.getByLabel("Engineering log filter SYS").uncheck();

  const visibleEntries = log.locator("span");
  await expect(visibleEntries.first()).toHaveAttribute("data-category", "USR");
  expect(await visibleEntries.count()).toBeGreaterThan(0);
  for (const category of await visibleEntries.evaluateAll(elements => elements.map(element => element.getAttribute("data-category")))) {
    expect(category).toBe("USR");
  }
  await expect(log).not.toContainText("RUN.RESULT");
  await expect(log).not.toContainText("[NET] [MANAGER]");

  const downloadPromise = page.waitForEvent("download");
  await page.getByRole("button", { name: "Download .log", exact: true }).click();
  const download = await downloadPromise;
  const path = await download.path();
  expect(path).not.toBeNull();
  const fileText = await readFile(path!, "utf8");
  // Manager lines are downloaded exactly as the log file holds them (ASCII, \uXXXX).
  expect(fileText).toContain("USR OPERATOR.IMAGE_SELECTED PPU bench-b [IMG] SELECT IMAGE \\u00b7 operator-audit.bin \\u00b7 4096 B\t{");
  expect(fileText).toContain("USR OPERATOR.OPERATIONS_SELECTED PPU bench-b [OPS] ERASE \\u2192 PROGRAM\t");
  expect(fileText).toMatch(/USR BATCH\.ACCEPTED BATCH [0-9a-f]{32} ACCEPTED 1 Sites/);
  expect(fileText).toMatch(/PPU RUN\.RESULT RUN [0-9a-f]{32} PPU bench-b SITE 1 PASS/);
  expect(fileText).toContain("[NET] [MANAGER] Registry");
});
