import { expect, test, type Page } from "@playwright/test";
import { FIRMWARE, mockManager, operationsRoute, type MockPpu } from "./managed-programming-helpers";
import { chooseTestTarget, commitProductionSites, programmingJob } from "./production-console-helpers";
import { confirmProgrammingStart, programmingJobAction, programmingJobStatusValue } from "./programming-job-test-helpers";

// #2012 phase B: customer Routes are chosen by name, on either Console.
const IC = "ACME-F103-64K";
const ROUTE = "customer.acme-f103";
const MARK = "CUSTOMER / NOT QUALIFIED";
const fleet: MockPpu[] = [
  { alias: "real", ppuId: "real-1", facilityId: "mixed", siteCount: 1, enabledSites: [1], ppuClass: "physical" },
  { alias: "mock", ppuId: "mock-1", facilityId: "mixed", siteCount: 2, enabledSites: [1, 2], ppuClass: "mock" },
];
const customer = (route_id: string, icpn: string) => ({ ...operationsRoute(), route_id, icpn,
  qualification: MARK, status: "VALID", route_sha256: "d".repeat(64) });
const customerRoutes = [customer(ROUTE, IC), customer("customer.own-c8", "STM32F103C8T6"),
  { route_id: "customer.damaged", qualification: MARK, status: "INVALID", reason: "ROUTE_JSON_INVALID" }];

async function open(page: Page, path: string, options: Parameters<typeof mockManager>[1] = {}) {
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
  const counters = await mockManager(page, { ppus: fleet, customerRoutes, localIcs: [IC], ...options });
  const timing = { error_rate_per_mille: 0, base_time_ms: 100, throughput_bytes_per_second: 65536, jitter_ms: 0 };
  await page.route("**/api/mock/runtime?scope=mock-fleet", route => route.fulfill({ json: {
    ok: true, mock_runtime: { profile_id: "t", revision: 1, enabled: true, default_image_size_bytes: 65536,
      operations: { erase: timing, program: timing, verify: timing, read: timing }, seed: { mode: "fixed", fixed_seed: 1 } } } }));
  await page.goto(path);
  await expect(page.locator(".productionTreePpu")).toHaveCount(1);
  return counters;
}
const resources = (page: Page) => page.getByLabel("Programming Resources", { exact: true });
const options = (page: Page) => resources(page).locator("option").allTextContents();

async function chooseCustomerIc(page: Page) {
  await page.getByLabel("Target IC", { exact: true }).fill("ACME");
  const found = page.getByRole("option", { name: new RegExp(IC) });
  await expect(found).toContainText("CUSTOMER IC / UNVERIFIED");
  await found.click();
  await expect(page.getByLabel("Target IC", { exact: true })).toHaveValue(IC);
}

test("a customer IC runs only the customer Route the operator named", async ({ page }) => {
  const counters = await open(page, "/fleet/mock");
  await chooseCustomerIc(page);
  const job = programmingJob(page);
  expect(await options(page)).toEqual(["Select a customer Route", ROUTE, "customer.damaged · INVALID (ROUTE_JSON_INVALID)"]);
  await expect(resources(page)).toHaveValue("");
  await expect(programmingJobAction(job, "start")).toBeDisabled();

  await resources(page).selectOption(ROUTE);
  await expect(page.locator("[data-customer-route]")).toHaveText(MARK);
  const profile = page.getByLabel("Production Programming Profile");
  await expect(profile).toHaveValue(`builtin:${ROUTE}`);
  await page.getByLabel("Production Programming Image file").setInputFiles({
    name: "own.bin", mimeType: "application/octet-stream", buffer: FIRMWARE });
  await expect(programmingJobStatusValue(job)).toHaveText("MANAGER BATCH READY");
  await programmingJobAction(job, "start").click();
  await expect(page.getByRole("dialog")).toContainText(`${ROUTE} · ${MARK}`);
  await expect(page.getByRole("dialog")).toContainText(IC);
  await page.getByTestId("confirm-programming-start").click();
  await expect.poll(() => counters.batches.length).toBe(1);
  expect(counters.batches[0].body).toMatchObject({ icpn: IC, route_id: ROUTE, route_sha256: "d".repeat(64), targets: [{ ppu_alias: "mock", site_ids: [1, 2] }] });
  expect(counters.batches[0].body).not.toHaveProperty("profile");
  await expect(programmingJobStatusValue(job)).toHaveText("SUCCESS", { timeout: 20_000 });
  await expect(page.getByText(`${MARK} · ${ROUTE}`)).toBeVisible();
});

test("an official IC stays on its official Route until another is named, and again after an IC change", async ({ page }) => {
  const counters = await open(page, "/fleet/mock");
  await chooseTestTarget(page);
  expect(await options(page)).toEqual(["Official", "customer.own-c8", "customer.damaged · INVALID (ROUTE_JSON_INVALID)"]);
  await expect(resources(page)).toHaveValue("");
  await resources(page).selectOption("customer.own-c8");
  await chooseCustomerIc(page);
  await expect(resources(page)).toHaveValue("");
  await chooseTestTarget(page);
  await expect(resources(page)).toHaveValue("");
  await expect(page.getByLabel("Production Programming Profile")).toBeVisible();
  await confirmProgrammingStart(programmingJobAction(programmingJob(page), "start"));
  await expect.poll(() => counters.batches.length).toBe(1);
  expect(counters.batches[0].body.icpn).toBe("STM32F103C8T6");
  expect(counters.batches[0].body).not.toHaveProperty("route_id");
  expect(counters.batches[0].body).not.toHaveProperty("route_sha256");
  await expect(programmingJobStatusValue(programmingJob(page))).toHaveText("SUCCESS", { timeout: 20_000 });
  await expect(page.getByText(MARK)).toHaveCount(0);
});

test("a saved Profile is offered with its own Route only, and the Batch names both", async ({ page }) => {
  const counters = await open(page, "/fleet/mock");
  await chooseTestTarget(page);
  const profile = page.getByLabel("Production Programming Profile");
  await page.evaluate(async () => {
    const listed = await (await fetch("/api/manager/programming/profiles?icpn=STM32F103C8T6")).json();
    const own = listed.builtin.find((item: { base_route_id: string }) => item.base_route_id === "customer.own-c8");
    await fetch("/api/manager/programming/profiles?ppu_alias=mock", { method: "POST",
      body: JSON.stringify({ display_name: "Own speed", base_route_id: "customer.own-c8", profile: own.profile }) });
  });
  await resources(page).selectOption("customer.own-c8");
  await expect(profile).toHaveValue("builtin:customer.own-c8");
  const own = profile.locator("option", { hasText: "Own speed" });
  await expect(own).toHaveCount(1);
  await resources(page).selectOption("");
  await expect(profile).toHaveValue("builtin:z2-site2-stm32f103c8t6-operations");
  await expect(own).toHaveCount(0);
  await expect(profile.locator("option", { hasText: "customer." })).toHaveCount(0);

  await resources(page).selectOption("customer.own-c8");
  await profile.selectOption(await own.getAttribute("value") ?? "");
  await programmingJobAction(programmingJob(page), "start").click();
  await expect(page.getByRole("dialog")).toContainText(`customer.own-c8 · ${MARK}`);
  await expect(page.getByRole("dialog")).toContainText("Own speed");
  await page.getByTestId("confirm-programming-start").click();
  await expect.poll(() => counters.batches.length).toBe(1);
  expect(counters.batches[0].body).toMatchObject({ icpn: "STM32F103C8T6", route_id: "customer.own-c8",
    profile: { revision: 1 } });
});

test("the physical Console runs the customer Route named there, and takes no choice from the Mock Console", async ({ page }) => {
  const counters = await open(page, "/fleet/mock");
  await page.goto("/demo");
  await page.locator('a[href="/fleet/mock"]').click();
  await chooseCustomerIc(page);
  await resources(page).selectOption(ROUTE);
  await page.goBack();                           // the choice lives in the session
  await page.locator('a[href="/fleet"]').first().click();
  await commitProductionSites(page, "mixed", "real", [1]);
  await expect(page.getByLabel("Target IC", { exact: true })).toHaveValue("");
  await expect(page.locator("[data-customer-route]")).toHaveCount(0);

  await chooseCustomerIc(page);
  await expect(resources(page)).toHaveValue("");
  await expect(programmingJobAction(programmingJob(page), "start")).toBeDisabled();
  await resources(page).selectOption(ROUTE);
  await expect(page.locator("[data-customer-route]")).toHaveText(MARK);
  await page.getByLabel("Production Programming Image file").setInputFiles({
    name: "own.bin", mimeType: "application/octet-stream", buffer: FIRMWARE });
  await programmingJobAction(programmingJob(page), "start").click();
  await expect(page.getByRole("dialog")).toContainText(`${ROUTE} · ${MARK}`);
  await page.getByTestId("confirm-programming-start").click();
  await expect.poll(() => counters.batches.length).toBe(1);
  expect(counters.batches[0].body).toMatchObject({ icpn: IC, route_id: ROUTE, route_sha256: "d".repeat(64), targets: [{ ppu_alias: "real", site_ids: [1] }] });
});

test("without customer Routes the Mock Console is unchanged", async ({ page }) => {
  await open(page, "/fleet/mock", { customerRoutes: undefined, localIcs: undefined });
  await chooseTestTarget(page);
  await expect(page.getByLabel("Production Programming Profile")).toBeVisible();
  await expect(resources(page)).toHaveCount(0);
});

test("a named customer Route that is gone blocks the start, never the official Route instead", async ({ page }) => {
  const routes: Array<Record<string, unknown>> = [customer("customer.own-c8", "STM32F103C8T6")];
  const counters = await open(page, "/fleet/mock", { customerRoutes: routes });
  await page.goto("/demo");
  await page.locator('a[href="/fleet/mock"]').click();
  await resources(page).selectOption("customer.own-c8");
  await expect(programmingJobStatusValue(programmingJob(page))).toHaveText("MANAGER BATCH READY");
  await page.goBack();                           // the choice lives in the session
  routes.length = 0;                             // removed on the Controller meanwhile
  await page.locator('a[href="/fleet/mock"]').click();
  await expect(resources(page)).toHaveValue("customer.own-c8");
  await expect(programmingJobStatusValue(programmingJob(page))).toHaveText("CUSTOMER ROUTE UNAVAILABLE");
  await expect(programmingJobAction(programmingJob(page), "start")).toBeDisabled();
  await resources(page).selectOption("");
  await expect(programmingJobStatusValue(programmingJob(page))).toHaveText("MANAGER BATCH READY");
  expect(counters.batches).toEqual([]);
});

test("a Route replaced after the confirmation is refused by the Manager, shown and never resent", async ({ page }) => {
  await open(page, "/fleet/mock");
  const sent: string[] = [];
  await page.route(/\/api\/manager\/programming\/batches$/, async route => {
    if (route.request().method() !== "POST") return route.fallback();
    sent.push(route.request().postDataJSON().route_sha256);
    await route.fulfill({ status: 409, json: { ok: false, error: { code: "customer_route_changed", message: "the Route changed" } } });
  });
  await chooseCustomerIc(page);
  await resources(page).selectOption(ROUTE);
  await confirmProgrammingStart(programmingJobAction(programmingJob(page), "start"));
  await expect(page.getByText(/the Route changed/).first()).toBeVisible();
  await expect(page.getByText("START RECONCILIATION REQUIRED")).toHaveCount(0);
  expect(sent).toEqual(["d".repeat(64)]);
});

for (const answer of [{ answeredRoute: "customer.other" }, { answeredRouteSha: "e".repeat(64) }]) test(`a Batch answer that names another customer Route is held, never resent (${Object.keys(answer)})`, async ({ page }) => {
  const counters = await open(page, "/fleet/mock", answer);
  await chooseCustomerIc(page);
  await resources(page).selectOption(ROUTE);
  await confirmProgrammingStart(programmingJobAction(programmingJob(page), "start"));
  await expect(page.getByTestId("managed-readiness")).toContainText("START RECONCILIATION REQUIRED");
  await expect(programmingJobAction(programmingJob(page), "start")).toBeDisabled();
  expect(counters.batches).toHaveLength(1);
});

test("the physical Console asks before a HEX file is cut, and marks the result", async ({ page }) => {
  const plan = "7".repeat(64);
  const counters = await open(page, "/fleet", { truncation: { plan_sha256: plan,
    dropped: [{ address: 0x08010000, length: 24 }], dropped_bytes: 24 } });
  await commitProductionSites(page, "mixed", "real", [1]);
  await chooseCustomerIc(page);
  await resources(page).selectOption(ROUTE);
  await page.getByLabel("Production Programming Image file").setInputFiles({
    name: "own.hex", mimeType: "application/octet-stream", buffer: Buffer.from(":00000001FF\n") });
  const job = programmingJob(page);
  await confirmProgrammingStart(programmingJobAction(job, "start"));
  const notice = page.getByTestId("truncation-notice");
  await expect(notice).toHaveAttribute("data-truncation", "required", { timeout: 20_000 });
  await expect(notice).toContainText("24 B · 0x08010000–0x08010017 (24 B)");
  await expect(programmingJobStatusValue(job)).not.toContainText("SUCCESS");
  await notice.getByTestId("truncation-accept").click();
  await expect(page.getByTestId("truncation-confirmation")).toContainText("24 B");
  await page.getByTestId("confirm-programming-start").click();
  await expect(programmingJobStatusValue(job)).toHaveText("SUCCESS — TRUNCATED", { timeout: 20_000 });
  expect(counters.batches).toHaveLength(2);
  expect(counters.batches[0].body).not.toHaveProperty("truncation_approval");
  expect(counters.batches[1].body).toMatchObject({ truncation_approval: plan, image_filename: "own.hex",
    route_id: ROUTE, route_sha256: "d".repeat(64) });
  await expect(page.locator(".factorySiteLedCard, article").filter({ hasText: "PASS — TRUNCATED" }).first()).toBeVisible();
});
