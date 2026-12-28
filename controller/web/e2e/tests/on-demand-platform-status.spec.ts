import { expect, test, type Page } from "@playwright/test";
import { mockFleet, mockManager, Z2, type MockPpu } from "./managed-programming-helpers";
import { commitProductionSites, factoryConsoleHeading } from "./production-console-helpers";

// POLL-01 Phase 2: a full Platform status makes the PPU verify every installed
// Bundle. Real pages, mock Manager: this counts what an open page really asks.

const SETTLED_MS = 12_000; // more than two of the longest former intervals (5 s)

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
});

function reads(page: Page, pattern: RegExp) {
  const seen: number[] = [];
  page.on("request", request => {
    if (request.method() === "GET" && pattern.test(new URL(request.url()).pathname)) seen.push(Date.now());
  });
  return seen;
}

const BOOTSTRAP = /\/registry\/[^/]+\/bootstrap$/;

async function openPpu(page: Page, seen?: number[]) {
  await page.goto("/engineering");
  if (seen) {
    // EMode opens on Programming, which reads the status once. Count the PPU page apart from it.
    await expect.poll(() => seen.length).toBeGreaterThan(0);
    await page.waitForTimeout(1_500);
    expect(seen).toHaveLength(1);
    seen.length = 0;
  }
  await page.getByRole("button", { name: "PPU", exact: true }).click();
}

async function openEmode(page: Page) {
  await page.goto("/engineering");
  await page.getByRole("button", { name: /Programming/ }).first().click();
  const foot = page.getByLabel("Selected Engineering PPU");
  await expect(foot).toContainText("Manager Alias: z2");
  return foot;
}

/** Quiet once open, then exactly one more read for the manual control. */
async function settledThenManual(page: Page, seen: number[], control: RegExp) {
  await expect.poll(() => seen.length).toBeGreaterThan(0);
  await page.waitForTimeout(1_500);
  const opened = seen.length;
  expect(opened).toBeLessThanOrEqual(2); // development Strict Mode may mount twice
  await page.waitForTimeout(SETTLED_MS);
  expect(seen.length).toBe(opened);
  await page.getByRole("button", { name: control }).click();
  await expect.poll(() => seen.length).toBe(opened + 1);
}

test("an open PPU page reads a settled PPU once, then only on request", async ({ page }) => {
  await mockManager(page, { ppus: [{ ...Z2, operationState: "IDLE" }] });
  const seen = reads(page, BOOTSTRAP);
  const sites = reads(page, /\/registry\/[^/]+\/sites$/);
  await openPpu(page, seen);
  await settledThenManual(page, seen, /^Refresh$/);
  expect(sites).toEqual([]); // Sites are read only once opened
});

test("an open PPU page reads the Platform status again when the PPU leaves IDLE or returns", async ({ page }) => {
  const ppus: MockPpu[] = [{ ...Z2, operationState: "IDLE" }];
  await mockManager(page, { ppus });
  const seen = reads(page, BOOTSTRAP);
  await openPpu(page, seen);
  await expect.poll(() => seen.length).toBeGreaterThan(0);
  await page.waitForTimeout(1_500);
  for (const [state, text] of [["RECOVERY", "Recovery Required"], ["IDLE", "Healthy"]] as const) {
    const before = seen.length;
    ppus[0].operationState = state;
    await expect(page.getByLabel("Known PPUs")).toContainText(text, { timeout: 10_000 });
    await page.waitForTimeout(4_000);
    expect(seen.length).toBe(before + 1);
  }
});

test("EMode reads once, on Recheck and when the PPU leaves IDLE or returns", async ({ page }) => {
  const ppus: MockPpu[] = [{ ...Z2, operationState: "IDLE" }];
  await mockManager(page, { ppus });
  const seen = reads(page, BOOTSTRAP);
  const foot = await openEmode(page);
  await expect(foot).toContainText("Platform READY");
  await settledThenManual(page, seen, /^Recheck$/);
  let before = seen.length;
  ppus[0].operationState = "RECOVERY";
  await expect(foot).toContainText("Platform RECOVERY REQUIRED", { timeout: 10_000 });
  await page.waitForTimeout(6_000);
  expect(seen.length).toBe(before + 1); // RECOVERY is not polled either
  before = seen.length;
  ppus[0].operationState = "IDLE";
  await expect(foot).toContainText("Platform READY", { timeout: 10_000 });
  expect(seen.length).toBe(before + 1);
});

test("a deployment is followed until it is finished", async ({ page }) => {
  const ppus: MockPpu[] = [{ ...Z2, operationState: "DEPLOYMENT" }];
  await mockManager(page, { ppus });
  const seen = reads(page, BOOTSTRAP);
  await openPpu(page);
  await expect.poll(() => seen.length, { timeout: 12_000 }).toBeGreaterThan(3);
  ppus[0].operationState = "IDLE";
  await page.waitForTimeout(5_000);
  const settled = seen.length;
  await page.waitForTimeout(8_000);
  expect(seen.length).toBe(settled);
});

for (const [state, label] of [
  ["RECOVERY", "RECOVERY REQUIRED"], ["DEPLOYMENT", "PPU MAINTENANCE"], ["BOOTING", "PPU MAINTENANCE"],
] as const) {
  test(`${state} is never shown as Ready in EMode, PMode or the PPU page`, async ({ page }) => {
    await mockManager(page, { ppus: [{ ...Z2, operationState: state }] });
    const foot = await openEmode(page);
    await expect(foot).toContainText(`Platform ${label}`);
    await expect(page.getByLabel("Engineering PPU", { exact: true })).toContainText(label);
    await expect(foot).not.toContainText("READY");
    await openPpu(page);
    const snapshot = page.getByLabel("Known PPUs");
    await expect(snapshot).toContainText(state === "RECOVERY" ? "Recovery Required" : "Maintenance");
    await expect(snapshot).not.toContainText("Healthy");
  });
}

test("PMode shows a PPU in RECOVERY as not ready and recovers by itself", async ({ page }) => {
  const ppus = mockFleet(1, [2]);
  await mockManager(page, { ppus });
  await page.goto("/fleet");
  await expect(page.getByRole("heading", { name: factoryConsoleHeading })).toBeVisible();
  await commitProductionSites(page, "mock-facility-01", "mock-facility-01-ppu-01", [1, 2]);
  const health = page.getByLabel("Factory communication health");
  await expect(health).toContainText("PPU 1/1 READY", { timeout: 15_000 });
  ppus[0].operationState = "RECOVERY";
  await expect(health).not.toContainText("PPU 1/1 READY", { timeout: 15_000 });
  ppus[0].operationState = "IDLE";
  await expect(health).toContainText("PPU 1/1 READY", { timeout: 15_000 });
});

test("the two Sites cards share one timer and one request", async ({ page }) => {
  await mockManager(page, { ppus: [{ ...Z2, operationState: "IDLE" }] });
  await page.route(/\/api\/manager\/registry\/[^/]+\/sites$/, route => route.fulfill({ json: {
    ok: true, rest_contract_version: "3", site_configuration: {
      source: "default", runtime_apply_supported: true, reconciliation: "in_sync",
      desired_runtime_revision: `sha256:${"0".repeat(64)}`, runtime_ppu_id: "z2-hil",
      sites: [{ site_id: 1, desired_revision: `sha256:${"0".repeat(64)}`, reconciliation: "in_sync",
        desired: { enabled: true, interface: "openocd" },
        actual: { enabled: true, interface: "openocd", target: null, state: "idle", current_job_id: null } }] } } }));
  const seen = reads(page, /\/registry\/[^/]+\/sites$/);
  await openPpu(page);
  await page.getByLabel("Site Configuration", { exact: true }).locator("summary").first().click();
  await expect(page.getByLabel("Site Desired Runtime Activation")).toBeVisible();
  await expect(page.getByLabel("Programming Site Configuration")).toBeVisible();
  await page.waitForTimeout(1_000);
  const opened = seen.length;
  await page.waitForTimeout(10_000);
  const added = seen.slice(opened);
  expect(added.length).toBeGreaterThanOrEqual(3); // still live
  expect(added.length).toBeLessThanOrEqual(5); // 10 s / 2.5 s; two timers made 8
});
