import { confirmProgrammingStart } from "./programming-job-test-helpers";
import { createHash } from "node:crypto";
import { expect, test, type Page } from "@playwright/test";
import {
  batchRuns,
  enableControllerLiveUpdates,
  imagePattern,
  managed,
  BATCHES_PATH,
  managerBatch,
  observeManagedTraffic,
  settledManagerBatch,
  type Operation,
} from "./mock-cd-managed-helpers";
import {
  expandProgrammingSettings,
  expectProgrammingJobContract,
  programmingJob,
  programmingJobAction,
  programmingJobOperation,
  programmingJobStatusValue,
} from "./programming-job-test-helpers";

// U10 PMode on the real Mock CD stack: ONE Manager Batch over two Mock PPUs
// (ppu-a + ppu-b). Console → BFF → Manager ProgrammingBatchCoordinator → each
// PPU's real Bootstrap / Reservation / Job Binding → Mock PPU Runtime.
//
// Serial: an Image-less (Erase-only) Batch never activates a Resource Set, so
// the shared-Image test runs first and makes both PPUs' Resource Sets Active.
test.describe.configure({ mode: "serial" });

const ppus = [managed.ppuA, managed.ppuB];
const sharedImage = imagePattern(4096, 0, 0xa5);
const sharedImageSha = createHash("sha256").update(sharedImage).digest("hex");

function ppuCard(page: Page, alias: string) {
  return page.locator(`[data-production-ppu="${alias}"]`);
}

function siteCard(page: Page, alias: string, siteId = 1) {
  return ppuCard(page, alias).locator(`[data-production-site="${siteId}"]`);
}

function fpsCheckbox(page: Page, alias: string, siteId = 1) {
  return page.getByRole("checkbox", {
    name: `Production Set ${managed.facilityId} ${alias} SITE-${String(siteId).padStart(2, "0")}`,
  });
}

async function openTwoPpuProductionSet(page: Page, operations: Operation[]) {
  await page.goto("/fleet/mock");
  await expect(page.getByRole("heading", { name: "PMODE · FACTORY CONSOLE" })).toBeVisible();
  await expect(page.locator('main[data-programming-backend="manager"]')).toBeVisible();
  await expect(page.locator(".productionTreeFacility").first()).toBeVisible({ timeout: 30_000 });
  await page.evaluate(() => document.querySelectorAll("details").forEach(item => { item.open = true; }));
  await expect(page.locator(".productionTreePpu")).toHaveCount(2);

  await expect(page.locator(".productionTreePpu").filter({ hasText: managed.ppuA })).toContainText(`${managed.ppuASites}/${managed.ppuASites} Sites`);
  await expect(page.locator(".productionTreePpu").filter({ hasText: managed.ppuB })).toContainText(`${managed.ppuBSites}/${managed.ppuBSites} Sites`);
  await page.getByRole("button", { name: "Clear All", exact: true }).click();

  for (const alias of ppus) {
    await expect(fpsCheckbox(page, alias)).toBeVisible();
    await fpsCheckbox(page, alias).check();
  }
  await page.getByRole("button", { name: "SET PRODUCTION SITES", exact: true }).click();
  for (const alias of ppus) await expect(ppuCard(page, alias)).toBeVisible();
  await expect(page.locator('[data-kpi="production-sites"] b')).toHaveText("2");

  const job = programmingJob(page, "production");
  await job.getByLabel("Target IC").fill(managed.icpn);
  await page.getByRole("option", { name: new RegExp(`^${managed.icpn}(?:\\s|$)`) }).first().click();
  // The Route of the chosen IC supplies the E / P / V operations.
  await expectProgrammingJobContract(job);
  for (const name of ["erase", "program", "verify"] as const) {
    const box = programmingJobOperation(job, name);
    if (operations.includes(name)) await box.check();
    else await box.uncheck();
  }
  if (operations.includes("program") || operations.includes("verify")) {
    await page.getByLabel("Production Programming Image file").setInputFiles({
      name: "production-shared-asset.bin",
      mimeType: "application/octet-stream",
      buffer: sharedImage,
    });
  }
  return job;
}

test.beforeEach(async ({ page }) => {
  // These workflow tests assert English UI copy; locale is explicit, not an implicit default.
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
});

test("real Production Mock shares one Programming Image across two PPUs for Erase Program Verify in ONE Manager Batch", async ({ page, request }) => {
  const traffic = observeManagedTraffic(page);
  await enableControllerLiveUpdates(page);
  const job = await openTwoPpuProductionSet(page, ["erase", "program", "verify"]);
  await expect(page.locator('main[data-programming-backend="manager"]')).toHaveAttribute("data-manager-observation", "live", { timeout: 20_000 });
  await confirmProgrammingStart(programmingJobAction(job, "start"));

  await expect.poll(() => traffic.batches.length, { timeout: 15_000 }).toBe(1);
  const sent = traffic.batches[0];
  expect(sent.body.targets).toEqual(ppus.map(alias => ({ ppu_alias: alias, site_ids: [1] })));
  expect(sent.body.operations).toEqual(["erase", "program", "verify"]);
  expect(sent.body.repeat).toBe(1);
  // The Image is carried once, for both PPUs.
  expect(Buffer.from(String(sent.body.image_base64), "base64").equals(sharedImage)).toBe(true);
  expect(sent.body).not.toHaveProperty("bundle_base64");

  await expect(siteCard(page, managed.ppuA)).toHaveAttribute("data-site-state", "success", { timeout: 60_000 });
  await expect(siteCard(page, managed.ppuB)).toHaveAttribute("data-site-state", "success", { timeout: 60_000 });
  await expect(programmingJobStatusValue(job)).toHaveText("SUCCESS");
  // Built-in Mock PPUs (D4): MOCK-labelled KPIs, never the production names.
  await expect(page.locator('[data-kpi="source"] b')).toHaveText("MOCK");
  await expect(page.locator('[data-kpi="mock-pass"] b')).toHaveText("2");
  await expect(page.locator('[data-kpi="mock-fail"] b')).toHaveText("0");
  await expect(page.locator('[data-kpi="mock-yield"] b')).toHaveText("100.0%");
  await expect(page.locator('[data-kpi="yield"], [data-kpi="pass"]')).toHaveCount(0);

  // Manager evidence: one Batch, one Job per PPU with its own Binding, same Image.
  await expect.poll(() => sent.batchId).toMatch(/^[0-9a-f]{32}$/);
  const batch = await settledManagerBatch(request, sent.batchId!);
  expect(batch.outcome).toBe("PASS");
  expect((batch as { ppu_class?: string }).ppu_class).toBe("mock");
  expect(batch.units.map(unit => unit.ppu_alias)).toEqual(ppus);
  const runs = await batchRuns(request, batch);
  expect(runs.map(item => item.unit.ppu_alias)).toEqual(ppus);
  expect(new Set(runs.map(item => item.attempt.job_id)).size).toBe(2);
  expect(new Set(runs.map(item => item.attempt.job_binding_sha256)).size).toBe(2);
  for (const { run } of runs) {
    expect(run.outcome).toBe("PASS");
    expect(run.receipt?.expected_image_sha256).toBe(sharedImageSha);
    expect(run.receipt?.observed_operations).toEqual(["erase", "program", "verify"]);
  }
  for (const alias of ppus) {
    const activation = batch.resource_activation?.[alias];
    if (activation) expect(activation.result).toBe("PASS");
  }
  expect(traffic.legacy).toEqual([]);
});

test("real Production Mock submits one Manager Batch for two PPUs (Erase) and completes both", async ({ page, request }) => {
  const traffic = observeManagedTraffic(page);
  const job = await openTwoPpuProductionSet(page, ["erase"]);
  await confirmProgrammingStart(programmingJobAction(job, "start"));

  await expect.poll(() => traffic.batches.length, { timeout: 15_000 }).toBe(1);
  const sent = traffic.batches[0];
  expect(sent.body.targets).toEqual(ppus.map(alias => ({ ppu_alias: alias, site_ids: [1] })));
  expect(sent.body.operations).toEqual(["erase"]);
  // Erase only: no Image, the Route's whole Flash range.
  expect(sent.body).not.toHaveProperty("image_base64");
  expect(sent.body).toMatchObject({ address: managed.flashBase, length: managed.flashSize });

  for (const alias of ppus) {
    await expect.poll(async () => siteCard(page, alias).getAttribute("data-site-state"), { timeout: 15_000 })
      .toMatch(/^(running|success)$/);
  }
  await expect(siteCard(page, managed.ppuA)).toHaveAttribute("data-site-state", "success", { timeout: 60_000 });
  await expect(siteCard(page, managed.ppuB)).toHaveAttribute("data-site-state", "success", { timeout: 60_000 });
  await expect(programmingJobStatusValue(job)).toHaveText("SUCCESS");
  await expect(page.locator('[data-kpi="mock-pass"] b')).toHaveText("2");
  await expect(page.locator('[data-kpi="mock-fail"] b')).toHaveText("0");

  await expect.poll(() => sent.batchId).toMatch(/^[0-9a-f]{32}$/);
  const batch = await settledManagerBatch(request, sent.batchId!);
  expect(batch.outcome).toBe("PASS");
  // Both PPUs were already Active: an Erase-only Batch never runs B1/B2/B3.
  expect(batch.resource_activation ?? {}).toEqual({});
  const runs = await batchRuns(request, batch);
  expect(runs.map(item => [item.unit.ppu_alias, item.run.outcome])).toEqual(ppus.map(alias => [alias, "PASS"]));
  expect(traffic.legacy).toEqual([]);
});

test("real Production Mock runs Quick Programming, then a Project file, on two PPUs (#2052)", async ({ page, request }) => {
  const traffic = observeManagedTraffic(page);
  const job = await openTwoPpuProductionSet(page, ["erase", "program", "verify"]);
  const firmware = { name: "line.bin", mimeType: "application/octet-stream", buffer: imagePattern(4096, 0, 0x3c) };
  const sha = createHash("sha256").update(firmware.buffer).digest("hex");
  const done = async (index: number) => {
    await expect.poll(() => traffic.batches[index]?.batchId, { timeout: 20_000 }).toMatch(/^[0-9a-f]{32}$/);
    const batch = await settledManagerBatch(request, traffic.batches[index].batchId!);
    expect(batch.outcome).toBe("PASS");
    for (const { run } of await batchRuns(request, batch)) {
      expect(run.receipt?.expected_image_sha256).toBe(sha);
      expect(run.receipt?.observed_operations).toEqual(["erase", "program", "verify"]);
    }
    await expect(programmingJobStatusValue(job)).toHaveText("SUCCESS", { timeout: 30_000 });
    return batch as unknown as Record<string, Record<string, unknown>>;
  };
  await job.getByRole("radio", { name: "Quick Programming", exact: true }).click();
  await page.getByLabel("Production Programming Image file").setInputFiles(firmware);
  await confirmProgrammingStart(programmingJobAction(job, "start"));
  expect((await done(0)).quick_programming).toBeTruthy();
  expect(traffic.batches[0].body).not.toHaveProperty("operations");

  // EMode offers no Mock PPU on this stack, so the file is asked from the same BFF route.
  const made = await page.request.post(`/api/manager/programming/projects?ppu_alias=${managed.ppuA}`, {
    headers: { Origin: new URL(page.url()).origin },
    data: { icpn: managed.icpn, config: { official: "mock" }, image_base64: firmware.buffer.toString("base64"), image_filename: firmware.name } });
  expect(made.status(), await made.text()).toBe(200);
  const { project, project_base64: file } = await made.json() as { project: { project_id: string }; project_base64: string };
  await expandProgrammingSettings(page);
  await job.getByRole("radio", { name: "Project", exact: true }).click();
  await job.getByLabel("Project file to open").setInputFiles({ name: "Line 1.plasma", mimeType: "application/octet-stream", buffer: Buffer.from(file, "base64") });
  await expect(job.locator("[data-project-name]")).toHaveText("Line 1.plasma");
  await confirmProgrammingStart(programmingJobAction(job, "start"));
  expect((await done(1)).project).toMatchObject({ project_id: project.project_id, filename: "Line 1.plasma" });
  expect(traffic.legacy).toEqual([]);
});

test("real Production Mock ABORT is whole-Batch STOP QUEUING: started Jobs complete normally, nothing new is submitted", async ({ page, request }) => {
  // The canonical Batch stop relay GETs the Batch from the Manager and then
  // POSTs .../stop in the same Worker request. The HTTP/1.0 Manager declares
  // Connection: close on every response (U10 fix), so the POST no longer
  // fails intermittently with "Network connection lost" (BFF 503). Strict.
  const traffic = observeManagedTraffic(page);
  const repeat = 50;
  const job = await openTwoPpuProductionSet(page, ["erase", "program", "verify"]);
  // Same-IC Debug: every Cycle continues by itself, so queued work exists to stop.
  await job.getByLabel("Repeat Count").fill(String(repeat));
  await job.getByLabel("Replace IC before next Cycle").uncheck();
  await confirmProgrammingStart(programmingJobAction(job, "start"));

  await expect.poll(() => traffic.batches.length, { timeout: 15_000 }).toBe(1);
  const sent = traffic.batches[0];
  expect(sent.body.repeat).toBe(repeat);
  expect(sent.body.replace_ic_before_next_cycle).toBe(false);
  await expect.poll(() => sent.batchId, { timeout: 15_000 }).toMatch(/^[0-9a-f]{32}$/);
  try {
    // Wait until both PPU lanes are running in the Console.
    for (const alias of ppus) {
      await expect(siteCard(page, alias)).toHaveAttribute("data-site-state", "running", { timeout: 30_000 });
    }

    // Only the whole-Batch stop exists; no per-PPU cancel.
    await expect(page.getByRole("button", { name: "Cancel PPU", exact: true })).toHaveCount(0);
    const [stopResponse] = await Promise.all([
      page.waitForResponse(response => response.request().method() === "POST"
        && new URL(response.url()).pathname === `${BATCHES_PATH}/${sent.batchId}/stop`),
      programmingJobAction(job, "abort").click(),
    ]);
    expect(traffic.stops).toEqual([sent.batchId]);
    // The Manager accepted STOP QUEUING (the known bug fails here with 503).
    expect(stopResponse.status(), await stopResponse.text()).toBe(200);
    await expect(page.getByLabel("Production batch log")).not.toContainText("ABORT ERROR");

    const batch = await settledManagerBatch(request, sent.batchId!, 90_000);
    expect(batch.stop_requested).toBe(true);
    expect(batch.outcome).not.toBe("PASS");
    expect(String((batch as unknown as { reason: string }).reason)).toMatch(/^STOP_REQUESTED/);
    const cycles = (batch as unknown as {
      cycles: { planned: number; settled: number; pass: number; fail: number; remaining: number };
    }).cycles;
    expect(cycles.planned).toBe(repeat * ppus.length);
    // Every Job that had been started finished normally (PASS), none was cancelled.
    expect(cycles.settled).toBeGreaterThanOrEqual(ppus.length);
    expect(cycles.pass).toBe(cycles.settled);
    expect(cycles.fail).toBe(0);
    // Settled Cycle evidence belongs to the append-only Cycle Journal,
    // not the bounded active Attempt List. Runs may be released/pruned.
    // Check the complete journal, including blocked dispatch reservations,
    // using its existing read-only cursor contract.
    const records: Array<{
      seq: number; type: string; batch_id: string; ppu_alias: string;
      site_id: number; cycle_index: number; cycle_id: string;
      outcome?: string; reason?: string;
      attempts?: Array<{ outcome: string; reason: string; run_id: string | null;
        job_id: string | null; cycle_index: number }>;
      receipt?: { run_id: string; job_id: string; outcome: string; safe_off: boolean };
    }> = [];
    let offset = 0;
    let total = 0;
    do {
      const response = await request.get(`${BATCHES_PATH}/${sent.batchId}/cycles?offset=${offset}&limit=100`);
      expect(response.ok(), await response.text()).toBeTruthy();
      const history = await response.json();
      expect(history.batch_id).toBe(sent.batchId);
      expect(history.offset).toBe(offset);
      total = history.total;
      expect(history.next_offset).toBeGreaterThan(offset);
      expect(history.next_offset).toBeLessThanOrEqual(total);
      expect(history.records).toHaveLength(history.next_offset - offset);
      records.push(...history.records);
      offset = history.next_offset;
    } while (offset < total);
    expect(records.map(record => record.seq)).toEqual(records.map((_, index) => index));

    const settled = records.filter(record => record.type === "cycle");
    expect(settled).toHaveLength(cycles.pass);
    expect(new Set(settled.map(record => record.cycle_id)).size).toBe(settled.length);
    const runIds = new Set<string>();
    const jobIds = new Set<string>();
    for (const record of settled) {
      expect(record.batch_id).toBe(sent.batchId);
      expect(ppus).toContain(record.ppu_alias);
      expect(record.site_id).toBe(1);
      expect(record.outcome).toBe("PASS");
      expect(record.attempts).toHaveLength(1);
      const attempt = record.attempts![0];
      // The record names the Batch, PPU and Site; the history keeps no job_key (#1957).
      expect(attempt).toMatchObject({ outcome: "PASS", cycle_index: record.cycle_index });
      expect(attempt.run_id).toBeTruthy();
      expect(attempt.job_id).toBeTruthy();
      expect(record.receipt).toMatchObject({ run_id: attempt.run_id,
        job_id: attempt.job_id, outcome: "PASS", safe_off: true });
      runIds.add(attempt.run_id!);
      jobIds.add(attempt.job_id!);
    }
    expect(runIds.size).toBe(cycles.pass);
    expect(jobIds.size).toBe(cycles.pass);
    expect(new Set(settled.map(record => record.ppu_alias))).toEqual(new Set(ppus));
    // STOP can block a durable dispatch reservation before any Run/Job exists.
    // Such a record is neither a failed nor a settled Cycle.
    for (const attempt of [
      ...records.filter(record => record.type === "blocked_dispatch").flatMap(record => record.attempts ?? []),
      ...batch.units.flatMap(unit => unit.attempts),
    ]) {
      if (attempt.outcome === "BLOCKED") {
        expect(attempt).toMatchObject({ reason: "STOP_REQUESTED_NOTHING_SUBMITTED",
          run_id: null, job_id: null });
      } else {
        expect(attempt.outcome).toBe("PASS");
        expect(attempt.run_id).toBeTruthy();
        expect(runIds.has(attempt.run_id!)).toBe(true);
      }
    }
    // Queued Cycles were never submitted, and nothing is submitted after the stop.
    expect(cycles.remaining).toBeGreaterThan(0);
    expect(cycles.settled).toBeLessThan(cycles.planned);
    const settledAttempts = batch.counts.attempts;
    await page.waitForTimeout(2_000);
    expect((await managerBatch(request, sent.batchId!)).counts.attempts).toBe(settledAttempts);

    await expect(programmingJobStatusValue(job)).not.toHaveText(/RUNNING|STOPPING/, { timeout: 30_000 });
    for (const alias of ppus) {
      await expect(siteCard(page, alias)).not.toHaveAttribute("data-site-state", /running|faulted|error/, { timeout: 30_000 });
    }
    expect(traffic.batches).toHaveLength(1);
    expect(traffic.legacy).toEqual([]);
  } finally {
    // Never leave a Batch running for the next spec, whatever failed above.
    await settledManagerBatch(request, sent.batchId!, 120_000);
  }
});
