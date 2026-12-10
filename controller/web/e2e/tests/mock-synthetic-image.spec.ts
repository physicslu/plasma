import { confirmProgrammingStart, expandProgrammingSettings } from "./programming-job-test-helpers";
import { expect, test } from "@playwright/test";
import { FIRMWARE, legacyRequests, mockFleet, mockManager, operationsRoute, type MockPpu } from "./managed-programming-helpers";
import {
  programmingJobAction,
  programmingJobField,
  programmingJobStatusValue,
} from "./programming-job-test-helpers";
import {
  chooseTestTarget,
  commitProductionSites,
  factoryConsoleHeading,
  productionOperation,
  programmingJob,
} from "./production-console-helpers";

// U10: the standalone Mock provider and its "Mock Synthetic Image" intent are
// gone. A Production Batch on a Mock Site (Mock Profile) is a Manager Batch
// that carries the operator's real Programming Image bytes; the Browser never
// sends a synthetic-image intent and the result is labelled a Mock result.

const facilityId = "mock-facility-01";
const ppuId = `${facilityId}-ppu-01`;

test("Production on a Mock Site submits the operator Image in the Manager Batch, never a synthetic Image intent", async ({ page }) => {
  const ppus = mockFleet(1, [2]).map(ppu => ({ ...ppu, siteInterface: "mock" }));
  const counters = await mockManager(page, { ppus, routes: [{ ...operationsRoute(), site_interface: "mock" }] });
  await page.goto("/fleet");
  await expect(page.getByRole("heading", { name: factoryConsoleHeading })).toBeVisible();
  await commitProductionSites(page, facilityId, ppuId, [1]);
  await chooseTestTarget(page);

  const job = programmingJob(page);
  const imageName = programmingJobField(job, "image").locator("[data-image-source]");
  await productionOperation(page, "E").uncheck();
  await productionOperation(page, "V").uncheck();
  await expect(imageName).not.toContainText("Synthetic");
  await expect(programmingJobStatusValue(job)).toHaveText("IMAGE REQUIRED");
  await page.getByLabel("Production Programming Image file").setInputFiles({
    name: "mock-site.bin", mimeType: "application/octet-stream", buffer: FIRMWARE,
  });
  await expect(programmingJobStatusValue(job)).toHaveText("MANAGER BATCH READY");
  await confirmProgrammingStart(programmingJobAction(job, "start"));

  await expect.poll(() => counters.batches.length).toBe(1);
  const submitted = counters.batches[0].body;
  expect(submitted.operations).toEqual(["program"]);
  expect(Buffer.from(String(submitted.image_base64), "base64").equals(FIRMWARE)).toBe(true);
  expect(submitted).not.toHaveProperty("session_id");
  expect(submitted).not.toHaveProperty("asset");
  expect(JSON.stringify(submitted)).not.toMatch(/synthetic/i);
  expect(legacyRequests(counters)).toEqual([]);

  await expect(programmingJobStatusValue(job)).toHaveText("SUCCESS", { timeout: 20_000 });
  await expandProgrammingSettings(page);
  await expect(imageName).toHaveText("mock-site.bin");
  await expect(page.getByLabel("Production batch log")).toContainText("MOCK RESULT");
});


// ISO: class is the Manager enrollment classification, never a name heuristic.
function mixedFleet(): MockPpu[] {
  return [
    { alias: "mock-looking-physical", ppuId: "physical-1", facilityId: "mixed", siteCount: 2, enabledSites: [1, 2], ppuClass: "physical" },
    { alias: "hardware-looking-mock", ppuId: "mock-1", facilityId: "mixed", siteCount: 2, enabledSites: [1, 2], ppuClass: "mock" },
    { alias: "unclassified", ppuId: "unknown-1", facilityId: "mixed", siteCount: 2, enabledSites: [1, 2], ppuClass: "unknown" },
  ];
}

test("ISO-01–04/06: mixed Fleet Select All submits only physical targets; Mock Demo exposes only mock targets", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
  const counters = await mockManager(page, { ppus: mixedFleet() });
  const profile = { error_rate_per_mille: 0, base_time_ms: 100, throughput_bytes_per_second: 65536, jitter_ms: 0 };
  await page.route("**/api/mock/runtime?scope=mock-fleet", route => route.fulfill({ json: {
    ok: true, mock_runtime: { profile_id: "iso-test", revision: 1, enabled: true, default_image_size_bytes: 65536,
      operations: { erase: profile, program: profile, verify: profile, read: profile },
      seed: { mode: "fixed", fixed_seed: 1 } },
  } }));
  await page.goto("/fleet");
  const tree = page.locator(".productionTree");
  await expect(tree.locator(".productionTreePpu")).toHaveCount(1);
  await expect(tree).toContainText("mock-looking-physical");
  await expect(tree).not.toContainText(/hardware-looking-mock|unclassified/);
  await page.getByRole("button", { name: "Select all Sites on all PPUs", exact: true }).click();
  await page.getByRole("button", { name: "SET PRODUCTION SITES", exact: true }).click();
  await expect(page.locator("[data-production-ppu]")).toHaveCount(1);
  await chooseTestTarget(page);
  const job = programmingJob(page);
  await productionOperation(page, "P").uncheck();
  await productionOperation(page, "V").uncheck();
  await expect(programmingJobStatusValue(job)).toHaveText("MANAGER BATCH READY");
  await confirmProgrammingStart(programmingJobAction(job, "start"));
  await expect.poll(() => counters.batches.length).toBe(1);
  expect(counters.batches[0].body.targets).toEqual([{ ppu_alias: "mock-looking-physical", site_ids: [1, 2] }]);
  await expect(programmingJobStatusValue(job)).toHaveText("SUCCESS", { timeout: 20_000 });

  // Same browser transaction storage; the previous physical Batch must not
  // be projected into Mock Demo or become another accepted Start.
  await page.goto("/fleet/mock");
  await expect(page.locator('main[data-mock-only="true"]')).toBeVisible();
  await expect(tree.locator(".productionTreePpu")).toHaveCount(1);
  await expect(tree).toContainText("hardware-looking-mock");
  await expect(tree).not.toContainText(/mock-looking-physical|unclassified/);
  await expect(page.locator('[data-production-ppu="mock-looking-physical"]')).toHaveCount(0);
  await expect(tree.locator(".productionTreePpu")).toContainText("2/2 Sites");
  expect(counters.batches).toHaveLength(1);
});

test("ISO-05/06: class changes after confirmation opens do not issue a Start ID or submit a Batch", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
  const ppus = mixedFleet();
  const counters = await mockManager(page, { ppus });
  await page.goto("/fleet");
  await commitProductionSites(page, "mixed", "mock-looking-physical", [1]);
  await chooseTestTarget(page);
  await productionOperation(page, "P").uncheck();
  await productionOperation(page, "V").uncheck();
  const job = programmingJob(page);
  await expect(programmingJobStatusValue(job)).toHaveText("MANAGER BATCH READY");
  await programmingJobAction(job, "start").click();
  const confirm = page.getByTestId("confirm-programming-start");
  await expect(confirm).toBeVisible();
  ppus[0].ppuClass = "mock";
  await confirm.click();
  await expect(page.locator(".productionTreePpu")).toHaveCount(0);
  await expect(programmingJobAction(job, "start")).toBeDisabled();
  expect(counters.issued).toEqual([]);
  expect(counters.batches).toEqual([]);
  expect(counters.jobs).toEqual([]);
});
