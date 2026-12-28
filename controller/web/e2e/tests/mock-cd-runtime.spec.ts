import { confirmProgrammingStart, expandProgrammingSettings } from "./programming-job-test-helpers";
import { createHash } from "node:crypto";
import { expect, test } from "@playwright/test";
import {
  batchRuns,
  enableControllerLiveUpdates,
  mockSite,
  harnessPpuState,
  imagePattern,
  managed,
  observeManagedTraffic,
  openMockProgramming,
  openPhysicalEngineering,
  setMockOperations,
  setHarnessPpu,
  settledManagerBatch,
  type Operation,
} from "./mock-cd-managed-helpers";

// U10 Managed Lifecycle on the real Mock CD stack:
// Console → BFF → Manager ProgrammingBatchCoordinator → real PPU Bootstrap /
// Reservation / Job Binding → Mock PPU Runtime. No Plasma API is replaced.

const imageAssetBytes = imagePattern(256, 17, 3);
const imageFile = (name: string, buffer: Buffer = imageAssetBytes) =>
  ({ name, mimeType: "application/octet-stream", buffer });

test.beforeEach(async ({ page }) => {
  // These workflow tests assert English UI copy; locale is explicit, not an implicit default.
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
});

test("Control Station root and retired /ppu route never expose the legacy Site Matrix", async ({ page }) => {
  await page.goto("/");
  await expect(page).toHaveURL(/\/demo$/);
  await expect(page.getByText("Choose Product Mode", { exact: true })).toBeVisible();
  await expect(page.getByText("SITE MATRIX", { exact: true })).toHaveCount(0);
  await expect(page.getByText("PPU CONTROL", { exact: true })).toHaveCount(0);

  await page.goto("/ppu");
  await expect(page).toHaveURL(/\/engineering$/);
  await expect(page.getByRole("button", { name: /^(Programming|燒錄)$/ }).first()).toBeVisible();
  await expect(page.getByText("SITE MATRIX", { exact: true })).toHaveCount(0);
  await expect(page.getByText("PPU CONTROL", { exact: true })).toHaveCount(0);
});

test("standalone PMode Mock submits one Manager Batch without an IC selection or uploaded image", async ({ page, request }) => {
  test.setTimeout(150_000);
  const traffic = observeManagedTraffic(page);
  await page.goto("/fleet/mock");
  await expect(page.locator("main[data-mock-only=true]")).toBeVisible();
  await expect(page.getByText("MOCK RESULT · Simulation only")).toBeVisible();
  await expect(page.locator(".productionTreePpu")).toHaveCount(2);
  await expect(page.locator(".productionTreePpu").first()).toContainText("MOCK ·");
  await expect(page.getByLabel("Mock Runtime Settings")).toBeVisible();
  // Fresh Mock mode has defaults without an IC selection or uploaded file.
  await expect(page.locator('[data-image-source="mock_generated"]')).toContainText("KiB");
  await expect(page.locator(".productionTreePpu").filter({ hasText: managed.ppuA })).toContainText(`${managed.ppuASites}/${managed.ppuASites} Sites`);
  await expect(page.locator(".productionTreePpu").filter({ hasText: managed.ppuB })).toContainText(`${managed.ppuBSites}/${managed.ppuBSites} Sites`);
  const start = page.getByRole("button", { name: /START PROGRAMMING/ });
  await expect(start).toBeEnabled({ timeout: 30_000 });
  expect(traffic.batches).toEqual([]);
  await confirmProgrammingStart(start);
  await expect.poll(() => traffic.batches.length, { timeout: 15_000 }).toBe(1);
  const sent = traffic.batches[0];
  expect(sent.body.icpn).toBe("STM32F103C8T6");
  expect(sent.body.operations).toEqual(["erase", "program", "verify"]);
  expect(sent.body.retry_limit).toBe(0);
  expect(sent.body.targets).toEqual(expect.arrayContaining([
    { ppu_alias: managed.ppuA, site_ids: Array.from({ length: managed.ppuASites }, (_, i) => i + 1) },
    { ppu_alias: managed.ppuB, site_ids: Array.from({ length: managed.ppuBSites }, (_, i) => i + 1) },
  ]));
  expect(sent.body.targets).toHaveLength(2);
  expect(sent.body.image_filename).toBe("mock-default.bin");
  await expect.poll(() => sent.batchId, { timeout: 15_000 }).toMatch(/^[0-9a-f]{32}$/);
  const batch = await settledManagerBatch(request, sent.batchId!, 90_000);
  expect(batch.outcome).toBe("PASS");
  expect(batch.units).toHaveLength(managed.ppuASites + managed.ppuBSites);
  expect(traffic.batches).toHaveLength(1);
  expect(traffic.legacy).toEqual([]);
});

test("Diagnostics tests the PPU the operator chose, not the Console's managed PPU", async ({ page }) => {
  expect(managed.ppuB).not.toBe(managed.consoleAlias);
  const posts: string[] = [];
  page.on("request", request => {
    const { pathname } = new URL(request.url());
    if (request.method() === "POST" && pathname.includes("/diagnostics/")) posts.push(pathname);
  });
  await page.goto("/engineering");
  await page.locator(".engineeringSidebar nav").getByRole("button", { name: "Diagnostics", exact: true }).click();
  const target = page.getByLabel("Target PPU");
  await expect(target.locator("option")).toHaveCount(3);
  await expect(target).toHaveValue("");
  await target.selectOption(managed.ppuB);
  expect(posts).toEqual([]);
  await page.getByRole("button", { name: /▷ Start Test/ }).click();
  // PASS needs the Manager's own statement that this PPU answered.
  await expect(page.locator(".loopbackResultBadge.pass")).toHaveCount(3);
  await expect(page.locator(".loopbackResultEvidence")).toContainText(`PPU ${managed.ppuB}`);
  expect(posts).toEqual(Array(3).fill(`/api/manager/registry/${managed.ppuB}/diagnostics/loopback`));
});

test("Manager-managed PPU goes offline and recovers without reviving direct PPU Console ownership", async ({ page, request }) => {
  const alias = managed.ppuB;
  const traffic = observeManagedTraffic(page);
  await openPhysicalEngineering(page);
  const { workspace, job } = await openMockProgramming(page, alias, [1], ["erase"]);
  await expect(page.getByLabel("Engineering Gateway URL")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Connect", exact: true })).toHaveCount(0);
  const start = job.getByRole("button", { name: /START PROGRAMMING/ });
  await expect(start).toBeEnabled();

  try {
    await setHarnessPpu(request, alias, "offline");
    // The Manager Fleet observes the unreachable PPU; the Console fails closed.
    await expect(workspace.getByTestId("managed-readiness")).toContainText(/PPU OFFLINE|PPU UNREACHABLE/, { timeout: 45_000 });
    await expect(start).toBeDisabled();
    // The Manager Registry itself stays reachable; only the PPU is offline.
    await expect(workspace.locator(".productionTreePpu")).toHaveCount(2);
  } finally {
    await setHarnessPpu(request, alias, "online");
  }

  expect((await harnessPpuState(request))[alias]?.state).toBe("online");
  await expect(start).toBeEnabled({ timeout: 30_000 });
  // Recovery alone never submits anything.
  expect(traffic.batches).toEqual([]);
  expect(traffic.legacy).toEqual([]);
});

test("Mock Demo owns real per-Site E/P/V; canonical Manager READ verifies the same bytes", async ({ page, request }) => {
  const traffic = observeManagedTraffic(page);
  await enableControllerLiveUpdates(page);
  const siteId = managed.ppuASites;
  const { workspace, job } = await openMockProgramming(page, managed.ppuA, [siteId], ["program"], imageFile("mock-managed-runtime.bin"));
  await expect(workspace).toHaveAttribute("data-manager-observation", "live", { timeout: 20_000 });
  const start = job.getByRole("button", { name: /START PROGRAMMING/ });
  const row = mockSite(workspace, managed.ppuA, siteId);

  // Erase-only and Read Batches carry no Image, so they never activate a
  // Resource Set (ADMISSION_RESOURCE_ACTIVATION_REQUIRES_IMAGE on a PPU with
  // no Active Set). Program first so this test does not depend on spec order;
  // then each of E / P / V runs as its own Batch on the Site.
  const perSiteOperations: Operation[] = ["program", "erase", "program", "verify"];
  for (const [index, operation] of perSiteOperations.entries()) {
    await test.step(`${managed.ppuA}/SITE-${siteId}: ${operation} (#${index + 1})`, async () => {
      const before = traffic.batches.length;
      await expandProgrammingSettings(page);
      await setMockOperations(job, [operation]);
      await expect(start).toBeEnabled();
      await confirmProgrammingStart(start);
      await expect.poll(() => traffic.batches.length, { timeout: 15_000 }).toBe(before + 1);
      const sent = traffic.batches[before];
      expect(sent.body.targets).toEqual([{ ppu_alias: managed.ppuA, site_ids: [siteId] }]);
      expect(sent.body.operations).toEqual([operation]);
      await expect.poll(() => sent.batchId, { timeout: 15_000 }).toMatch(/^[0-9a-f]{32}$/);
      const batch = await settledManagerBatch(request, sent.batchId!);
      expect(batch.outcome).toBe("PASS");
      expect(batch.operations).toEqual([operation]);
      const runs = await batchRuns(request, batch);
      expect(runs).toHaveLength(1);
      expect(runs[0].run.outcome).toBe("PASS");
      expect(runs[0].run.site_id).toBe(siteId);
      expect(runs[0].run.receipt?.operations).toEqual([operation]);
      expect(runs[0].run.receipt?.observed_operations).toEqual([operation]);
      await expect(row).toHaveAttribute("data-site-state", "success", { timeout: 30_000 });
    });
  }

  // Mock Demo intentionally has no EMode READ button. Keep the real
  // Manager/Gateway/receipt/bytes acceptance via the canonical API; physical
  // EMode Save File Picker/download behavior is covered by host-only E2E.
  await test.step(`${managed.ppuA}/SITE-${siteId}: canonical READ`, async () => {
    const before = traffic.batches.length;
    const sent = await page.evaluate(async ({ alias, siteId, icpn, address, length }) => {
      const post = async (path: string, body: object) => {
        const response = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
        if (!response.ok) throw new Error(`HTTP ${response.status}: ${await response.text()}`);
        return response.json();
      };
      const issued = await post(`/api/manager/programming/starts?ppu_alias=${encodeURIComponent(alias)}`, { kind: "batch" });
      return post("/api/manager/programming/batches", {
        start_id: issued.start.start_id, icpn, targets: [{ ppu_alias: alias, site_ids: [siteId] }],
        operation: "read", address, length, retry_limit: 0, repeat: 1, replace_ic_before_next_cycle: true, stop_policy: { kind: "never" },
      });
    }, { alias: managed.ppuA, siteId, icpn: managed.icpn, address: managed.flashBase, length: managed.flashSize });
    await expect.poll(() => traffic.batches.length).toBe(before + 1);
    expect(traffic.batches[before].body).toMatchObject({ operation: "read", address: managed.flashBase, length: managed.flashSize, targets: [{ ppu_alias: managed.ppuA, site_ids: [siteId] }] });
    const batch = await settledManagerBatch(request, sent.batch.batch_id);
    expect(batch.outcome).toBe("PASS");
    const [{ run }] = await batchRuns(request, batch);
    const output = run.receipt?.read_output;
    expect(output?.bytes).toBe(managed.flashSize);
    expect(output?.filename).toBeTruthy();
    const response = await request.get(`/api/manager/registry/${encodeURIComponent(managed.ppuA)}/bootstrap/programming/runs/${run.run_id}/output`);
    expect(response.ok()).toBeTruthy();
    const bytes = await response.body();
    expect(bytes.length).toBe(managed.flashSize);
    expect(createHash("sha256").update(bytes).digest("hex")).toBe(output!.sha256);
    expect(bytes.subarray(0, imageAssetBytes.length).equals(imageAssetBytes)).toBe(true);
    expect(bytes.subarray(imageAssetBytes.length).every(value => value === 0xff)).toBe(true);
  });
  expect(traffic.legacy).toEqual([]);
});

test("Mock Demo Manager Batch carries a non-contiguous Site subset × selected operations", async ({ page, request }) => {
  const traffic = observeManagedTraffic(page);
  const selectedSites = [1, 3, managed.ppuASites];
  const operations: Operation[] = ["erase", "program"];
  const { workspace, job } = await openMockProgramming(page, managed.ppuA, selectedSites, operations, imageFile("mock-batch-runtime.bin"));
  await expect(job.locator('[data-programming-job-operation="read"]')).toHaveCount(0);

  const start = job.getByRole("button", { name: /START PROGRAMMING/ });
  await expect(start).toBeEnabled();
  await confirmProgrammingStart(start);
  await expect.poll(() => traffic.batches.length, { timeout: 15_000 }).toBe(1);

  const sent = traffic.batches[0];
  expect(sent.body.targets).toEqual([{ ppu_alias: managed.ppuA, site_ids: selectedSites }]);
  expect(sent.body.operations).toEqual(operations);
  await expect.poll(() => sent.batchId, { timeout: 15_000 }).toMatch(/^[0-9a-f]{32}$/);

  const batch = await settledManagerBatch(request, sent.batchId!);
  expect(batch.outcome).toBe("PASS");
  expect(batch.units.map(unit => [unit.ppu_alias, unit.site_id])).toEqual(
    selectedSites.map(siteId => [managed.ppuA, siteId]));
  const runs = await batchRuns(request, batch);
  expect(runs.map(item => item.run.site_id).sort((a, b) => a - b)).toEqual(selectedSites);
  for (const { run } of runs) {
    expect(run.outcome).toBe("PASS");
    expect(run.receipt?.operations).toEqual(operations);
    expect(run.receipt?.observed_operations).toEqual(operations);
  }

  for (const siteId of selectedSites) await expect(mockSite(workspace, managed.ppuA, siteId)).toHaveAttribute("data-site-state", "success", { timeout: 30_000 });
  for (let siteId = 1; siteId <= managed.ppuASites; siteId += 1) if (!selectedSites.includes(siteId)) await expect(mockSite(workspace, managed.ppuA, siteId)).toHaveCount(0);
  expect(traffic.batches).toHaveLength(1);
  expect(traffic.legacy).toEqual([]);
});

// Carried over from the retired PPU runtime_acceptance `eight-site-batch`
// scenario (#1550): every Site of one PPU in ONE Manager Batch, one Image, one
// Job per Site, no retry, each Job bound to that Image.
test("Mock Demo Manager Batch programs every Site of one PPU with one Image, one Job per Site and no retry", async ({ page, request }) => {
  const traffic = observeManagedTraffic(page);
  const allSites = Array.from({ length: managed.ppuASites }, (_, index) => index + 1);
  const image = imagePattern(512, 41, 9);
  const { job } = await openMockProgramming(page, managed.ppuA, allSites, ["program"], imageFile("mock-all-sites.bin", image));
  await confirmProgrammingStart(job.getByRole("button", { name: /START PROGRAMMING/ }));
  await expect.poll(() => traffic.batches.length, { timeout: 15_000 }).toBe(1);
  const sent = traffic.batches[0];
  expect(sent.body.targets).toEqual([{ ppu_alias: managed.ppuA, site_ids: allSites }]);
  await expect.poll(() => sent.batchId, { timeout: 15_000 }).toMatch(/^[0-9a-f]{32}$/);

  const batch = await settledManagerBatch(request, sent.batchId!, 90_000);
  expect(batch.outcome).toBe("PASS");
  expect(batch.counts).toMatchObject({ sites: allSites.length, pass: allSites.length, fail: 0 });
  expect(batch.attempts).toHaveLength(allSites.length);
  const runs = await batchRuns(request, batch);
  expect(runs.map(item => item.run.site_id).sort((a, b) => a - b)).toEqual(allSites);
  const imageSha = createHash("sha256").update(image).digest("hex");
  for (const { run } of runs) {
    expect(run.outcome).toBe("PASS");
    expect(run.receipt?.observed_image_sha256).toBe(imageSha);
  }
  expect(new Set(runs.map(item => item.run.receipt?.job_id)).size).toBe(allSites.length);
  expect(traffic.legacy).toEqual([]);
});


test("IC Selector compact cards and ten-entry browser-local recent searches", async ({ page }) => {
  const key = "plasma.ic-selector.search-history.v1";
  await page.goto("/devices");
  const search = page.getByLabel("Search admitted ICPN");
  const history = page.locator(".icSelectorHistory");
  await search.click();
  await expect(history).toBeVisible();
  const terms = Array.from({ length: 12 }, (_, i) => "STM32F" + (100 + i));
  for (const term of terms) {
    await search.fill(term);
    await expect(history).toHaveCount(0);
    await search.press("Enter");
  }
  await search.fill("");
  await expect(history.locator(".icSelectorHistoryRow")).toHaveCount(10);
  await expect(history.locator(".icSelectorHistoryRow").first()).toContainText(terms[11]);
  await search.press("ArrowDown");
  await search.press("ArrowDown");
  await search.press("Enter");
  await expect(search).toHaveValue(terms[10]);
  await search.fill("");
  await expect(history.locator(".icSelectorHistoryRow").first()).toContainText(terms[10]);
  await search.press("Escape");
  await expect(history).toHaveCount(0);
  await search.click();
  await expect(history).toBeVisible();
  await history.locator(".icSelectorHistoryRow").first().getByRole("button").last().click();
  await search.click();
  await expect(history.locator(".icSelectorHistoryRow")).toHaveCount(9);
  await page.reload();
  await search.click();
  await expect(history.locator(".icSelectorHistoryRow")).toHaveCount(9);
  await search.fill(managed.icpn);
  const exactCard = page.locator("button.icSelectorResult").filter({
    has: page.locator(".icSelectorIdentity strong", { hasText: new RegExp("^" + managed.icpn + "$") }),
  });
  await expect(exactCard).toBeVisible();
  const badges = exactCard.locator(".icSelectorStatusRow > span");
  await expect(badges).toHaveCount(4);
  expect(await badges.evaluateAll(items => items.map(item => item.getAttribute("data-ic-badge")))).toEqual(["origin", "level", "ppu", "socket"]);
  await expect(badges.first()).toHaveText(/^(官方 IC|Official IC)$/);
  await expect(exactCard.locator(".icSelectorIdentity span")).toHaveCount(0);
  await exactCard.click();
  await expect(page.locator('[data-profile-section="device"]')).toBeVisible();
  await expect(page.locator('[data-profile-section="programming"]')).toBeVisible();
  await expect(page.locator('[data-profile-section="compatibility"]')).toBeVisible();
  await expect(page.locator("[data-production-cfg-binding]")).toHaveCount(1);
  const technical = page.locator('[data-detail-group="programming-technical"]');
  const advanced = page.locator('[data-detail-group="advanced"]');
  await expect(technical).not.toHaveAttribute("open", "");
  await expect(advanced).not.toHaveAttribute("open", "");
  await expect(technical.getByText("Target CFG", { exact: true })).toBeHidden();
  await technical.locator("summary").first().click();
  await expect(technical.getByText("Target CFG", { exact: true })).toBeVisible();
  await technical.locator("summary").first().click();
  await advanced.locator("summary").first().click();
  const physical = advanced.locator('[data-evidence-group="physical"]');
  await expect(physical).not.toHaveAttribute("open", "");
  await physical.locator("summary").click();
  await expect(physical.getByText("PPU", { exact: true })).toBeVisible();
  await advanced.locator("summary").first().click();
  // Exercise the actual Manager Catalog response after the Unified Engine consolidation.
  const programming = page.locator('[data-profile-section="programming"]');
  await expect(programming).toContainText("plasma-openocd");
  await expect(page.locator("[data-production-cfg-binding]")).toContainText(/PLASMA CFG · (已綁定|Bound)/);
  await search.fill("");
  await search.click();
  await expect(history.locator(".icSelectorHistoryRow").first()).toContainText(managed.icpn);
  await history.locator(".icSelectorHistoryHead button").click();
  await search.click();
  await expect(history.locator(".icSelectorHistoryRow")).toHaveCount(0);
  expect(await page.evaluate(k => JSON.parse(localStorage.getItem(k) ?? "[]"), key)).toEqual([]);
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(search).toBeVisible();
  await expect(history).toBeVisible();
});

test("authenticated live Fleet observation reduces idle REST reads and recovers PPU state without writes", async ({ page, request }) => {
  const traffic = observeManagedTraffic(page);
  const alias = managed.ppuB;
  let fleetReads = 0;
  let streamRequests = 0;
  page.on("request", req => {
    const path = new URL(req.url()).pathname;
    if (req.method() === "GET" && path === "/api/fleet") fleetReads += 1;
    if (req.method() === "GET" && path === "/api/manager/events") streamRequests += 1;
  });
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Performance.enable");
  const sample = async () => {
    const reads = fleetReads;
    const before = Object.fromEntries((await cdp.send("Performance.getMetrics")).metrics.map(m => [m.name, m.value]));
    await page.waitForTimeout(7500); // fixed idle observation window, not a readiness wait
    const after = Object.fromEntries((await cdp.send("Performance.getMetrics")).metrics.map(m => [m.name, m.value]));
    return { fleet_reads: fleetReads - reads, seconds: 7.5,
      browser_task_seconds: after.TaskDuration - before.TaskDuration,
      browser_js_heap_bytes: after.JSHeapUsedSize };
  };
  await openMockProgramming(page, alias, [1], ["erase"]);
  const polling = await sample();
  await enableControllerLiveUpdates(page);
  const { workspace, job } = await openMockProgramming(page, alias, [1], ["erase"]); // reload, reuse cookie and resync
  await expect.poll(() => streamRequests).toBeGreaterThanOrEqual(2);
  await expect(workspace).toHaveAttribute("data-manager-observation", "live", { timeout: 20_000 });
  const live = await sample();
  console.log("SSE_BROWSER_IDLE_COMPARISON " + JSON.stringify({ polling, live, scope: "real Mock CD 2 PPU, browser TaskDuration/JSHeapUsedSize, not system RSS" }));
  expect(polling.fleet_reads).toBeGreaterThan(0);
  expect(live.fleet_reads).toBeLessThan(polling.fleet_reads);
  const start = job.getByRole("button", { name: /START PROGRAMMING/ });
  await expect(start).toBeEnabled();
  try {
    await setHarnessPpu(request, alias, "offline");
    await expect(workspace.getByTestId("managed-readiness")).toContainText(/PPU OFFLINE|PPU UNREACHABLE/, { timeout: 20_000 });
    await expect(start).toBeDisabled();
  } finally {
    await setHarnessPpu(request, alias, "online");
  }
  await expect(start).toBeEnabled({ timeout: 30_000 });
  expect(traffic.batches).toEqual([]);
  expect(traffic.legacy).toEqual([]);
  await cdp.detach();
});
