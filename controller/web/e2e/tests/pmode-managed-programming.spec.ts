import { confirmProgrammingStart, expandProgrammingSettings } from "./programming-job-test-helpers";
import { expect, test, type Page } from "@playwright/test";
import { createHash } from "node:crypto";
import {
  BUNDLE, FIRMWARE, RESOURCE_SHA, Z2, batchFinished, legacyRequests, mockManager, runResult, sha, siteEnded,
  type Counters, type MockPpu, type RunScript,
} from "./managed-programming-helpers";

// Host-only Console acceptance of PMode → Factory Console on the formal
// Manager backend. Mock Manager / Mock PPUs / Fake Provider at the Browser
// boundary. These results are NOT multi-PPU or multi-Site physical evidence
// and never count as production qualification.

const LINE2: MockPpu = { alias: "line2", ppuId: "line2-01", facilityId: "lab", enabledSites: [2] };
const imageFile = { name: "app.bin", mimeType: "application/octet-stream", buffer: FIRMWARE };
const bundleFile = { name: "customer-release.zip", mimeType: "application/zip", buffer: BUNDLE };

async function openFactory(page: Page) {
  await page.goto("/fleet");
  const factory = page.locator('main[data-programming-backend="manager"]');
  await expect(factory).toBeVisible();
  await expect(page.locator(".productionTreeFacility").first()).toBeVisible();
  await page.evaluate(() => document.querySelectorAll("details").forEach(item => { item.open = true; }));
  return factory;
}

async function prepare(page: Page, selection: Array<[string, number[]]>, source: "image" | "bundle" | null = "image") {
  const factory = await openFactory(page);
  for (const [alias, siteIds] of selection) {
    for (const siteId of siteIds) await page.getByLabel(`Production Set lab ${alias} SITE-0${siteId}`).check();
  }
  await page.getByRole("button", { name: "SET PRODUCTION SITES" }).click();
  const job = page.getByRole("region", { name: "Production Programming Job" });
  await job.getByLabel("Target IC").fill("STM32F103");
  await page.getByRole("option", { name: /STM32F103C8T6/ }).click();
  if (source === "bundle") {
    await job.getByRole("radio", { name: "Bundle", exact: true }).click();
    await job.getByLabel("Production Programming Bundle file").setInputFiles(bundleFile);
  } else if (source === "image") {
    await job.getByLabel("Production Programming Image file").setInputFiles(imageFile);
  }
  return { factory, job, start: job.getByRole("button", { name: /START PROGRAMMING/ }) };
}

const site = (page: Page, alias: string, siteId: number) =>
  page.locator(`[data-production-ppu="${alias}"] [data-production-site="${siteId}"]`);
const summary = (page: Page) => page.getByRole("region", { name: "Production Batch Summary" });
// The FACTORY LOG is the only on-screen operation record in PMode: the
// RECEIPTS & DIAGNOSTICS panel and its per-Site run views were removed.
const factoryLog = (page: Page) => page.getByLabel("Production batch log");
const writes = (counters: Counters) => counters.mutations.filter(entry => !entry.endsWith("/api/manager/ppu"));

async function finished(page: Page) {
  await expect(page.getByRole("status", { name: "BATCH STATUS" })).toHaveText(/SUCCESS|PARTIAL|ERROR|CANCELLED/, { timeout: 30_000 });
}


test.beforeEach(async ({ page }) => {
  // These workflow tests assert English UI copy; locale is explicit, not an implicit default.
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
});

test("PMode topology remains Manager Registry/Fleet and never calls the Mock programming endpoint", async ({ page }) => {
  const counters = await mockManager(page, { ppus: [Z2, LINE2,
    { alias: "spare", ppuId: "spare-01", lifecycle: "pending" }] });
  await openFactory(page);
  await expect(page.getByLabel("Factory communication health")).toContainText("Gateway ONLINE");
  await expect(page.locator(".productionTreePpu")).toHaveCount(2);
  expect(legacyRequests(counters)).toEqual([]);
  expect(writes(counters)).toEqual([]);
});

test("one Manager Start and ONE canonical Batch serves two PPUs with separate Job/Binding identities", async ({ page }) => {
  const counters = await mockManager(page, { ppus: [Z2, LINE2] });
  const { job, start } = await prepare(page, [["z2", [2]], ["line2", [2]]]);
  await expect(job.getByLabel("Repeat Count")).toBeEnabled();
  await expect(job.getByLabel("Repeat Count")).toHaveValue("1");
  await expect(job.getByLabel("Replace IC before next Cycle")).toBeChecked();
  await expect(start).toBeEnabled();
  await confirmProgrammingStart(start, true);
  await finished(page);
  expect(counters.issued).toHaveLength(1);
  expect(counters.batches).toHaveLength(1);
  expect(counters.batches[0].body.targets).toEqual([
    { ppu_alias: "z2", site_ids: [2] }, { ppu_alias: "line2", site_ids: [2] },
  ]);
  expect(counters.batches[0].body.operations).toEqual(["erase", "program", "verify"]);
  expect(counters.batches[0].body.repeat).toBe(1);
  expect(counters.starts.map(item => item.alias)).toEqual(["z2", "line2"]);
  expect(new Set(counters.starts.map(item => item.body.plan_id)).size).toBe(2);
  expect(new Set(counters.jobs).size).toBe(2);
  await expect(site(page, "z2", 2)).toHaveAttribute("data-site-state", "success");
  await expect(site(page, "line2", 2)).toHaveAttribute("data-site-state", "success");
  await expect(summary(page)).toContainText("100.0%");
  await expect(factoryLog(page)).toContainText(batchFinished("PASS SITES 2 PASS 2"));
  expect(legacyRequests(counters)).toEqual([]);
  await expect(page.locator("[data-receipt-site]")).toHaveCount(0);
});

test("Site PASS/FAIL is per-Unit, not inferred from Batch HTTP 200; yield counts once", async ({ page }) => {
  const script = (_alias: string, siteId: number): RunScript =>
    siteId === 2 ? { outcome: "FAIL", reason: "READBACK_SHA256_MISMATCH", safeOff: true } : {};
  const counters = await mockManager(page, { ppus: [{ ...Z2, enabledSites: [1, 2] }], script });
  const { job, start } = await prepare(page, [["z2", [1, 2]]]);
  await job.getByLabel("Site Retry Limit").fill("0");
  await confirmProgrammingStart(start);
  await finished(page);
  await expect(site(page, "z2", 1)).toHaveAttribute("data-site-state", "success");
  await expect(site(page, "z2", 2)).toHaveAttribute("data-site-state", "faulted");
  await expect(summary(page)).toContainText("50.0%");
  expect(counters.batches).toHaveLength(1);
  expect(counters.starts).toHaveLength(2);
  await expect(factoryLog(page)).toContainText("READBACK_SHA256_MISMATCH");
});

test("UNKNOWN latches its PPU but another PPU can complete; no blind repeat", async ({ page }) => {
  const script = (alias: string, siteId: number): RunScript => alias === "z2" && siteId === 1
    ? { outcome: "OUTCOME_UNKNOWN", reason: "JOB_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT" } : {};
  const counters = await mockManager(page, {
    ppus: [{ ...Z2, enabledSites: [1, 2] }, LINE2], script,
  });
  const { job, start } = await prepare(page, [["z2", [1, 2]], ["line2", [2]]]);
  await job.getByLabel("Site Retry Limit").fill("0");
  await confirmProgrammingStart(start);
  await finished(page);
  await expect(site(page, "z2", 1)).toHaveAttribute("data-site-state", "error");
  await expect(site(page, "z2", 2)).toHaveAttribute("data-site-state", "stopped");
  await expect(site(page, "line2", 2)).toHaveAttribute("data-site-state", "success");
  expect(counters.issued).toHaveLength(1);
  expect(counters.batches).toHaveLength(1);
  expect(counters.starts.map(item => item.alias)).toEqual(["z2", "line2"]);
  await expect(page.getByTestId("managed-readiness")).toContainText("START RECONCILIATION REQUIRED");
});

test("offline or interface-incompatible PPU fails closed before Manager Start", async ({ page }) => {
  const counters = await mockManager(page, { ppus: [Z2, { ...LINE2, transport: "unreachable" }] });
  const { start } = await prepare(page, [["z2", [2]], ["line2", [2]]]);
  await expect(page.getByTestId("managed-readiness")).toContainText("PPU OFFLINE");
  await expect(start).toBeDisabled();
  expect(counters.issued).toHaveLength(0);
  expect(counters.batches).toHaveLength(0);
});

test("mixed OpenOCD and Mock interfaces require a matching Profile; never fabricate HIL success", async ({ page }) => {
  const counters = await mockManager(page, { ppus: [Z2, { ...LINE2, siteInterface: "mock" }] });
  const { start } = await prepare(page, [["z2", [2]], ["line2", [2]]]);
  await expect(page.getByTestId("managed-readiness")).toContainText("PROGRAMMING UNAVAILABLE");
  await expect(start).toBeDisabled();
  expect(counters.batches).toHaveLength(0);
});

test("native Manager Retry is bounded 0..5 and only a definite FAIL can retry", async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({ outcome: "FAIL", safeOff: true }) });
  const { job, start } = await prepare(page, [["z2", [2]]]);
  const retry = job.getByLabel("Site Retry Limit");
  await expect(retry).toBeEnabled();
  await retry.fill("6");
  await expect(start).toBeDisabled();
  await retry.fill("1");
  await expect(start).toBeEnabled();
  await confirmProgrammingStart(start);
  await finished(page);
  expect(counters.batches).toHaveLength(1);
  expect(counters.batches[0].body.retry_limit).toBe(1);
  expect(counters.starts).toHaveLength(2);
});

test("Stop Policy is enforced by Manager, and does not resubmit later Sites", async ({ page }) => {
  const counters = await mockManager(page, {
    ppus: [{ ...Z2, enabledSites: [1, 2] }, LINE2],
    script: () => ({ outcome: "FAIL", safeOff: true }),
  });
  const { job, start } = await prepare(page, [["z2", [1, 2]], ["line2", [2]]]);
  await job.getByLabel("Site Retry Limit").fill("0");
  await job.getByLabel("Stop Policy").selectOption("1");
  await confirmProgrammingStart(start);
  await finished(page);
  expect(counters.batches[0].body.stop_policy).toEqual({ kind: "failed_sites", threshold: 1 });
  expect(counters.starts).toHaveLength(1);
  await expect(site(page, "z2", 2)).toHaveAttribute("data-site-state", "stopped");
});

test("ABORT uses canonical Manager Stop API; in-flight Job completes without resubmission", async ({ page }) => {
  const counters = await mockManager(page, {
    ppus: [Z2, LINE2], script: () => ({ runningPolls: 6 }),
  });
  const { job, start } = await prepare(page, [["z2", [2]], ["line2", [2]]]);
  await confirmProgrammingStart(start);
  await expect(site(page, "z2", 2)).toHaveAttribute("data-site-state", "running");
  await job.getByRole("button", { name: "ABORT" }).click();
  await finished(page);
  expect(counters.stops).toHaveLength(1);
  expect(counters.starts.map(item => item.alias)).toEqual(["z2"]);
});

test("switching Image to Bundle clears source and never submits by itself", async ({ page }) => {
  const counters = await mockManager(page);
  const { job, start } = await prepare(page, [["z2", [2]]]);
  await expect(start).toBeEnabled();
  await job.getByRole("radio", { name: "Bundle", exact: true }).click();
  await expect(page.getByTestId("managed-readiness")).toContainText("BUNDLE REQUIRED");
  await expect(start).toBeDisabled();
  expect(counters.issued).toHaveLength(0);
  expect(counters.batches).toHaveLength(0);
});

test("Bundle goes unchanged in one canonical multi-PPU request", async ({ page }) => {
  const counters = await mockManager(page, { ppus: [Z2, LINE2] });
  const { start } = await prepare(page, [["z2", [2]], ["line2", [2]]], "bundle");
  await confirmProgrammingStart(start);
  await finished(page);
  expect(counters.batches).toHaveLength(1);
  expect(Buffer.from(String(counters.batches[0].body.bundle_base64), "base64").equals(BUNDLE)).toBe(true);
  expect(counters.batches[0].body).not.toHaveProperty("image_base64");
});

test("definite 4xx refusal does not start a Site and does not pretend success", async ({ page }) => {
  const counters = await mockManager(page, {
    batchStatus: 422, batchError: { code: "bundle_resource_not_qualified", message: "Resource Set mismatch" },
  });
  const { start } = await prepare(page, [["z2", [2]]]);
  await confirmProgrammingStart(start);
  await expect(factoryLog(page)).toContainText("Resource Set mismatch");
  expect(counters.batches).toHaveLength(1);
  expect(counters.voids).toEqual(counters.issued);
  expect(counters.jobs).toHaveLength(0);
});

test("browser reload observes the SAME durable Manager Batch, never queues new Jobs", async ({ page }) => {
  const counters = await mockManager(page, {
    ppus: [Z2, LINE2], script: () => ({ runningPolls: 8 }),
  });
  const { start } = await prepare(page, [["z2", [2]], ["line2", [2]]]);
  await confirmProgrammingStart(start);
  await expect(site(page, "z2", 2)).toHaveAttribute("data-site-state", "running");
  await page.reload();
  await expect(page.getByRole("status", { name: "BATCH STATUS" })).toHaveText(/RUNNING|SUCCESS/, { timeout: 20_000 });
  expect(counters.batches).toHaveLength(1);
  expect(counters.issued).toHaveLength(1);
  await finished(page);
  const reads = counters.requests.filter(item => item.startsWith("GET /api/manager/programming/batches/"));
  expect(reads.length).toBeLessThan(25); // One bounded observer, no topology/effect feedback loop.
  expect(counters.starts).toHaveLength(2);
});

test("UNKNOWN appearing after reload retains a Start hold after terminal Batch cleanup", async ({ page }) => {
  const counters = await mockManager(page, {
    ppus: [Z2, LINE2],
    script: (alias) => alias === "z2"
      ? { outcome: "OUTCOME_UNKNOWN", reason: "JOB_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT", runningPolls: 4 }
      : { runningPolls: 4 },
  });
  const { start } = await prepare(page, [["z2", [2]], ["line2", [2]]]);
  await confirmProgrammingStart(start);
  await expect(site(page, "z2", 2)).toHaveAttribute("data-site-state", "running");
  await page.reload();
  await expect(page.getByTestId("managed-readiness"))
    .toContainText("START RECONCILIATION REQUIRED", { timeout: 20_000 });
  await page.reload();
  await expect(page.getByTestId("managed-readiness"))
    .toContainText("START RECONCILIATION REQUIRED", { timeout: 20_000 });
  expect(counters.issued).toHaveLength(1);
  expect(counters.batches).toHaveLength(1);
});

for (const client of ["this page after a reload", "another client"] as const) {
  test(`UNKNOWN Sites of a Batch of ${client} are listed and released one by one (#1857)`, async ({ page }) => {
    const counters = await mockManager(page, {
      ppus: [Z2, LINE2],
      script: () => ({ outcome: "OUTCOME_UNKNOWN", reason: "JOB_RESULT_UNKNOWN_DO_NOT_RESUBMIT" }),
      unknownRecord: alias => alias === "z2"
        ? { state: "RECORDED", reason: null, job_state: "success", safe_off_state: "VERIFIED", receipt_sha256: "a".repeat(64) }
        : { state: "NO_PROOF", reason: "RECEIPT_MISSING", job_state: null, safe_off_state: null, receipt_sha256: null },
    });
    const { start } = await prepare(page, [["z2", [2]], ["line2", [2]]]);
    await confirmProgrammingStart(start);
    const list = page.getByTestId("unknown-runs");
    await expect(list.getByRole("listitem")).toHaveCount(2, { timeout: 20_000 });
    // A second client knows nothing about the Start: only the Manager does.
    if (client === "another client") await page.evaluate(() => sessionStorage.clear());
    await page.reload();
    await expect(list.getByRole("listitem")).toHaveCount(2);
    if (client !== "another client") {
      await expect(page.getByTestId("managed-readiness")).toContainText("START RECONCILIATION REQUIRED");
    }
    await expect(list.getByRole("listitem").filter({ hasText: "z2 · SITE2" })).toContainText("The PPU recorded: success, SAFE_OFF proved");
    await expect(list.getByRole("listitem").filter({ hasText: "line2 · SITE2" })).toContainText("No proof");
    const before = counters.mutations.length;
    expect(counters.acks).toBe(0);
    await list.getByRole("button", { name: "Acknowledge z2 SITE2" }).click();
    await expect(list.getByRole("listitem")).toHaveCount(1);
    await expect(list).toContainText("line2 · SITE2");
    expect(counters.acks).toBe(1);
    await list.getByRole("button", { name: "Acknowledge line2 SITE2" }).click();
    await expect(list).toHaveCount(0);
    // The held Start of this page is released with the last acknowledgement.
    await expect(page.getByTestId("reconcile-managed-start")).toHaveCount(0);
    await expect.poll(() => page.evaluate(() => sessionStorage.getItem("plasma-managed-production-start-v1"))).toBeNull();
    expect(counters.acks).toBe(2);
    expect(counters.mutations.slice(before).filter(entry => !entry.endsWith("/acknowledge"))).toEqual([]);
    expect(counters.batches).toHaveLength(1);
  });
}

test("lost Batch POST response is held by Start ID and read-only reconciled, never resent", async ({ page }) => {
  const counters = await mockManager(page, { batchLost: true });
  const { start } = await prepare(page, [["z2", [2]]]);
  await confirmProgrammingStart(start);
  await expect(page.getByTestId("managed-readiness")).toContainText("START RECONCILIATION REQUIRED");
  expect(counters.batches).toHaveLength(1);
  await page.reload();
  await expect.poll(() => counters.reconciles.length).toBeGreaterThan(0);
  expect(counters.batches).toHaveLength(1);
  expect(counters.issued).toHaveLength(1);
});

test("Erase-only is one Manager programming Job with an explicit Route flash range and no Image", async ({ page }) => {
  const counters = await mockManager(page);
  const { job } = await prepare(page, [["z2", [2]]], null);
  await job.locator('[data-programming-job-operation="program"]').uncheck();
  await job.locator('[data-programming-job-operation="verify"]').uncheck();
  const start = job.getByRole("button", { name: /START PROGRAMMING/ });
  await expect(start).toBeEnabled();
  await confirmProgrammingStart(start);
  await finished(page);
  expect(counters.batches[0].body.operations).toEqual(["erase"]);
  expect(counters.batches[0].body).not.toHaveProperty("image_base64");
  expect(counters.batches[0].body.address).toBe(0x08000000);
  expect(counters.batches[0].body.length).toBe(65536);
});

// A journal outage must not hide or release an already admitted write, even
// though reload clears the IC/source controls. Reconciliation is GET-only.
for (const retainStart of [true, false]) {
 test(`unreadable persisted Batch with ${retainStart ? "immutable Start" : "only the older Batch ID"} stays held before IC selection and submits nothing`, async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({ runningPolls: 6 }) });
  const { start } = await prepare(page, [["z2", [2]]]);
  await confirmProgrammingStart(start);
  await expect(site(page, "z2", 2)).toHaveAttribute("data-site-state", "running");
  const held = await page.evaluate(() => sessionStorage.getItem("plasma-managed-production-start-v1"));
  expect(held).toMatch(/^[0-9a-f]{32}$/);
  if (!retainStart) await page.evaluate(() => sessionStorage.removeItem("plasma-managed-production-start-v1"));
  await page.route("**/api/manager/programming/batches/*", route => route.fulfill({
    status: 503, contentType: "application/json", body: JSON.stringify({ error: { message: "Journal unavailable" } }),
  }));
  await page.reload();
  await expect(page.getByTestId("managed-readiness")).toContainText(retainStart ? "START RECONCILIATION REQUIRED" : "BATCH OBSERVATION REQUIRED");
  await expect(page.getByRole("region", { name: "Production Programming Job" }).getByLabel("Target IC")).toHaveValue("");
  await expect(page.getByRole("button", { name: /START PROGRAMMING/ })).toBeDisabled();
  expect(await page.evaluate(() => sessionStorage.getItem("plasma-managed-production-start-v1"))).toBe(retainStart ? held : null);
  expect(counters.issued).toHaveLength(1);
  expect(counters.batches).toHaveLength(1);
  expect(counters.starts).toHaveLength(1);
  await page.unroute("**/api/manager/programming/batches/*");
  if (retainStart) await page.getByRole("button", { name: "RECONCILE MANAGER START" }).click();
  else await page.reload();
  await finished(page);
  expect(counters.issued).toHaveLength(1);
  expect(counters.batches).toHaveLength(1);
  expect(counters.starts).toHaveLength(1);
});
}

test("a journal response for a different Start cannot replace the immutable reload hold", async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({ runningPolls: 6 }) });
  const { start } = await prepare(page, [["z2", [2]]]);
  const accepted = page.waitForResponse(response => response.request().method() === "POST"
    && response.url().endsWith("/api/manager/programming/batches"));
  await confirmProgrammingStart(start);
  const { batch } = await (await accepted).json();
  await expect(site(page, "z2", 2)).toHaveAttribute("data-site-state", "running");
  await page.route("**/api/manager/programming/batches/*", route => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify({ ok: true, batch: { ...batch, start_id: "f".repeat(32) } }),
  }));
  await page.reload();
  await expect(page.getByRole("alert")).toContainText("Retained for read-only reconciliation; no resubmission");
  await expect(page.getByTestId("managed-readiness")).toContainText("START RECONCILIATION REQUIRED");
  expect(await page.evaluate(() => sessionStorage.getItem("plasma-managed-production-start-v1"))).toBe(batch.start_id);
  await expect(page.getByRole("button", { name: /START PROGRAMMING/ })).toBeDisabled();
  expect(counters.issued).toHaveLength(1);
  expect(counters.batches).toHaveLength(1);
  expect(counters.starts).toHaveLength(1);
});


test("concurrent Site lanes: every Site gets its own Manager run receipt and one evidence line", async ({ page }) => {
  // WP-07: with max_concurrent_jobs 2 the Manager runs both Sites at once and
  // the Batch carries only the most recently submitted run as current_run.
  const counters = await mockManager(page, { ppus: [{ ...Z2, enabledSites: [1, 2] }], concurrentLanes: true });
  const { job, start } = await prepare(page, [["z2", [1, 2]]]);
  await job.getByLabel("Site Retry Limit").fill("0");
  await confirmProgrammingStart(start);
  await finished(page);
  await expect(site(page, "z2", 1)).toHaveAttribute("data-site-state", "success");
  await expect(site(page, "z2", 2)).toHaveAttribute("data-site-state", "success");
  // D1: every Site's own Manager Run line and Site end, each exactly once.
  const log = factoryLog(page);
  await expect(log).toContainText(batchFinished("PASS SITES 2 PASS 2"));
  for (const siteId of [1, 2]) {
    await expect(log).toContainText(runResult("PASS", " JOB \\S+ SAFE_OFF VERIFIED", String(siteId)));
    await expect(log).toContainText(siteEnded(siteId, "PASS ATTEMPTS 1"));
  }
  const lines = await log.locator("span").allInnerTexts();
  for (const siteId of [1, 2]) {
    expect(lines.filter(line => runResult("PASS", "", String(siteId)).test(line))).toHaveLength(1);
  }
  // The Log shows the newest line first: the Manager writes BATCH.FINISHED
  // after every Site's Run and Site lines.
  const ordered = await log.innerText();
  expect(ordered.indexOf("BATCH.FINISHED")).toBeLessThan(ordered.indexOf("RUN.RESULT"));
  expect(ordered.indexOf("BATCH.FINISHED")).toBeLessThan(ordered.indexOf("SITE.ENDED"));
  expect(counters.batches).toHaveLength(1);
  expect(counters.jobs).toHaveLength(2);
});


for (const count of [1, 2, 8]) {
  test(`${count} concurrent Sites display 16s Batch wall-clock and retain it after reload`, async ({ page }) => {
    const sites = Array.from({ length: count }, (_, i) => i + 1);
    const counters = await mockManager(page, {
      ppus: [{ ...Z2, enabledSites: sites }], concurrentLanes: true,
      batchTiming: { startedAt: "2026-11-16T12:00:00+00:00", finishedAt: "2026-11-16T12:00:16+00:00" },
    });
    const { start } = await prepare(page, [["z2", sites]]);
    await confirmProgrammingStart(start);
    await finished(page);
    const time = page.locator('[data-kpi="batch-time"]');
    await expect(time).toContainText("00:00:16");
    await page.reload();
    await expect(time).toContainText("00:00:16");
    expect(counters.batches).toHaveLength(1);
    expect(counters.jobs).toHaveLength(count);
  });
}

test("running Manager Batch Time ticks without another submission and refresh resumes it", async ({ page }) => {
  const startedAt = new Date(Date.now() - 5000).toISOString();
  const counters = await mockManager(page, {
    script: () => ({ runningPolls: 1000 }),
    batchTiming: { startedAt, finishedAt: new Date().toISOString() },
  });
  const { start } = await prepare(page, [["z2", [2]]]);
  await confirmProgrammingStart(start);
  const time = page.locator('[data-kpi="batch-time"]');
  await expect(time).not.toContainText("UNKNOWN");
  await expect(page.getByRole("status", { name: "BATCH STATUS" })).toHaveText(/RUNNING/);
  const before = await time.innerText();
  await expect.poll(() => time.innerText()).not.toBe(before);
  await page.reload();
  await expect(page.getByRole("status", { name: "BATCH STATUS" })).toHaveText(/RUNNING/);
  await expect(time).not.toContainText("UNKNOWN");
  expect(counters.batches).toHaveLength(1);
  expect(counters.jobs).toHaveLength(1);
});


test("a lost Start reconciled after completion retains terminal Batch Time on reload", async ({ page }) => {
  const counters = await mockManager(page, { batchLost: true });
  const { start } = await prepare(page, [["z2", [2]]]);
  await confirmProgrammingStart(start);
  await expect(page.getByTestId("managed-readiness")).toContainText("START RECONCILIATION REQUIRED");
  await page.getByRole("button", { name: "RECONCILE MANAGER START" }).click();
  await finished(page);
  const time = page.locator('[data-kpi="batch-time"]');
  await expect(time).toContainText("00:00:16");
  await page.reload();
  await expect(time).toContainText("00:00:16");
  expect(counters.batches).toHaveLength(1);
  expect(counters.issued).toHaveLength(1);
  expect(counters.jobs).toHaveLength(1);
});

for (const reclassified of [false, true]) {
 test(reclassified ? "ISO-06: Continue rejects a PPU reclassified after the replacement mark" : "Manual Repeat: with two Sites waiting, START continues only the tile marked as replaced", async ({ page }) => {
  const ppus: MockPpu[] = [{ ...Z2, enabledSites: [1, 2], ppuClass: "physical" }];
  const counters = await mockManager(page, { ppus });
  const { job, start } = await prepare(page, [["z2", [1, 2]]]);
  await job.getByLabel("Repeat Count").fill("3");
  const continues: Array<Record<string, unknown>> = [];
  const waitingSites = new Set([1, 2]);
  let started: Record<string, unknown> = {};
  const unit = (siteId: number) => {
    const waiting = waitingSites.has(siteId);
    return {
      ppu_alias: "z2", site_id: siteId, status: waiting ? "AWAITING_CONTINUE" : "RUNNING",
      outcome: null, reason: null, failure_domain: null, attempts: [], progress: null,
      cycle: {
        planned: 3, index: 2, cycle_id: `${siteId}`.repeat(32), state: waiting ? "AWAITING_CONTINUE" : "ACTIVE",
        disposition: null, settled: 1, pass: 0, fail: 1, retry_attempts: 0, remaining: 2,
        continue_seq: 1, continued_seq: waiting ? 0 : 1, wait_reason: waiting ? "FAIL_REVIEW" : null,
        last: { cycle_index: 1, cycle_id: "a".repeat(32), outcome: "FAIL", reason: "JOB_NOT_SUCCESS",
          attempts: 1, receipt: null },
      },
    };
  };
  const view = () => ({
    schema: "plasma.manager.programming-batch.v2", batch_id: "9".repeat(32), start_id: started.start_id,
    ppu_class: "physical",
    targets: started.targets, icpn: started.icpn, operations: started.operations, source: "image",
    policy: { repeat: 3, replace_ic_before_next_cycle: true, retry_limit: 0, stop_policy: { kind: "never" } },
    state: "running", execution_status: "RUNNING", outcome: null, reason: null, failure_domain: null,
    stop_requested: false, units: [unit(1), unit(2)], attempts: [], current_run: null,
    counts: { pass: 0, fail: 0, blocked: 0, unknown: 0, sites: 2, attempts: 0 },
    cycles: { planned: 6, settled: 2, pass: 0, fail: 2, retry_attempts: 0, remaining: 4,
      awaiting_continue: waitingSites.size },
    auto_retry: "DISABLED", created_at: null, started_at: null, finished_at: null,
  });
  await page.route(/\/api\/manager\/programming\/batches$/, async route => {
    started = route.request().postDataJSON() as Record<string, unknown>;
    await route.fulfill({ status: 202, json: { ok: true, batch: view() } });
  });
  await page.route(/\/api\/manager\/programming\/batches\/[0-9a-f]{32}$/, async route => {
    await route.fulfill({ json: { ok: true, batch: view() } });
  });
  await page.route(/\/api\/manager\/programming\/batches\/[0-9a-f]{32}\/continue$/, async route => {
    const body = route.request().postDataJSON() as Record<string, unknown>;
    continues.push(body);
    waitingSites.delete(Number(body.site_id));
    await route.fulfill({ json: { ok: true, duplicate: false, batch: view() } });
  });
  await confirmProgrammingStart(start);
  await expect(job.getByRole("button", { name: /MARK THE REPLACED SITE/ })).toBeDisabled();
  // Rounds are settled Cycles (FAIL included); PASS and FAIL stay separate.
  await expect(summary(page)).toContainText(/PROCESSED IC\s*2/);
  await page.getByLabel(/SITE-01 IC replaced$/).check();
  const continueButton = job.getByRole("button", { name: /CONTINUE z2 SITE-01$/ });
  await expect(continueButton).toBeEnabled();
  if (reclassified) {
    ppus[0].ppuClass = "mock";
    await continueButton.click();
    await expect(page.getByRole("alert").filter({ hasText: "PPU class or enrollment changed; Continue refused. Nothing was submitted." })).toBeVisible();
    expect(continues).toEqual([]);
    expect(counters.issued).toHaveLength(1);
    expect(counters.jobs).toHaveLength(0);
    return;
  }
  await continueButton.click();
  await expect.poll(() => continues.length).toBe(1);
  expect(continues).toEqual([{ ppu_alias: "z2", site_id: 1, continue_seq: 1 }]);
  await expect(job.getByRole("button", { name: /MARK THE REPLACED SITE/ })).toBeDisabled();
  await page.waitForTimeout(1500);
  expect(continues).toHaveLength(1);
 });
}

// ---------------------------------------------------------------------------
// Repeat evidence logging: Run Outcome, Cycle Outcome, Site Lane and Batch
// Outcome are separate lifecycles. A Cycle's PASS run while its Site Lane is
// still open (RUNNING / AWAITING_CONTINUE) is a normal intermediate state,
// never an Evidence ERROR; a Receipt that fails `runVerdict` still is.
// Scripted Manager views at the Browser boundary - host-only, not hardware.
// ---------------------------------------------------------------------------

type Tamper = "identity";
type ScriptedAttempt = { cycle: number; attempt: number; outcome: "PASS" | "FAIL" | "OUTCOME_UNKNOWN" | null;
  tamper?: Tamper; retry?: boolean };
type ScriptedLane = { siteId: number; attempts: ScriptedAttempt[]; outcome: string | null;
  cycle: { index: number; state: "ACTIVE" | "AWAITING_CONTINUE" | "ENDED"; settled: number; pass: number; fail: number;
    continueSeq: number; continuedSeq: number; waitReason: string | null } };

const IMAGE_SHA = sha("1");
const runIdOf = (siteId: number, a: ScriptedAttempt) => `${siteId}${a.cycle}${a.attempt}`.padStart(32, "0");
const jobIdOf = (siteId: number, a: ScriptedAttempt) => `job-s${siteId}-c${a.cycle}-a${a.attempt}`;
const bindingOf = (siteId: number) => sha(String(siteId + 2));

async function repeatManager(page: Page, options: { repeat?: number; replaceIc?: boolean; sites?: number[] } = {}) {
  const repeat = options.repeat ?? 10;
  const sites = options.sites ?? [1, 2];
  const { managerLog } = await mockManager(page, { ppus: [{ ...Z2, enabledSites: sites }] });
  const batchId = "7".repeat(32);
  // The lines the Manager writes for these transitions (UEL-01 D1).
  const severity = (value: string | null) => value === "OUTCOME_UNKNOWN" ? "ERROR" : value === "FAIL" ? "WARN" : "INFO";
  const where = (siteId: number) => `BATCH ${batchId} PPU z2 SITE ${siteId}`;
  const lanes: ScriptedLane[] = sites.map(siteId => ({ siteId, attempts: [{ cycle: 1, attempt: 1, outcome: null }], outcome: null,
    cycle: { index: 1, state: "ACTIVE", settled: 0, pass: 0, fail: 0, continueSeq: 0, continuedSeq: 0, waitReason: null } }));
  const history: Array<Record<string, unknown>> = [];
  const continues: Array<Record<string, unknown>> = [];
  const runReads: string[] = [];
  let started: Record<string, unknown> = {};
  let outcome: string | null = null;

  const run = (lane: ScriptedLane, a: ScriptedAttempt) => {
    const operations = started.operations as string[];
    const binding = bindingOf(lane.siteId);
    return {
      schema: "plasma.manager.bundle-programming-run.v1", run_id: runIdOf(lane.siteId, a), ppu_alias: "z2", site_id: lane.siteId,
      state: a.outcome ? "finished" : "running", outcome: a.outcome,
      reason: a.outcome === "PASS" || a.outcome == null ? null : a.outcome === "FAIL" ? "JOB_NOT_SUCCESS" : "JOB_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT",
      created_at: "t", updated_at: "t", steps: [{ step: "PREFLIGHT", result: "PASS", at: "t" }], activation: {},
      job: { job_id: jobIdOf(lane.siteId, a), state: a.outcome ? "finished" : "running", stage: "programming",
        progress_percent: a.outcome ? 100 : 40, attempt: 1 },
      receipt: a.outcome !== "PASS" && a.outcome !== "FAIL" ? null : {
        schema: "plasma.manager.programming-receipt.v3", job_id: jobIdOf(lane.siteId, a), job_state: "success",
        operation: "programming", operations, observed_operations: operations, site_id: lane.siteId, target: "STM32F103C8T6",
        range: { address: 134217728, length: 4096 }, expected_image_sha256: IMAGE_SHA, expected_image_size: 4096,
        readback_sha256: IMAGE_SHA, bytes_verified: 4096,
        expected_resource_set_sha256: RESOURCE_SHA, observed_resource_set_sha256: RESOURCE_SHA,
        expected_job_binding_sha256: binding, observed_job_binding_sha256: binding,
        resource_reuse: true, safe_off: true, safe_off_state: "VERIFIED",
        flash_result: a.outcome, elapsed_ms: 7000,
      },
      job_submission_count: 1, auto_retry: "DISABLED", acknowledged: false,
    };
  };
  const attemptOf = (lane: ScriptedLane, a: ScriptedAttempt) => ({
    attempt: a.attempt, cycle_index: a.cycle,
    job_key: { batch_id: batchId, ppu_alias: "z2", site_id: a.tamper === "identity" ? 99 : lane.siteId, cycle: a.cycle, attempt: a.attempt },
    plan_id: `plan-${runIdOf(lane.siteId, a)}`, run_id: runIdOf(lane.siteId, a), job_id: jobIdOf(lane.siteId, a),
    job_binding_sha256: bindingOf(lane.siteId), state: a.outcome ? "finished" : "running", outcome: a.outcome,
    reason: a.outcome === "FAIL" ? "JOB_NOT_SUCCESS" : null, safe_off: a.outcome === "OUTCOME_UNKNOWN" ? null : a.outcome ? true : null,
    safe_off_state: a.outcome && a.outcome !== "OUTCOME_UNKNOWN" ? "VERIFIED" : null,
    retry: a.retry ? { eligible: true, reason: "DEFINITE_FAIL_SAFE_OFF_VERIFIED", decision: "RETRY" } : null,
  });
  const view = () => {
    const units = lanes.map(lane => {
      const current = lane.attempts.filter(a => a.cycle === lane.cycle.index || lane.cycle.state !== "ACTIVE");
      return {
        ppu_alias: "z2", site_id: lane.siteId, status: lane.outcome ? "COMPLETED" : lane.cycle.state === "AWAITING_CONTINUE" ? "AWAITING_CONTINUE" : "RUNNING",
        outcome: lane.outcome, reason: lane.outcome && lane.outcome !== "PASS" ? "JOB_NOT_SUCCESS" : null, failure_domain: null,
        attempts: current.slice(current.findIndex(a => a.cycle === current[current.length - 1].cycle)).map(a => attemptOf(lane, a)),
        progress: null,
        cycle: { planned: repeat, index: lane.cycle.index, cycle_id: `${lane.siteId}${lane.cycle.index}`.padStart(32, "0"),
          state: lane.cycle.state, disposition: lane.outcome, settled: lane.cycle.settled, pass: lane.cycle.pass, fail: lane.cycle.fail,
          retry_attempts: lane.attempts.filter(a => a.attempt > 1).length, attempts: lane.attempts.length,
          remaining: repeat - lane.cycle.settled, continue_seq: lane.cycle.continueSeq, continued_seq: lane.cycle.continuedSeq,
          wait_reason: lane.cycle.waitReason, last: null },
      };
    });
    const first = lanes[0];
    const settled = lanes.reduce((total, lane) => total + lane.cycle.settled, 0);
    return {
      schema: "plasma.manager.programming-batch.v2", batch_id: batchId, start_id: started.start_id,
      ppu_class: "physical",
      targets: started.targets, icpn: started.icpn, operations: started.operations, source: "image",
      policy: { repeat, replace_ic_before_next_cycle: options.replaceIc ?? true, retry_limit: 3, stop_policy: { kind: "never" } },
      state: outcome ? "finished" : "running", execution_status: outcome ? "COMPLETED" : "RUNNING", outcome, reason: null,
      failure_domain: null, stop_requested: false, units, attempts: units.flatMap(unit => unit.attempts),
      current_run: run(first, first.attempts[first.attempts.length - 1]),
      counts: { pass: lanes.filter(lane => lane.outcome === "PASS").length, fail: lanes.filter(lane => lane.outcome === "FAIL").length,
        blocked: 0, unknown: 0, sites: lanes.length, attempts: lanes.reduce((total, lane) => total + lane.attempts.length, 0) },
      cycles: { planned: repeat * lanes.length, settled, pass: lanes.reduce((t, l) => t + l.cycle.pass, 0),
        fail: lanes.reduce((t, l) => t + l.cycle.fail, 0), retry_attempts: 0, remaining: repeat * lanes.length - settled,
        attempts: lanes.reduce((total, lane) => total + lane.attempts.length, 0),
        awaiting_continue: lanes.filter(lane => lane.cycle.state === "AWAITING_CONTINUE").length },
      auto_retry: "DISABLED", created_at: null, started_at: "2026-11-23T00:00:00+00:00", finished_at: outcome ? "2026-11-23T00:01:00+00:00" : null,
    };
  };
  await page.route(/\/api\/manager\/programming\/batches$/, async route => {
    started = route.request().postDataJSON() as Record<string, unknown>;
    await route.fulfill({ status: 202, json: { ok: true, batch: view() } });
  });
  await page.route(/\/api\/manager\/programming\/batches\/[0-9a-f]{32}$/, route => route.fulfill({ json: { ok: true, batch: view() } }));
  await page.route(/\/api\/manager\/programming\/batches\/[0-9a-f]{32}\/continue$/, async route => {
    const body = route.request().postDataJSON() as Record<string, unknown>;
    continues.push(body);
    await route.fulfill({ json: { ok: true, duplicate: false, batch: view() } });
  });
  await page.route(/\/api\/manager\/programming\/batches\/[0-9a-f]{32}\/cycles\?/, async route => {
    const url = new URL(route.request().url());
    const offset = Number(url.searchParams.get("offset"));
    const records = history.slice(offset);
    await route.fulfill({ json: { ok: true, batch_id: batchId, total: history.length, offset, next_offset: offset + records.length, records } });
  });
  // A Site's run read by run_id: only runs the scripted lanes hold.
  await page.route(/\/bootstrap\/programming\/runs\/[0-9a-f]{32}$/, async route => {
    const runId = new URL(route.request().url()).pathname.split("/").pop()!;
    runReads.push(runId);
    for (const lane of lanes) {
      const found = lane.attempts.find(a => runIdOf(lane.siteId, a) === runId);
      if (found) return route.fulfill({ json: { ok: true, run: run(lane, found) } });
    }
    await route.fulfill({ status: 404, json: { ok: false, error: { code: "programming_run_not_found", message: "no such run" } } });
  });

  const lane = (siteId: number) => lanes.find(item => item.siteId === siteId)!;
  /** The Manager settles a Cycle of one Site and appends its History record. */
  const settle = (siteId: number, next: "AWAITING_CONTINUE" | "ACTIVE" | "ENDED") => {
    const item = lane(siteId);
    const cycleAttempts = item.attempts.filter(a => a.cycle === item.cycle.index);
    const last = cycleAttempts[cycleAttempts.length - 1];
    const passed = last.outcome === "PASS";
    item.cycle.settled += 1;
    if (passed) item.cycle.pass += 1; else item.cycle.fail += 1;
    const retries = cycleAttempts.length - 1;
    managerLog(severity(last.outcome), "PPU", "CYCLE.SETTLED", `${where(siteId)} CYCLE ${item.cycle.index} ${last.outcome}`
      + (retries ? ` ${retries} retry` : "") + (passed ? "" : " JOB_NOT_SUCCESS"), { batch_id: batchId, site_id: siteId });
    history.push({ seq: history.length, type: "cycle", batch_id: batchId, ppu_alias: "z2", site_id: siteId,
      cycle_index: item.cycle.index, outcome: last.outcome, reason: passed ? null : "JOB_NOT_SUCCESS",
      attempts: cycleAttempts.map(a => ({ ...attemptOf(item, a) })),
      receipt: { run_id: runIdOf(siteId, last), job_id: jobIdOf(siteId, last), job_state: "success", safe_off: true,
        safe_off_state: "VERIFIED", job_binding_confirmed: true, readback_sha256: IMAGE_SHA, job_binding_sha256: bindingOf(siteId) } });
    if (next === "AWAITING_CONTINUE") {
      item.cycle.state = "AWAITING_CONTINUE";
      item.cycle.continueSeq += 1;
      item.cycle.waitReason = passed ? "REPLACE_IC" : "FAIL_REVIEW";
      managerLog("INFO", "PPU", "CYCLE.AWAIT", `${where(siteId)} AWAITING CONTINUE ${item.cycle.continueSeq} ${item.cycle.waitReason}`,
        { batch_id: batchId, site_id: siteId });
    } else if (next === "ACTIVE") {
      item.cycle.index += 1;
      item.attempts.push({ cycle: item.cycle.index, attempt: 1, outcome: null });
    } else {
      item.cycle.state = "ENDED";
      item.outcome = passed ? "PASS" : "FAIL";
      managerLog(severity(item.outcome), "PPU", "SITE.ENDED", `${where(siteId)} ${item.outcome}`
        + ` CYCLES PASS ${item.cycle.pass} FAIL ${item.cycle.fail} SETTLED ${item.cycle.settled}/${repeat} ATTEMPTS ${item.attempts.length}`,
      { batch_id: batchId, site_id: siteId });
    }
  };
  /** Operator Continue reached the Manager: the next Cycle starts on that Site only. */
  const resume = (siteId: number) => {
    const item = lane(siteId);
    history.push({ seq: history.length, type: "continue", batch_id: batchId, ppu_alias: "z2", site_id: siteId,
      continue_seq: item.cycle.continueSeq, after_cycle_index: item.cycle.index, wait_reason: item.cycle.waitReason });
    item.cycle.continuedSeq = item.cycle.continueSeq;
    managerLog("INFO", "PPU", "BATCH.CONTINUE", `${where(siteId)} CONTINUE ${item.cycle.continueSeq} by operator`,
      { batch_id: batchId, site_id: siteId });
    item.cycle.state = "ACTIVE";
    item.cycle.waitReason = null;
    item.cycle.index += 1;
    item.attempts.push({ cycle: item.cycle.index, attempt: 1, outcome: null });
  };
  const finishAttempt = (siteId: number, result: "PASS" | "FAIL" | "OUTCOME_UNKNOWN", tamper?: Tamper) => {
    const item = lane(siteId);
    const attempt = item.attempts[item.attempts.length - 1];
    Object.assign(attempt, { outcome: result, tamper });
    managerLog(severity(result), "PPU", "RUN.RESULT", `RUN ${runIdOf(siteId, attempt)} PPU z2 SITE ${siteId} ${result}`
      + (result === "FAIL" ? " JOB_NOT_SUCCESS" : result === "OUTCOME_UNKNOWN" ? " JOB_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT" : "")
      + ` JOB ${jobIdOf(siteId, attempt)}` + (result === "OUTCOME_UNKNOWN" ? "" : " SAFE_OFF VERIFIED"), { run_id: runIdOf(siteId, attempt) });
  };
  const retry = (siteId: number) => {
    const item = lane(siteId);
    const last = item.attempts[item.attempts.length - 1];
    last.retry = true;
    item.attempts.push({ cycle: last.cycle, attempt: last.attempt + 1, outcome: null });
  };
  return { lane, settle, resume, finishAttempt, retry, continues, runReads,
    end: (value: string) => {
      outcome = value;
      managerLog(severity(value), "DAT", "BATCH.FINISHED", `BATCH ${batchId} ${value} SITES ${lanes.length}`
        + ` ${value} ${lanes.filter(item => item.outcome === value).length}`, { batch_id: batchId });
    } };
}

async function startRepeat(page: Page, repeat = "10", replaceIc = true) {
  const { job, start } = await prepare(page, [["z2", [1, 2]]]);
  await job.getByLabel("Repeat Count").fill(repeat);
  await job.getByLabel("Site Retry Limit").fill("3");
  if (!replaceIc) await job.getByLabel("Replace IC before next Cycle").uncheck();
  await confirmProgrammingStart(start);
  await expect(page.getByRole("status", { name: "BATCH STATUS" })).toHaveText(/RUNNING|WAITING/);
  return job;
}

const logLines = async (page: Page, pattern: RegExp) =>
  (await factoryLog(page).locator("span").allInnerTexts()).filter(line => pattern.test(line));
const errorLines = (page: Page) => factoryLog(page).locator('span[data-level="error"]').allInnerTexts();
/** Let the 250 ms poll run several times over an unchanged Manager view. */
const settlePolls = (page: Page) => page.waitForTimeout(1500);

// D1: the Factory Log shows the Manager's own Cycle lines (CYCLE.SETTLED,
// CYCLE.AWAIT, BATCH.CONTINUE, SITE.ENDED, BATCH.FINISHED); the Browser composes none.
const cycleSettled = (siteId: number, rest: string) =>
  new RegExp(`CYCLE\\.SETTLED BATCH [0-9a-f]{32} PPU z2 SITE ${siteId} ${rest}`);
const cycleAwait = (siteId: number, rest: string) =>
  new RegExp(`CYCLE\\.AWAIT BATCH [0-9a-f]{32} PPU z2 SITE ${siteId} AWAITING CONTINUE ${rest}`);

test("Repeat 10: Cycle 1 PASS while each Site Lane is open is not an ERROR; each wait is logged once", async ({ page }) => {
  const manager = await repeatManager(page);
  await startRepeat(page);
  manager.finishAttempt(1, "PASS");
  manager.finishAttempt(2, "PASS");
  // Site 1: Cycle 1 settled, its Lane still RUNNING (before the wait); Site 2: waiting for a replaced IC.
  manager.settle(2, "AWAITING_CONTINUE");
  await expect(factoryLog(page)).toContainText(cycleSettled(2, "CYCLE 1 PASS"));
  await expect(factoryLog(page)).toContainText(cycleAwait(2, "1 REPLACE_IC"));
  manager.settle(1, "AWAITING_CONTINUE");
  await expect(factoryLog(page)).toContainText(cycleSettled(1, "CYCLE 1 PASS"));
  await expect(factoryLog(page)).toContainText(cycleAwait(1, "1 REPLACE_IC"));
  await settlePolls(page);
  expect(await errorLines(page)).toEqual([]);
  // Same polling events never repeat a line.
  expect(await logLines(page, /CYCLE\.SETTLED .* CYCLE 1 /)).toHaveLength(2);
  expect(await logLines(page, /CYCLE\.AWAIT/)).toHaveLength(2);
  // Each Site is continued on its own; the other keeps waiting.
  await page.getByLabel(/SITE-02 IC replaced$/).check();
  await page.getByRole("button", { name: /CONTINUE z2 SITE-02$/ }).click();
  await expect.poll(() => manager.continues.length).toBe(1);
  expect(manager.continues[0]).toMatchObject({ ppu_alias: "z2", site_id: 2, continue_seq: 1 });
  manager.resume(2);
  manager.finishAttempt(2, "PASS");
  manager.settle(2, "AWAITING_CONTINUE");
  await expect(factoryLog(page)).toContainText(cycleSettled(2, "CYCLE 2 PASS"));
  await expect(factoryLog(page)).toContainText(/BATCH\.CONTINUE BATCH [0-9a-f]{32} PPU z2 SITE 2 CONTINUE 1/);
  expect(await logLines(page, /CYCLE\.AWAIT .* SITE 1 /)).toHaveLength(1);
  expect(await logLines(page, /CYCLE\.AWAIT .* SITE 2 AWAITING CONTINUE 2 /)).toHaveLength(1);
  expect(manager.continues).toHaveLength(1);
  // After a reload, Live starts at the Manager's high-water mark: nothing
  // already logged is shown again (History is the explicit view), no ERROR.
  await page.reload();
  await expect(factoryLog(page)).toBeVisible();
  await settlePolls(page);
  expect(await errorLines(page)).toEqual([]);
  expect(await logLines(page, /CYCLE\.SETTLED/)).toHaveLength(0);
});

test("Repeat same-IC Debug: PASS Cycles continue without a Continue", async ({ page }) => {
  const manager = await repeatManager(page, { repeat: 3, replaceIc: false });
  await startRepeat(page, "3", false);
  manager.finishAttempt(1, "PASS");
  manager.settle(1, "ACTIVE");
  manager.finishAttempt(2, "PASS");
  manager.settle(2, "ACTIVE");
  await expect(factoryLog(page)).toContainText(cycleSettled(2, "CYCLE 1 PASS"));
  // Cycle 2 restarts at attempt 1: its run is a different record.
  manager.finishAttempt(2, "PASS");
  await settlePolls(page);
  expect(manager.continues).toEqual([]);
  await expect.poll(async () => (await logLines(page, /RUN\.RESULT .* SITE 2 PASS/)).length).toBe(2);
  expect((await errorLines(page)).filter(line => line.includes("SITE 1"))).toEqual([]);
  await expect(factoryLog(page)).not.toContainText("CYCLE.AWAIT");
});

test("Repeat with Retry: a FAIL attempt then a legal Retry PASS keeps both in the Log", async ({ page }) => {
  const manager = await repeatManager(page);
  await startRepeat(page);
  manager.finishAttempt(1, "FAIL");
  await expect(factoryLog(page)).toContainText(runResult("FAIL", " JOB_NOT_SUCCESS", "1"));
  manager.retry(1);
  manager.finishAttempt(1, "PASS");
  manager.settle(1, "AWAITING_CONTINUE");
  await expect(factoryLog(page)).toContainText(cycleSettled(1, "CYCLE 1 PASS 1 retry"));
  await expect(factoryLog(page)).toContainText(runResult("PASS", "", "1"));
  await settlePolls(page);
  expect(await logLines(page, /RUN\.RESULT .* FAIL JOB_NOT_SUCCESS/)).toHaveLength(1);
});

test("Repeat: OUTCOME_UNKNOWN on an open Lane is reported, never PASS, and nothing is resubmitted", async ({ page }) => {
  const manager = await repeatManager(page);
  await startRepeat(page);
  manager.finishAttempt(2, "OUTCOME_UNKNOWN");
  await expect(factoryLog(page)).toContainText(runResult("OUTCOME_UNKNOWN", "", "2"));
  await settlePolls(page);
  expect(await logLines(page, /SITE 2 PASS|CYCLE\.SETTLED .* SITE 2 /)).toEqual([]);
  expect(await logLines(page, /RUN\.RESULT .* OUTCOME_UNKNOWN/)).toHaveLength(1);
  expect(manager.continues).toEqual([]);
});

test("Repeat ends: the final Site and Batch outcomes are logged once", async ({ page }) => {
  const manager = await repeatManager(page, { repeat: 2, replaceIc: false });
  await startRepeat(page, "2", false);
  for (const siteId of [1, 2]) {
    manager.finishAttempt(siteId, "PASS");
    manager.settle(siteId, "ACTIVE");
    manager.finishAttempt(siteId, "PASS");
    manager.settle(siteId, "ENDED");
  }
  manager.end("PASS");
  await finished(page);
  await expect(factoryLog(page)).toContainText(batchFinished("PASS SITES 2 PASS 2"));
  expect(await logLines(page, /SITE\.ENDED .* PASS CYCLES PASS 2 FAIL 0 SETTLED 2\/2/)).toHaveLength(2);
  expect(await logLines(page, /CYCLE\.SETTLED/)).toHaveLength(4);
  expect(await errorLines(page)).toEqual([]);
});


test("PMode START cancellation and operation-view settings preserve equipment selection and summary", async ({ page }) => {
  const counters = await mockManager(page, { ppus: [Z2, LINE2] });
  const { job, start } = await prepare(page, [["z2", [2]], ["line2", [2]]]);
  const before = writes(counters).length;
  await start.click();
  const dialog = page.getByRole("dialog", { name: "Confirm START Programming" });
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("app.bin");
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(dialog).toBeHidden();
  expect(counters.issued).toHaveLength(0);
  expect(counters.batches).toHaveLength(0);
  expect(writes(counters)).toHaveLength(before);
  const toggle = page.locator(".programmingOperationViewToggle");
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-pressed", "true");
  await expect(job.getByLabel("Repeat Count")).toBeHidden();
  await expect(summary(page)).toBeVisible();
  await expect(site(page, "z2", 2)).toBeVisible();
  await expect(site(page, "line2", 2)).toBeVisible();
  await expect(start).toBeEnabled();
  await expandProgrammingSettings(page);
  await expect(job.getByLabel("Repeat Count")).toHaveValue("1");
  await confirmProgrammingStart(start);
  await finished(page);
  expect(counters.batches).toHaveLength(1);
  await expect(summary(page)).toContainText("100.0%");
});


// Moved from PPU -> Platform -> Bundle Programming when that second entry was removed.
for (const [safeOff, label] of [[true, "VERIFIED"], [false, "NOT VERIFIED"]] as const) {
  test(`the shared receipt shows full identities, verified bytes and SAFE_OFF ${label}`, async ({ page }) => {
    await mockManager(page, { ppus: [Z2], script: () => safeOff ? {}
      : { outcome: "FAIL", reason: "SAFE_OFF_NOT_VERIFIED", safeOff } });
    const { start } = await prepare(page, [["z2", [2]]]);
    await confirmProgrammingStart(start);
    await finished(page);
    await page.getByRole("button", { name: "View receipt", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "View receipt" });
    await dialog.getByRole("combobox").selectOption("0");
    await expect(dialog.getByTestId("receipt-safe-off")).toHaveText(label);
    await expect(dialog.getByTestId("receipt-readback")).toHaveText(createHash("sha256").update(FIRMWARE).digest("hex"));
    await expect(dialog.getByTestId("receipt-bytes")).toHaveText(`${FIRMWARE.length} / ${FIRMWARE.length}`);
    await expect(dialog.getByTestId("receipt-resource-sha")).toHaveText(RESOURCE_SHA);
    await expect(dialog.getByTestId("receipt-binding-sha")).toHaveText(/^\S{64}$/); // never truncated
  });
}

test("completed PMode receipt is tied to the selected Site and lookup performs no writes", async ({ page }) => {
  const counters = await mockManager(page, { ppus: [Z2, LINE2] });
  const { start } = await prepare(page, [["z2", [2]], ["line2", [2]]]);
  await confirmProgrammingStart(start);
  await finished(page);
  const before = writes(counters).length;
  await page.getByRole("button", { name: "View receipt", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "View receipt" });
  await expect(dialog).toBeVisible();
  const selector = dialog.getByRole("combobox");
  await expect(selector.locator("option")).toHaveCount(3);
  await selector.selectOption("0");
  await expect(dialog.getByTestId("run-outcome")).toHaveText("PASS");
  await expect(dialog.getByTestId("run-policy")).toContainText("PPU z2 · Site 2");
  await expect(dialog.getByTestId("receipt-job")).not.toHaveText("—");
  await selector.selectOption("1");
  await expect(dialog.getByTestId("run-policy")).toContainText("PPU line2 · Site 2");
  await expect(dialog.getByTestId("run-outcome")).toHaveText("PASS");
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(dialog).toBeHidden();
  expect(writes(counters)).toHaveLength(before);
  expect(counters.batches).toHaveLength(1);
  await expect(summary(page)).toContainText("100.0%");
});

test("completed PMode receipts survive archived Attempts and pruned Run details without writes", async ({ page }) => {
  const options: Parameters<typeof mockManager>[1] = { ppus: [Z2, LINE2] };
  const counters = await mockManager(page, options);
  const { start } = await prepare(page, [["z2", [2]], ["line2", [2]]]);
  await confirmProgrammingStart(start);
  await finished(page);
  options.archiveCompletedReceipts = true;
  options.prunedReceiptAliases = ["line2"];
  const before = writes(counters).length;
  await page.getByRole("button", { name: "View receipt", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "View receipt" });
  const selector = dialog.getByRole("combobox");
  await expect(selector.locator("option")).toHaveCount(3);
  await expect(selector.locator("option").nth(1)).toBeEnabled();
  await expect(selector.locator("option").nth(2)).toBeEnabled();
  await selector.selectOption("0");
  await expect(dialog.getByTestId("run-outcome")).toHaveText("PASS");
  await expect(dialog.getByTestId("run-policy")).toContainText("PPU z2 · Site 2");
  await selector.selectOption("1");
  const archive = dialog.getByTestId("archived-receipt");
  await expect(archive).toContainText("Detailed Run no longer retained");
  await expect(archive).toContainText("job-line2-site2-");
  await expect(archive.getByTestId("archived-readback")).toHaveText(createHash("sha256").update(FIRMWARE).digest("hex"));
  await expect(dialog.getByTestId("run-outcome")).toHaveCount(0);
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  expect(writes(counters)).toHaveLength(before);
  await expect(summary(page)).toContainText("100.0%");
});

test("PMode receipt rejects mismatched Job identities for active and archived Attempt evidence", async ({ page }) => {
  const options: Parameters<typeof mockManager>[1] = { ppus: [Z2, LINE2] };
  const counters = await mockManager(page, options);
  const { start } = await prepare(page, [["z2", [2]], ["line2", [2]]]);
  await confirmProgrammingStart(start);
  await finished(page);
  const before = writes(counters).length;
  const open = page.getByRole("button", { name: "View receipt", exact: true });
  const dialog = page.getByRole("dialog", { name: "View receipt" });
  for (const archived of [false, true]) {
    options.archiveCompletedReceipts = archived;
    await open.click();
    const selector = dialog.getByRole("combobox");
    await expect(selector.locator("option")).toHaveCount(3);
    for (const kind of ["job-id", "receipt-job-id"] as const) {
      options.receiptReadFault = { alias: "z2", kind };
      await selector.selectOption("0");
      await expect(dialog.getByRole("status")).toHaveText("Receipt identity mismatch; inconsistent Run / Job evidence rejected.");
      await expect(dialog.getByTestId("run-outcome")).toHaveCount(0);
      await expect(dialog.getByTestId("receipt-job")).toHaveCount(0);
      await expect(dialog.getByTestId("archived-receipt")).toHaveCount(0);
      await selector.selectOption("");
    }
    options.receiptReadFault = undefined;
    await selector.selectOption("0");
    await expect(dialog.getByTestId("receipt-job")).toContainText("job-z2-site2-");
    await expect(dialog.getByTestId("run-outcome")).toHaveText("PASS");
    await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(dialog).toBeHidden();
  }
  expect(writes(counters)).toHaveLength(before);
  expect(counters.batches).toHaveLength(1);
  await expect(summary(page)).toContainText("100.0%");
});

test("PMode receipt distinguishes access and service errors from missing retained detail", async ({ page }) => {
  const options: Parameters<typeof mockManager>[1] = { ppus: [Z2, LINE2] };
  const counters = await mockManager(page, options);
  const { start } = await prepare(page, [["z2", [2]], ["line2", [2]]]);
  await confirmProgrammingStart(start);
  await finished(page);
  const before = writes(counters).length;
  const open = page.getByRole("button", { name: "View receipt", exact: true });
  const dialog = page.getByRole("dialog", { name: "View receipt" });
  const denied = "Receipt access denied; check permissions.";
  const failed = "Receipt query failed; check connection or Manager service and retry.";
  for (const [status, message] of [[403, denied], [500, failed]] as const) {
    options.receiptBatchReadStatus = status;
    await open.click();
    await expect(dialog.getByRole("status")).toHaveText(message);
    await expect(dialog.getByRole("combobox")).toHaveCount(0);
    await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(dialog).toBeHidden();
  }
  options.receiptBatchReadStatus = undefined;
  // Even when a valid historical summary exists, do not treat transport or
  // authorization failure as an authoritative Run-not-found response.
  options.archiveCompletedReceipts = true;
  await open.click();
  const selector = dialog.getByRole("combobox");
  await expect(selector.locator("option")).toHaveCount(3);
  for (const [kind, message] of [["403", denied], ["500", failed], ["network", failed]] as const) {
    options.receiptReadFault = { alias: "z2", kind };
    await selector.selectOption("0");
    await expect(dialog.getByRole("status")).toHaveText(message);
    await expect(dialog.getByTestId("run-outcome")).toHaveCount(0);
    await expect(dialog.getByTestId("archived-receipt")).toHaveCount(0);
    await selector.selectOption("");
  }
  options.receiptReadFault = undefined;
  await selector.selectOption("0");
  await expect(dialog.getByTestId("receipt-job")).toContainText("job-z2-site2-");
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  expect(writes(counters)).toHaveLength(before);
  expect(counters.batches).toHaveLength(1);
  await expect(summary(page)).toContainText("100.0%");
});

test("PMode START confirmation fails closed when a selected PPU becomes unavailable", async ({ page }) => {
  const ppu: MockPpu = { ...Z2 };
  const counters = await mockManager(page, { ppus: [ppu] });
  const { start } = await prepare(page, [["z2", [2]]]);
  await start.click();
  const confirm = page.getByTestId("confirm-programming-start");
  await expect(confirm).toBeEnabled();
  ppu.busySites = [2];
  await expect(confirm).toBeDisabled({ timeout: 20_000 });
  await expect(page.getByRole("dialog", { name: "Confirm START Programming" })).toContainText("Settings or readiness changed");
  await page.getByRole("dialog").getByRole("button", { name: "Cancel", exact: true }).click();
  expect(counters.issued).toHaveLength(0);
  expect(counters.batches).toHaveLength(0);
});

test("PMode names every PPU with little or no storage, blocks nothing itself, and follows the next observation", async ({ page }, testInfo) => {
  const ppus: MockPpu[] = [{ ...Z2, storageState: "OK" }, { ...LINE2 }];
  await mockManager(page, { ppus });
  const factory = await openFactory(page);
  await expect(factory.locator("[data-storage-state]")).toHaveCount(0);
  ppus[0].storageState = "FULL";
  ppus[1].storageState = "LOW";
  await expect(factory.locator('[data-storage-state="FULL"]')).toContainText(ppus[0].ppuId!, { timeout: 15_000 });
  await expect(factory.locator('[data-storage-state="FULL"]')).toHaveAttribute("role", "alert");
  await expect(factory.locator('[data-storage-state="LOW"]')).toContainText("line2-01");
  await testInfo.attach("pmode-storage", { body: await page.screenshot({ fullPage: true }), contentType: "image/png" });
  await expect(page.getByLabel("Production Set lab z2 SITE-02")).toBeEnabled();
  ppus[0].storageState = "OK";
  ppus[1].storageState = undefined;
  await expect(factory.locator("[data-storage-state]")).toHaveCount(0, { timeout: 15_000 });
});
