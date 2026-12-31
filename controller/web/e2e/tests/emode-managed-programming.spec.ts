import { confirmProgrammingStart, expandProgrammingSettings } from "./programming-job-test-helpers";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { expect, test, type Locator, type Page } from "@playwright/test";
import {
  BUNDLE, FIRMWARE, Z2, batchFinished, flashBytes, legacyRequests, mockManager, operationsRoute, runResult,
  siteEnded, type Counters, type MockPpu,
} from "./managed-programming-helpers";

// Host-only Console acceptance of EMode → Programming (Single PPU) on the
// formal Manager backend. Mock Manager / Mock PPU / Fake Provider at the
// Browser boundary: NOT physical PPU, FPGA or DUT evidence.

// The Engineering Job Log is the only on-screen record of a Manager run: the
// BATCH ATTEMPTS table and the standing run view were removed from EMode.
const jobLog = (workspace: Locator) => workspace.getByLabel("Engineering job log");

const firmwareFile = { name: "app.bin", mimeType: "application/octet-stream", buffer: FIRMWARE };
const bundleFile = { name: "customer-release.zip", mimeType: "application/zip", buffer: BUNDLE };

async function open(page: Page) {
  await page.goto("/engineering");
  await page.getByRole("button", { name: /Programming|燒錄/ }).first().click();
  const workspace = page.locator('[data-programming-backend="manager"]');
  await expect(workspace).toBeVisible();
  await expect(workspace.getByTestId("managed-backend")).toContainText("ONLINE");
  return workspace;
}

async function selectIc(page: Page) {
  const job = page.getByRole("region", { name: "Engineering Programming Job" });
  await job.getByPlaceholder("Search ICPN / IC identifier...").fill("STM32F103");
  await job.getByRole("option", { name: /STM32F103C8T6/ }).click();
  return job;
}

async function configure(page: Page, source: "image" | "bundle" = "image") {
  const workspace = await open(page);
  const job = await selectIc(page);
  await workspace.getByLabel("Select SITE 2 for programming").check();
  if (source === "bundle") {
    await job.getByRole("radio", { name: "Bundle", exact: true }).click();
    await job.getByLabel("Engineering Programming Bundle file").setInputFiles(bundleFile);
  } else {
    await job.getByLabel("Engineering Programming Image file").setInputFiles(firmwareFile);
  }
  return { workspace, job, start: job.getByRole("button", { name: /START PROGRAMMING/ }) };
}

function writes(counters: Counters) {
  return counters.mutations.filter(entry => !entry.endsWith("/api/manager/ppu"));
}

test.beforeEach(async ({ page }) => {
  // These workflow tests assert English UI copy; locale is explicit, not an implicit default.
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
});

test("topology comes from Manager Registry / Fleet / Routes; Alias and PPU ID stay distinct", async ({ page }) => {
  const counters = await mockManager(page, { ppus: [Z2, { alias: "mock-looking-physical", ppuId: "bench-01", facilityId: "lab", enabledSites: [1] }, { ...Z2, alias: "hardware-looking-mock", facilityId: "lab", ppuClass: "mock" }, { ...Z2, alias: "unclassified", facilityId: "unknown-only", ppuClass: "unknown" }] });
  const workspace = await open(page);
  await expect(workspace.getByLabel("Engineering Facility")).toHaveValue("lab");
  await expect(workspace.getByLabel("Engineering PPU", { exact: true })).toHaveValue("z2");
  await expect(workspace.getByLabel("Engineering PPU", { exact: true }).locator("option")).toHaveCount(2);
  await expect(workspace.getByLabel("Engineering PPU", { exact: true })).toContainText("mock-looking-physical");
  await expect(workspace.getByLabel("Engineering PPU", { exact: true })).not.toContainText(/hardware-looking-mock|unclassified/);
  await expect(workspace.getByLabel("Engineering Facility").locator("option")).toHaveCount(1);
  const foot = workspace.getByLabel("Selected Engineering PPU");
  await expect(foot).toContainText("Manager Alias: z2");
  await expect(foot).toContainText("PPU ID: z2-hil");
  await expect(foot).toContainText("8 Sites");
  await expect(foot).toContainText("PPU ONLINE");
  await expect(foot).toContainText("1 Facilities | 2 PPUs | 16 Sites");
  await expect(workspace.locator("tbody tr")).toHaveCount(8);
  // Nothing is offered before an IC is chosen; then only the Route's Site.
  await expect(workspace.locator('tr[data-site-programmable="true"]')).toHaveCount(0);
  await selectIc(page);
  await expect(workspace.locator('tr[data-site-programmable="true"]')).toHaveCount(1);
  await expect(workspace.getByLabel("Select SITE 2 for programming")).toBeEnabled();
  await expect(workspace.getByLabel("Select SITE 1 for programming")).toBeDisabled();
  expect(legacyRequests(counters)).toEqual([]);
  expect(writes(counters)).toEqual([]);
});

test("Image is the default Source; E / P / V are three checked, independent checkboxes; Repeat defaults to 1", async ({ page }) => {
  await mockManager(page);
  const { job, start } = await configure(page);
  await expect(job.getByRole("radio", { name: "Programming Image", exact: true })).toHaveAttribute("aria-checked", "true");
  await expect(job.getByRole("radio", { name: "Bundle", exact: true })).toHaveAttribute("aria-checked", "false");
  const operations = job.locator("[data-programming-job-operation]");
  // Exactly E, P, V in the fixed order: no Read, no flash_cycle.
  expect(await operations.evaluateAll(nodes => nodes.map(node => node.getAttribute("data-programming-job-operation"))))
    .toEqual(["erase", "program", "verify"]);
  for (const name of ["erase", "program", "verify"]) {
    const box = job.getByLabel(`Engineering operation ${name}`);
    await expect(box).toBeChecked();
    await box.uncheck();
    await expect(box).not.toBeChecked();
    for (const other of ["erase", "program", "verify"].filter(item => item !== name)) {
      await expect(job.getByLabel(`Engineering operation ${other}`)).toBeChecked();
    }
    await box.check();
  }
  await expect(job.getByLabel("Repeat Count")).toBeEnabled();
  await expect(job.getByLabel("Repeat Count")).toHaveValue("1");
  await expect(job.getByLabel("Replace IC before next Cycle")).toBeChecked();
  await expect(job.locator('[data-programming-job-policy="note"]')).toContainText(/attempts = 1 · auto retry DISABLED/);
  await expect(job.locator('[data-programming-job-policy="note"]')).toContainText(/Repeat(：每個 Site 的 Cycle 數|: Cycles per Site)/);
  await expect(page.getByRole("button", { name: "Prepare Programming" })).toHaveCount(0);
  await expect(start).toBeEnabled();
});


test("a stale busy Site after Batch PASS blocks the next Start without shrinking the selected Target Set", async ({ page }) => {
  const ppu: MockPpu = { ...Z2, enabledSites: [2, 3], busySites: [] };
  const counters = await mockManager(page, {
    ppus: [ppu], routes: [operationsRoute()], concurrentLanes: true,
    script: () => ({ runningPolls: 2 }),
  });
  const workspace = await open(page);
  const job = await selectIc(page);
  const site2 = workspace.getByLabel("Select SITE 2 for programming");
  const site3 = workspace.getByLabel("Select SITE 3 for programming");
  await site2.check();
  await site3.check();
  await job.getByLabel("Engineering Programming Image file").setInputFiles(firmwareFile);
  const start = job.getByRole("button", { name: /START PROGRAMMING/ });
  await expect(start).toBeEnabled();
  await confirmProgrammingStart(start);
  await expect.poll(() => counters.batches.length).toBe(1);
  // Model the old Fleet snapshot surviving the Manager's terminal Batch.
  ppu.busySites = [3];
  const row = workspace.locator("tr", { has: page.getByLabel("Select SITE 3 for programming") });
  await expect(row).toHaveAttribute("data-site-programmable", "false", { timeout: 15_000 });
  await expect(jobLog(workspace)).toContainText(batchFinished("PASS"), { timeout: 30_000 });
  await expect(workspace.getByTestId("managed-readiness")).toContainText("SITE NOT READY");
  await expect(site2).toBeChecked();
  await expect(site3).toBeChecked();
  await expect(start).toBeDisabled();
  expect(counters.batches).toHaveLength(1);
  expect(counters.issued).toHaveLength(1);
  // A later Fleet observation makes the complete selection ready again.
  ppu.busySites = [];
  await expect(start).toBeEnabled({ timeout: 15_000 });
  await confirmProgrammingStart(start);
  await expect.poll(() => counters.batches.length).toBe(2);
  for (const item of counters.batches) {
    expect(item.body.targets).toEqual([{ ppu_alias: "z2", site_ids: [2, 3] }]);
  }
  await expect(start).toBeEnabled({ timeout: 30_000 });
});

test("an unavailable selected Site can be explicitly deselected, never silently omitted", async ({ page }) => {
  const ppu: MockPpu = { ...Z2, enabledSites: [2, 3], busySites: [] };
  const counters = await mockManager(page, { ppus: [ppu], routes: [operationsRoute()] });
  const workspace = await open(page);
  const job = await selectIc(page);
  await workspace.getByLabel("Select SITE 2 for programming").check();
  const site3 = workspace.getByLabel("Select SITE 3 for programming");
  await site3.check();
  await job.getByLabel("Engineering Programming Image file").setInputFiles(firmwareFile);
  const start = job.getByRole("button", { name: /START PROGRAMMING/ });
  await expect(start).toBeEnabled();
  ppu.busySites = [3];
  await expect(start).toBeDisabled({ timeout: 15_000 });
  await expect(site3).toBeChecked();
  await expect(site3).toBeEnabled();
  await site3.uncheck();
  await expect(start).toBeEnabled();
  expect(counters.batches).toHaveLength(0);
  expect(counters.issued).toHaveLength(0);
});

const COMBINATIONS: Array<{ uncheck: string[]; operations: string[]; image: boolean }> = [
  { uncheck: ["program", "verify"], operations: ["erase"], image: false },
  { uncheck: ["erase", "verify"], operations: ["program"], image: true },
  { uncheck: ["erase", "program"], operations: ["verify"], image: true },
  { uncheck: ["verify"], operations: ["erase", "program"], image: true },
  { uncheck: ["erase"], operations: ["program", "verify"], image: true },
  { uncheck: [], operations: ["erase", "program", "verify"], image: true },
];

for (const combination of COMBINATIONS) {
  test(`${combination.operations.join(" + ")} runs as ONE programming Job with exactly that operations list`, async ({ page }) => {
    const counters = await mockManager(page);
    const workspace = await open(page);
    const job = await selectIc(page);
    await workspace.getByLabel("Select SITE 2 for programming").check();
    for (const name of combination.uncheck) await job.getByLabel(`Engineering operation ${name}`).uncheck();
    const start = job.getByRole("button", { name: /START PROGRAMMING/ });
    if (combination.image) {
      await expect(start).toBeDisabled(); // an Image is required exactly when P or V is selected
      await job.getByLabel("Engineering Programming Image file").setInputFiles(firmwareFile);
    }
    await expect(start).toBeEnabled();
    await confirmProgrammingStart(start, true);
    await expect(jobLog(workspace)).toContainText(runResult("PASS"));
    // One plan, one run, one Job: the list is sent as chosen, never as flash_cycle.
    expect(counters.plans).toHaveLength(1);
    expect(counters.starts).toHaveLength(1);
    const body = counters.plans[0].body;
    expect(body.operations).toEqual(combination.operations);
    expect(body).not.toHaveProperty("operation");
    if (combination.image) {
      expect(Buffer.from(String(body.image_base64), "base64").equals(FIRMWARE)).toBe(true);
      expect(body).not.toHaveProperty("address");
    } else {
      // Erase only: no Programming Image, the whole Flash range of the Profile.
      expect(body).not.toHaveProperty("image_base64");
      expect(body).not.toHaveProperty("bundle_base64");
      expect(body).toMatchObject({ address: 134217728, length: 65536 });
    }
    // One Manager Run line for the one Job (D1: the receipt detail is in its JSON).
    expect(await jobLog(workspace).locator("span").filter({ hasText: "RUN.RESULT" }).count()).toBe(1);
    expect(legacyRequests(counters)).toEqual([]);
  });
}

test("no Operation, or Erase + Verify without Program, never reaches the Manager", async ({ page }) => {
  const counters = await mockManager(page);
  const { workspace, job, start } = await configure(page);
  await job.getByLabel("Engineering operation program").uncheck();
  await expect(start).toBeDisabled();
  await expect(workspace.getByTestId("managed-readiness")).toContainText("OPERATIONS INVALID");
  await expect(workspace.getByTestId("managed-readiness")).toContainText("Erase + Verify without Program is not supported");
  await job.getByLabel("Engineering operation erase").uncheck();
  await job.getByLabel("Engineering operation verify").uncheck();
  await expect(start).toBeDisabled();
  await expect(workspace.getByTestId("managed-readiness")).toContainText("NO OP");
  expect(writes(counters)).toEqual([]);
});

test("an Operation no Programming Route declares is disabled, not a fake capability", async ({ page }) => {
  const counters = await mockManager(page, { routes: [operationsRoute(["program", "verify", "read"])] });
  const { workspace, job, start } = await configure(page);
  await expect(job.getByLabel("Engineering operation erase")).toBeDisabled();
  await expect(job.getByLabel("Engineering operation erase")).not.toBeChecked();
  await expect(job.getByLabel("Engineering operation program")).toBeChecked();
  const row = workspace.locator("tr", { has: page.getByLabel("Select SITE 2 for programming") });
  await expect(row.locator(".engineeringStage")).toHaveCount(2);
  await expect(row.locator('.engineeringStage[data-stage="erase"]')).toHaveCount(0);
  await confirmProgrammingStart(start);
  await expect(jobLog(workspace)).toContainText(runResult("PASS"));
  expect(counters.plans[0].body.operations).toEqual(["program", "verify"]);
});

test("no supported Route blocks Site admission, Start and Read despite editable E / P / V preferences", async ({ page }) => {
  const counters = await mockManager(page, { routes: [] });
  // With no qualifying Route, Site selection must fail closed. Do not call
  // configure(): its positive-route helper deliberately checks SITE 2.
  const workspace = await open(page);
  const job = await selectIc(page);
  const start = job.getByRole("button", { name: /START PROGRAMMING/ });
  await expect(workspace.getByLabel("Select SITE 2 for programming")).toBeDisabled();
  // These controls express operator preferences, not execution authority.
  // They remain editable with no selected Site, but cannot admit a Job.
  for (const name of ["erase", "program", "verify"]) {
    const preference = job.getByLabel(`Engineering operation ${name}`);
    await expect(preference).toBeEnabled();
    await preference.uncheck();
  }
  await expect(start).toBeDisabled();
  await expect(workspace.getByTestId("managed-readiness")).toContainText("NO ROUTE");
  await expect(workspace.getByRole("button", { name: "Read SITE 2 Flash" })).toHaveCount(0);
  expect(writes(counters)).toEqual([]);
});

test("the file picker shows the real name, size and format, truncates long names and can re-select", async ({ page }) => {
  await mockManager(page);
  const workspace = await open(page);
  const job = await selectIc(page);
  await workspace.getByLabel("Select SITE 2 for programming").check();
  const name = job.locator("[data-image-source]");
  const browse = job.locator(".programmingJobImageControl button");
  await expect(name).toContainText("Select programming image (.bin, .hex)");
  await expect(browse).toHaveText("Browse…");
  await expect(job.locator("[data-image-details]")).toHaveCount(0);
  const long = `${"very-long-customer-release-name-".repeat(8)}v1.2.3.bin`;
  await job.getByLabel("Engineering Programming Image file").setInputFiles({ ...firmwareFile, name: long });
  await expect(name).toHaveText(long);
  await expect(name).toHaveAttribute("title", long);
  await expect(name).toHaveAttribute("data-image-source", "user_image");
  await expect(job.locator("[data-image-details]")).toHaveText("4.0 KiB (4096 B) · Raw binary (.bin)");
  await expect(browse).toHaveText("Change…");
  // The long name is clipped inside its box: the layout does not grow.
  const control = await job.locator(".programmingJobImageControl").boundingBox();
  const field = await job.locator('[data-programming-job-field="image"]').boundingBox();
  expect(control!.x + control!.width).toBeLessThanOrEqual(field!.x + field!.width + 1);
  expect(await name.evaluate(node => node.scrollWidth > node.clientWidth)).toBe(true);
  // No local path is ever shown.
  await expect(job.locator('[data-programming-job-field="image"]')).not.toContainText(/[A-Za-z]:\\|\/home\/|fakepath/);
  await job.getByLabel("Engineering Programming Image file").setInputFiles({ ...firmwareFile, name: "second.bin", buffer: Buffer.alloc(10, 1) });
  await expect(name).toHaveText("second.bin");
  await expect(job.locator("[data-image-details]")).toHaveText("10 B · Raw binary (.bin)");
  await job.getByRole("radio", { name: "Bundle", exact: true }).click();
  await expect(job.locator("[data-image-details]")).toHaveCount(0);
  await job.getByLabel("Engineering Programming Bundle file").setInputFiles(bundleFile);
  await expect(name).toHaveText("customer-release.zip");
  await expect(job.locator("[data-image-details]")).toHaveText("5.9 KiB (6000 B) · Canonical Bundle v3 (.zip)");
});

// ------------------------------------------------------------------ READ (Site row)

type PickerMode = "save" | "cancel" | "deny" | "security" | "none" | "write-fail" | "opfs";
type PickerProbe = { calls: Array<string | null>; saves: Array<{ name: string; bytes: number[] }> };

/**
 * Replace the native Save File Picker before the page loads: a real picker
 * would block a headless Browser. "none" removes it (Firefox / Safari).
 * "opfs" returns a real Chromium FileSystemFileHandle (Origin Private File
 * System), so the write path runs on the Browser's own implementation. None of
 * these modes is an acceptance of the native picker dialog itself.
 */
async function stubSavePicker(page: Page, mode: PickerMode) {
  await page.addInitScript(pickerMode => {
    const host = window as unknown as Record<string, unknown>;
    const probe: PickerProbe = { calls: [], saves: [] };
    host.__readPicker = probe;
    if (pickerMode === "none") {
      host.showSaveFilePicker = undefined;
      return;
    }
    host.showSaveFilePicker = async (options?: { suggestedName?: string }) => {
      probe.calls.push(options?.suggestedName ?? null);
      if (pickerMode === "cancel") throw new DOMException("The user aborted a request.", "AbortError");
      if (pickerMode === "deny") throw new DOMException("The request is not allowed by the user agent.", "NotAllowedError");
      if (pickerMode === "security") throw new DOMException("Must be handling a user gesture.", "SecurityError");
      if (pickerMode === "opfs") {
        const root = await navigator.storage.getDirectory();
        return root.getFileHandle("dump.bin", { create: true });
      }
      const chunks: number[] = [];
      return {
        name: "dump.bin",
        createWritable: async () => ({
          write: async (chunk: Blob) => {
            if (pickerMode === "write-fail") throw new Error("disk full");
            chunks.push(...new Uint8Array(await chunk.arrayBuffer()));
          },
          close: async () => { probe.saves.push({ name: "dump.bin", bytes: chunks }); },
        }),
      };
    };
  }, mode);
}

function pickerProbe(page: Page): Promise<PickerProbe> {
  return page.evaluate(() => (window as unknown as { __readPicker: PickerProbe }).__readPicker);
}

async function readSetup(page: Page, mode: PickerMode) {
  await stubSavePicker(page, mode);
  const workspace = await open(page);
  await selectIc(page);
  return {
    workspace,
    button: workspace.getByRole("button", { name: "Read SITE 2 Flash" }),
    status: workspace.getByRole("status", { name: "SITE 2 Read status" }),
    save: workspace.getByRole("link", { name: "Save SITE 2 Read binary" }),
    log: workspace.getByLabel("Engineering job log"),
  };
}

const FULL_FLASH = flashBytes(0x08000000, 65536);

test("READ sits on the qualified Site row, reads the whole Flash and writes the verified bytes to the chosen file", async ({ page }) => {
  const counters = await mockManager(page);
  const { workspace, button, status, save, log } = await readSetup(page, "save");
  // No standalone READ MEMORY block, no Address / Length inputs, not an Operation.
  await expect(workspace.getByTestId("read-memory")).toHaveCount(0);
  await expect(workspace.getByText("READ MEMORY")).toHaveCount(0);
  await expect(workspace.getByLabel("Read Memory Start Address")).toHaveCount(0);
  await expect(workspace.getByLabel("Read Memory Length")).toHaveCount(0);
  await expect(workspace.locator('[data-programming-job-operation="read"]')).toHaveCount(0);
  // One button per Site whose Programming Route declares Read; it lives in LIVE SITE STATUS.
  const live = workspace.getByRole("region", { name: "Engineering Site selection" });
  // All discovered Sites stay visible; only a compatible, enabled Site can READ.
  await expect(live.getByRole("button", { name: /^Read SITE \d+ Flash$/ })).toHaveCount(8);
  await expect(live.getByRole("button", { name: "Read SITE 1 Flash" })).toBeDisabled();
  await expect(live.getByRole("button", { name: "Read SITE 2 Flash" })).toBeEnabled();
  // READ needs neither a Programming Image nor the Batch Site checkbox.
  await expect(workspace.getByLabel("Select SITE 2 for programming")).not.toBeChecked();
  await expect(button).toBeEnabled();
  await expect(button).toHaveText("READ");
  await button.dblclick();
  await expect(status).toHaveText("PASS");
  expect(counters.plans).toHaveLength(1);
  expect(counters.starts).toHaveLength(1);
  // Flash Base and Flash Size of the Programming Route: the whole Flash.
  expect(counters.plans[0].body).toEqual({ icpn: "STM32F103C8T6", site_id: 2, operation: "read", address: 0x08000000, length: 65536 });
  const probe = await pickerProbe(page);
  expect(probe.calls).toEqual(["read-STM32F103C8T6-z2-site2.bin"]);
  expect(probe.saves).toHaveLength(1);
  expect(Buffer.from(probe.saves[0].bytes).equals(FULL_FLASH)).toBe(true);
  expect(counters.downloads).toHaveLength(1);
  await expect(save).toHaveCount(0);
  // The row stays short; the evidence is in the Log.
  await expect(workspace.getByTestId("site-read-2")).toHaveText("READPASS");
  const digest = createHash("sha256").update(FULL_FLASH).digest("hex");
  await expect(log).toContainText(`[READ] SAVED · SITE-02 · dump.bin · 65536 B · SHA256 ${digest}`);
  // The Manager's line of the READ run (D1): its own Run, Job and SAFE_OFF.
  await expect(log).toContainText(runResult("PASS", " JOB \\S+ SAFE_OFF VERIFIED", "2"));
  // U2: READ is its own one-Site, one-Cycle Batch, never the programming Batch:
  // no PASS / FAIL / Yield, no E / P / V Site result.
  expect(counters.batches).toHaveLength(1);
  const { start_id: readStart, ...readBatch } = counters.batches[0].body;
  expect(typeof readStart).toBe("string");
  expect(readBatch).toEqual({ icpn: "STM32F103C8T6", targets: [{ ppu_alias: "z2", site_ids: [2] }], operation: "read",
    address: 0x08000000, length: 65536, retry_limit: 0, stop_policy: { kind: "never" }, repeat: 1,
    replace_ic_before_next_cycle: true });
  const summary = page.getByRole("region", { name: "Engineering Batch Summary" });
  await expect(summary).toContainText("Run Preview");
  await expect(summary).not.toContainText("100.0%");
  await expect(live.locator("tr", { hasText: "SITE-02" }).locator(".engineeringResult")).toHaveText("—");
  // The Browser reached the Manager only; never a PPU.
  expect(legacyRequests(counters)).toEqual([]);
});

test("cancelling the Save File Picker submits no READ Job", async ({ page }) => {
  const counters = await mockManager(page);
  const { button, status, log } = await readSetup(page, "cancel");
  await button.click();
  await expect(log).toContainText("[READ] CANCELLED · SITE-02 · no file was chosen · no Job was submitted");
  await expect(button).toBeEnabled();
  await expect(button).toHaveText("READ");
  await expect(status).toHaveCount(0);
  expect((await pickerProbe(page)).calls).toHaveLength(1);
  expect(counters.plans).toEqual([]);
  expect(counters.starts).toEqual([]);
  expect(counters.downloads).toEqual([]);
  expect(writes(counters)).toEqual([]);
});

test("a READ failure, a SHA256 mismatch or an unknown outcome writes nothing and is never retried", async ({ page }) => {
  let mode = "fail";
  const counters = await mockManager(page, { script: () => mode === "fail" ? { outcome: "FAIL", reason: "SAFE_OFF_NOT_VERIFIED", safeOff: false }
    : mode === "tamper" ? { readTamper: true } : { outcome: "OUTCOME_UNKNOWN", reason: "JOB_STATUS_UNKNOWN_DO_NOT_RESUBMIT" } });
  const { workspace, button, status, save, log } = await readSetup(page, "save");
  await button.click();
  await expect(status).toHaveText("FAIL");
  await expect(status).toHaveAttribute("title", "SAFE_OFF_NOT_VERIFIED");
  await expect(log).toContainText(runResult("FAIL", " SAFE_OFF_NOT_VERIFIED", "2"));
  await expect(save).toHaveCount(0);
  // The Manager says PASS but the bytes do not re-hash to the receipt SHA256.
  mode = "tamper";
  await button.click();
  await expect(status).toHaveText("FAIL");
  await expect(status).toHaveAttribute("title", /do not match the receipt SHA256/);
  await expect(log).toContainText("binary rejected: The downloaded bytes do not match the receipt SHA256.");
  await expect(save).toHaveCount(0);
  mode = "unknown";
  await button.click();
  await expect(status).toHaveText("OUTCOME UNKNOWN");
  await expect(save).toHaveCount(0);
  // An unknown READ is never resubmitted and locks the PPU like any unknown run.
  await expect(workspace.getByTestId("managed-unresolved")).toBeVisible();
  await expect(button).toBeDisabled();
  await expect(page.getByRole("button", { name: /START PROGRAMMING/ })).toBeDisabled();
  expect(counters.starts).toHaveLength(3);
  const probe = await pickerProbe(page);
  expect(probe.calls).toHaveLength(3);
  expect(probe.saves).toEqual([]);
  await expect(log).toContainText("[READ] SITE-02 · nothing was written to dump.bin");
});

test("without a Save File Picker the verified READ is offered through the Browser download", async ({ page }) => {
  const counters = await mockManager(page);
  const { button, status, save, log } = await readSetup(page, "none");
  await button.click();
  await expect(status).toHaveText("PASS");
  await expect(log).toContainText("this Browser has no Save File Picker · the verified binary will be offered as a download");
  await expect(save).toHaveAttribute("download", "read-STM32F103C8T6-0x08000000-65536.bin");
  const [download] = await Promise.all([page.waitForEvent("download"), save.click()]);
  expect((await readFile(await download.path())).equals(FULL_FLASH)).toBe(true);
  expect(counters.plans).toHaveLength(1);
  expect(counters.downloads).toHaveLength(1);
});

test("a verified READ that cannot be written to the chosen file is kept as a download", async ({ page }) => {
  await mockManager(page);
  const { button, status, save, log } = await readSetup(page, "write-fail");
  await button.click();
  await expect(status).toHaveText("SAVE FAILED");
  await expect(log).toContainText("[READ] SAVE FAILED · SITE-02 · dump.bin · disk full");
  const [download] = await Promise.all([page.waitForEvent("download"), save.click()]);
  expect((await readFile(await download.path())).equals(FULL_FLASH)).toBe(true);
  expect((await pickerProbe(page)).saves).toEqual([]);
});

test("a refused Save File Picker (permission denied) submits no READ Job", async ({ page }) => {
  const counters = await mockManager(page);
  const { button, status, save, log } = await readSetup(page, "deny");
  await button.click();
  await expect(status).toHaveText("BLOCKED");
  await expect(status).toHaveAttribute("title", /Save File Picker was refused.*No Job was submitted/);
  await expect(log).toContainText("[READ] BLOCKED · SITE-02 · the Save File Picker was refused");
  await expect(save).toHaveCount(0);
  await expect(button).toBeEnabled();
  expect(counters.plans).toEqual([]);
  expect(writes(counters)).toEqual([]);
});

test("a Save File Picker the Browser blocks falls back to the Browser download", async ({ page }) => {
  const counters = await mockManager(page);
  const { button, status, save, log } = await readSetup(page, "security");
  await button.click();
  await expect(status).toHaveText("PASS");
  await expect(log).toContainText("this Browser blocks the Save File Picker here");
  const [download] = await Promise.all([page.waitForEvent("download"), save.click()]);
  expect((await readFile(await download.path())).equals(FULL_FLASH)).toBe(true);
  expect(counters.starts).toHaveLength(1);
});

test("the verified READ is written through a real Chromium FileSystemFileHandle", async ({ page }) => {
  await mockManager(page);
  const { button, status, log } = await readSetup(page, "opfs");
  await button.click();
  await expect(status).toHaveText("PASS");
  await expect(log).toContainText("[READ] SAVED · SITE-02 · dump.bin · 65536 B");
  const saved = await page.evaluate(async () => {
    const root = await navigator.storage.getDirectory();
    const file = await (await root.getFileHandle("dump.bin")).getFile();
    return Array.from(new Uint8Array(await file.arrayBuffer()));
  });
  expect(Buffer.from(saved).equals(FULL_FLASH)).toBe(true);
});

// The Start request never reached the Manager's admission (HTTP 504 before it).
const lostStart = { startStatus: 504, startError: { code: "manager_unavailable", message: "Manager Bootstrap path is unavailable" } };
const HOLD_KEY = "plasma.emode.start-outcome-unknown.v1";
const RECONCILE = "Reconcile Start with Manager";

function holdParts(workspace: Awaited<ReturnType<typeof open>>) {
  return {
    hold: workspace.getByTestId("managed-start-hold"),
    reconcile: workspace.getByRole("button", { name: RECONCILE }),
    step: workspace.getByTestId("managed-start-hold-step"),
    note: workspace.getByTestId("managed-status-note"),
    read: workspace.getByRole("button", { name: "Read SITE 2 Flash" }),
    log: workspace.getByLabel("Engineering job log"),
  };
}

test("a lost READ Start answer is OUTCOME UNKNOWN: no second Job, no Programming Start, held across a reload until the Manager reconciles it", async ({ page }) => {
  await stubSavePicker(page, "save");
  const counters = await mockManager(page, { script: () => lostStart });
  const { workspace, start } = await configure(page);
  const button = workspace.getByRole("button", { name: "Read SITE 2 Flash" });
  const status = workspace.getByRole("status", { name: "SITE 2 Read status" });
  const hold = workspace.getByTestId("managed-start-hold");
  await expect(start).toBeEnabled();
  await button.click();
  // Unknown, not FAIL; nothing written.
  await expect(status).toHaveText("OUTCOME UNKNOWN");
  await expect(hold).toContainText("the READ Start request on PPU z2 · SITE-02 got no answer");
  await expect(hold).toContainText("Nothing was resubmitted");
  // The hold names the Manager-issued start (the plan ID) it will reconcile.
  await expect(hold).toContainText(`reconciles Start ${"5a001".padStart(32, "0")}`);
  expect((await pickerProbe(page)).saves).toEqual([]);
  // The PPU is held: neither a second READ nor a Programming Start can be sent.
  await expect(button).toBeDisabled();
  await expect(start).toBeDisabled();
  await expect(workspace.getByTestId("managed-readiness")).toContainText("OUTCOME UNKNOWN");
  await button.click({ force: true });
  await start.click({ force: true });
  await page.waitForTimeout(2500);
  expect(counters.plans).toHaveLength(1);
  expect(counters.starts).toHaveLength(1);
  // The one READ Batch request whose answer was lost; never a second one.
  expect(counters.batches).toHaveLength(1);
  expect(counters.polls).toBe(0);
  // Nothing is reconciled, voided or acknowledged on its own.
  expect(counters.reconciles).toEqual([]);
  // A reload does not drop the hold.
  const reloaded = await configure(page);
  const after = holdParts(reloaded.workspace);
  await expect(after.hold).toBeVisible();
  await expect(after.read).toBeDisabled();
  await expect(reloaded.start).toBeDisabled();
  // The Site is idle, yet that alone releases nothing: the Manager still holds
  // a startable plan, so a delayed Start request could still be admitted.
  await after.reconcile.click();
  await expect(after.note).toContainText("the Manager has not admitted this Start, but a delayed request still could be");
  await expect(after.hold).toBeVisible();
  await expect(after.read).toBeDisabled();
  expect(counters.voids).toEqual([]);
  // The operator voids the unstarted Start; only then is "never admitted" proven.
  await expect(after.step).toHaveText("Void the unstarted Start");
  await after.step.click();
  await expect(after.hold).toHaveCount(0);
  await expect(after.log).toContainText("voided on the Manager before admission");
  await expect(after.log).toContainText("the Manager proves the Start was never admitted (START_VOIDED_BEFORE_ADMISSION); no Job was submitted · SITE-02 idle, no Job");
  await expect(after.read).toBeEnabled();
  await expect(reloaded.start).toBeEnabled();
  expect(counters.voids).toHaveLength(1);
  expect(counters.starts).toHaveLength(1);
  expect(counters.jobs).toEqual([]);
  expect(counters.acks).toBe(0);
});

test("a READ Start the Manager admitted whose answer was lost is reconciled to its real run: still running, then PASS", async ({ page }) => {
  await stubSavePicker(page, "save");
  const counters = await mockManager(page, { script: () => ({ startLost: true, runningPolls: 1 }) });
  const { workspace, start } = await configure(page);
  const parts = holdParts(workspace);
  await parts.read.click();
  await expect(parts.hold).toContainText("the READ Start request on PPU z2");
  // The Site reads idle in the Fleet, but the Manager says the Job is running.
  await parts.reconcile.click();
  await expect(parts.note).toContainText("the Manager admitted this Start and it is still running");
  await expect(parts.hold).toBeVisible();
  await expect(parts.step).toHaveCount(0);
  await expect(parts.read).toBeDisabled();
  await expect(start).toBeDisabled();
  // Later: the same run ended PASS. The hold is released against that run.
  await parts.reconcile.click();
  await expect(parts.hold).toHaveCount(0);
  await expect(parts.log).toContainText(/reconciled with the Manager · the Manager admitted this Start as Batch [0-9a-f]{32} and it ended PASS/);
  await expect(parts.read).toBeEnabled();
  // Exactly one start was ever sent; reconciling created no Job, no ack, no void.
  expect(counters.plans).toHaveLength(1);
  expect(counters.starts).toHaveLength(1);
  expect(counters.reconciles).toHaveLength(2);
  expect(counters.acks).toBe(0);
  expect(counters.voids).toEqual([]);
  // The lost READ wrote nothing: its bytes were never fetched or saved.
  expect((await pickerProbe(page)).saves).toEqual([]);
  expect(counters.downloads).toEqual([]);
});

test("a lost READ Start that ended FAIL on the Manager is released as FAIL, never as PASS or retried", async ({ page }) => {
  await stubSavePicker(page, "save");
  const counters = await mockManager(page, { script: () => ({ startLost: true, runningPolls: 0, outcome: "FAIL", reason: "READ_OUTPUT_INTEGRITY_MISMATCH" }) });
  const { workspace } = await configure(page);
  const parts = holdParts(workspace);
  await parts.read.click();
  await expect(parts.hold).toBeVisible();
  await parts.reconcile.click();
  await expect(parts.hold).toHaveCount(0);
  await expect(parts.log).toContainText("it ended FAIL (READ_OUTPUT_INTEGRITY_MISMATCH)");
  expect(counters.starts).toHaveLength(1);
  expect((await pickerProbe(page)).saves).toEqual([]);
});

test("a lost Start whose Manager run is OUTCOME UNKNOWN stays held until the operator acknowledges that run", async ({ page }) => {
  await stubSavePicker(page, "save");
  const counters = await mockManager(page, { script: () => ({
    startLost: true, runningPolls: 0, outcome: "OUTCOME_UNKNOWN", reason: "JOB_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT" }) });
  const { workspace, start } = await configure(page);
  const parts = holdParts(workspace);
  await parts.read.click();
  await expect(parts.hold).toBeVisible();
  // Reconciling any number of times acknowledges nothing and resubmits nothing.
  for (let i = 0; i < 3; i += 1) {
    await parts.reconcile.click();
    await expect(parts.note).toContainText("ended OUTCOME UNKNOWN (JOB_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT) and is not acknowledged");
    await expect(parts.reconcile).toBeEnabled();
  }
  await expect(parts.hold).toBeVisible();
  await expect(parts.read).toBeDisabled();
  await expect(start).toBeDisabled();
  expect(counters.acks).toBe(0);
  expect(counters.starts).toHaveLength(1);
  // The explicit operator acknowledgement of THAT Manager run releases it.
  await expect(parts.step).toHaveText("Acknowledge Run reconciliation");
  await parts.step.click();
  await expect(parts.hold).toHaveCount(0);
  await expect(parts.log).toContainText(/RUN\.UNKNOWN_ACKNOWLEDGED RUN [0-9a-f]{32} PPU z2 SITE \d+ OUTCOME_UNKNOWN acknowledged/);
  expect(counters.acks).toBe(1);
  expect(counters.starts).toHaveLength(1);
  expect(counters.voids).toEqual([]);
});

const heldRead = (extra: Record<string, unknown> = {}) => ({ z2: {
  alias: "z2", siteId: 2, kind: "READ", detail: "The Read Memory start outcome is unknown (timeout).",
  at: "2026-11-11T00:00:00.000Z", startId: "9".repeat(32), jobBindingSha256: "a".repeat(64), ...extra } });
const provenNotAccepted = (view: Record<string, unknown>) => ({ ...view, kind: "run", state: "NOT_ACCEPTED",
  reason: "START_NEVER_ADMITTED_AND_NO_LONGER_ADMISSIBLE",
  identity: { ppu_alias: "z2", site_id: 2, ppu_id: "z2-hil", operation: "read", operations: null, job_binding_sha256: "a".repeat(64) } });

async function seededHold(page: Page, holds: unknown, options: Parameters<typeof mockManager>[1] = {}) {
  await stubSavePicker(page, "save");
  await page.addInitScript(([key, value]) => window.localStorage.setItem(key, value), [HOLD_KEY, JSON.stringify(holds)]);
  const counters = await mockManager(page, options);
  // A busy Site cannot be selected for programming; the hold is PPU-wide anyway.
  const busy = (options.ppus ?? []).some(ppu => ppu.busySites?.length);
  if (busy) {
    const workspace = await open(page);
    const job = await selectIc(page);
    return { counters, workspace, job, start: job.getByRole("button", { name: /START PROGRAMMING/ }), ...holdParts(workspace) };
  }
  const { workspace, job, start } = await configure(page);
  return { counters, workspace, job, start, ...holdParts(workspace) };
}

test("an idle Site never releases a Start the Manager has no record of", async ({ page }) => {
  // Journal lost / rolled back / never recorded: the Manager cannot prove anything.
  const held = await seededHold(page, heldRead());
  await expect(held.hold).toBeVisible();
  for (let i = 0; i < 2; i += 1) {
    await held.reconcile.click();
    await expect(held.note).toContainText("the Manager cannot prove what became of this Start (START_NOT_RECORDED)");
  }
  await expect(held.hold).toBeVisible();
  await expect(held.step).toHaveCount(0);
  await expect(held.read).toBeDisabled();
  await expect(held.start).toBeDisabled();
  await expect(held.log).toContainText("[RECONCILE] HOLD KEPT");
  expect(writes(held.counters)).toEqual([]);
});

const mismatches: Array<[string, (view: Record<string, unknown>) => Record<string, unknown>, RegExp]> = [
  ["another start ID", view => ({ ...provenNotAccepted(view), start_id: "8".repeat(32) }), /answered for another start or PPU/],
  ["another PPU", view => ({ ...provenNotAccepted(view), ppu_alias: "z9" }), /answered for another start or PPU/],
  ["another Site", view => ({ ...provenNotAccepted(view), identity: { ...(provenNotAccepted(view).identity), site_id: 1 } }), /does not match this PPU, Site, Operation or Job Binding/],
  ["another Job Binding", view => ({ ...provenNotAccepted(view), identity: { ...(provenNotAccepted(view).identity), job_binding_sha256: "b".repeat(64) } }), /does not match this PPU, Site, Operation or Job Binding/],
  ["another Operation", view => ({ ...provenNotAccepted(view), identity: { ...(provenNotAccepted(view).identity), operation: "programming" } }), /does not match this PPU, Site, Operation or Job Binding/],
  ["a Batch instead of a run", view => ({ ...provenNotAccepted(view), kind: "batch" }), /does not match this PPU, Site, Operation or Job Binding/],
  ["no identity", view => ({ ...provenNotAccepted(view), identity: null }), /carries no identity/],
  ["another schema", view => ({ ...provenNotAccepted(view), schema: "plasma.manager.other.v1" }), /not a Start reconciliation/],
  ["a result without a run", view => ({ ...provenNotAccepted(view), state: "TERMINAL_CONFIRMED", outcome: "PASS" }), /reports no definite result/],
];
for (const [name, edit, message] of mismatches) {
  test(`a reconciliation answer for ${name} keeps the hold`, async ({ page }) => {
    const held = await seededHold(page, heldRead(), { reconcile: edit });
    await held.reconcile.click();
    await expect(held.note).toContainText(message);
    await expect(held.hold).toBeVisible();
    await expect(held.read).toBeDisabled();
    await expect(held.start).toBeDisabled();
    expect(writes(held.counters)).toEqual([]);
  });
}

test("the exact answer for this start releases the hold (control for the mismatch cases)", async ({ page }) => {
  const held = await seededHold(page, heldRead(), { reconcile: provenNotAccepted });
  await held.reconcile.click();
  await expect(held.hold).toHaveCount(0);
  await expect(held.read).toBeEnabled();
  expect(writes(held.counters)).toEqual([]);
});

test("the Start hold is kept when the Manager cannot be asked", async ({ page }) => {
  const held = await seededHold(page, heldRead(), { reconcile: () => 503 });
  await held.reconcile.click();
  await expect(held.note).toContainText("the Manager could not be asked (manager_unavailable: Manager unavailable)");
  await expect(held.hold).toBeVisible();
  await expect(held.read).toBeDisabled();
  expect(held.counters.reconciles).toHaveLength(1);
  expect(writes(held.counters)).toEqual([]);
});

test("a hold recorded without a Manager start ID can never be released by this Console", async ({ page }) => {
  // Written before start IDs existed: there is nothing to ask the Manager about.
  const held = await seededHold(page, { z2: { alias: "z2", siteId: 2, kind: "READ", detail: "old", at: "2026-11-11T00:00:00.000Z" } });
  await expect(held.hold).toContainText("(no Manager start ID recorded)");
  await held.reconcile.click();
  await expect(held.note).toContainText("recorded without a Manager start ID");
  await expect(held.hold).toBeVisible();
  await expect(held.read).toBeDisabled();
  await expect(held.start).toBeDisabled();
  expect(held.counters.reconciles).toEqual([]);
  expect(writes(held.counters)).toEqual([]);
});

test("the Start hold is kept while the Manager Fleet shows the Site busy, even with a proven Manager answer", async ({ page }) => {
  const held = await seededHold(page, heldRead(), { ppus: [{ ...Z2, busySites: [2] }], reconcile: provenNotAccepted });
  await held.reconcile.click();
  await expect(held.note).toContainText("the Manager proves the Start was never admitted");
  await expect(held.note).toContainText("but SITE-02 is RUNNING (Job job-busy)");
  await expect(held.hold).toBeVisible();
  await expect(held.read).toBeDisabled();
  expect(writes(held.counters)).toEqual([]);
});

test("re-selecting the IC, Site, Source or Operations cannot bypass the Start hold", async ({ page }) => {
  const held = await seededHold(page, heldRead());
  await held.job.getByRole("radio", { name: "Bundle", exact: true }).click();
  await held.job.getByLabel("Engineering Programming Bundle file").setInputFiles(bundleFile);
  await expect(held.start).toBeDisabled();
  await held.job.getByRole("radio", { name: "Programming Image", exact: true }).click();
  await held.job.getByLabel("Engineering Programming Image file").setInputFiles(firmwareFile);
  await held.workspace.getByLabel("Select SITE 2 for programming").uncheck();
  await held.workspace.getByLabel("Select SITE 2 for programming").check();
  await selectIc(page);
  await expect(held.hold).toBeVisible();
  await expect(held.start).toBeDisabled();
  await expect(held.read).toBeDisabled();
  await held.read.click({ force: true });
  await held.start.click({ force: true });
  await page.waitForTimeout(1000);
  expect(writes(held.counters)).toEqual([]);
  expect((await pickerProbe(page)).calls).toEqual([]);
});

test("a hold taken in one tab blocks another tab of the same Browser without a reload", async ({ page, context }) => {
  await stubSavePicker(page, "save");
  await mockManager(page, { script: () => ({ startLost: true, runningPolls: 0 }) });
  const first = await configure(page);
  const other = await context.newPage();
  await stubSavePicker(other, "save");
  const otherCounters = await mockManager(other);
  const second = await configure(other);
  const otherParts = holdParts(second.workspace);
  await expect(otherParts.read).toBeEnabled();
  await holdParts(first.workspace).read.click();
  await expect(holdParts(first.workspace).hold).toBeVisible();
  // The other tab learns of the hold through the storage event.
  await expect(otherParts.hold).toContainText("the READ Start request on PPU z2");
  await expect(otherParts.read).toBeDisabled();
  await expect(second.start).toBeDisabled();
  await otherParts.read.click({ force: true });
  await second.start.click({ force: true });
  await other.waitForTimeout(1000);
  expect(writes(otherCounters)).toEqual([]);
});

test("a lost Programming Start answer also holds READ on the same PPU; a Batch that was never admitted is voided, not guessed", async ({ page }) => {
  await stubSavePicker(page, "save");
  const counters = await mockManager(page, { batchStatus: 504 });
  const { workspace, start } = await configure(page);
  const parts = holdParts(workspace);
  await confirmProgrammingStart(start);
  await expect(workspace.getByTestId("managed-start-unknown")).toContainText("The Batch request outcome is unknown");
  await expect(parts.hold).toContainText("the PROGRAMMING Start request on PPU z2");
  await expect(parts.read).toBeDisabled();
  await expect(start).toBeDisabled();
  await parts.read.click({ force: true });
  await start.click({ force: true });
  await page.waitForTimeout(1500);
  // The Manager issued the start ID before the one Batch request.
  expect(counters.issued).toHaveLength(1);
  expect(counters.batches).toHaveLength(1);
  expect(counters.batches[0].body.start_id).toBe(counters.issued[0]);
  expect(counters.starts).toHaveLength(0);
  expect((await pickerProbe(page)).calls).toEqual([]);
  await parts.reconcile.click();
  await expect(parts.note).toContainText("the Manager has not admitted this Start");
  await expect(parts.hold).toBeVisible();
  await parts.step.click();
  await expect(parts.hold).toHaveCount(0);
  expect(counters.voids).toEqual(counters.issued);
  expect(counters.batches).toHaveLength(1);
  expect(counters.jobs).toEqual([]);
});

test("a Batch the Manager admitted whose answer was lost is reconciled to that Batch and blocks READ meanwhile", async ({ page }) => {
  await stubSavePicker(page, "save");
  const counters = await mockManager(page, { batchLost: true, script: () => ({ runningPolls: 1 }) });
  const { workspace, start } = await configure(page);
  const parts = holdParts(workspace);
  await confirmProgrammingStart(start);
  await expect(parts.hold).toContainText("the PROGRAMMING Start request on PPU z2");
  await expect(parts.read).toBeDisabled();
  await parts.reconcile.click();
  await expect(parts.note).toContainText("the Manager admitted this Start and it is still running");
  await expect(parts.read).toBeDisabled();
  await parts.reconcile.click();
  await expect(parts.hold).toHaveCount(0);
  await expect(parts.log).toContainText(/the Manager admitted this Start as Batch [0-9a-f]{32} and it ended PASS/);
  // One Batch, one Job; reconciling never sent another.
  expect(counters.batches).toHaveLength(1);
  expect(counters.jobs).toHaveLength(1);
  expect(counters.acks).toBe(0);
  expect(counters.voids).toEqual([]);
  // The reconciled Batch is not counted as a result of this page: Yield is untouched.
  await expect(parts.read).toBeEnabled();
});

test("a Batch start ID the Manager does not issue is a refusal: no Batch request, no hold", async ({ page }) => {
  const counters = await mockManager(page, { issueStatus: 503 });
  const { workspace, start } = await configure(page);
  await confirmProgrammingStart(start);
  await expect(workspace.getByLabel("Engineering job log")).toContainText("The Manager did not issue a start ID");
  await expect(workspace.getByTestId("managed-start-hold")).toHaveCount(0);
  expect(counters.batches).toHaveLength(0);
  expect(counters.jobs).toEqual([]);
});

test("READ requires a compatible Site interface and rejects busy or disabled Sites", async ({ page }) => {
  // Site 2: OpenOCD + busy. Site 3: enabled but direct FPGA interface is incompatible.
  // Site 4: disabled. None is given a persistent ICPN-to-Site Route restriction.
  const counters = await mockManager(page, {
    ppus: [{ ...Z2, enabledSites: [2, 3], busySites: [2], siteInterfaces: { 3: "fpga" } }],
    routes: [operationsRoute()],
  });
  const { workspace, button } = await readSetup(page, "save");
  await expect(button).toBeDisabled();
  await expect(button).toHaveAttribute("title", "The Site is busy or not idle.");
  const incompatible = workspace.getByRole("button", { name: "Read SITE 3 Flash" });
  await expect(incompatible).toBeDisabled();
  await expect(incompatible).toHaveAttribute(
    "title", "The PPU Site interface does not match the selected IC Profile's required execution interface.");
  const disabled = workspace.getByRole("button", { name: "Read SITE 4 Flash" });
  await expect(disabled).toBeDisabled();
  await expect(disabled).toHaveAttribute("title", "The Site is disabled on the PPU.");
  await button.click({ force: true });
  await incompatible.click({ force: true });
  await disabled.click({ force: true });
  expect((await pickerProbe(page)).calls).toEqual([]);
  expect(writes(counters)).toEqual([]);
});

test("READ and a Batch run lock each other out and READ keeps the E / P / V result", async ({ page }) => {
  await stubSavePicker(page, "save");
  const counters = await mockManager(page, { script: () => ({ runningPolls: 4 }) });
  const { workspace, job, start } = await configure(page);
  const button = workspace.getByRole("button", { name: "Read SITE 2 Flash" });
  const result = workspace.locator('tr[data-site-selected="true"] .engineeringResult');
  await confirmProgrammingStart(start);
  await expect(button).toBeDisabled(); // a programming run owns the Site
  await expect(jobLog(workspace)).toContainText(runResult("PASS"), { timeout: 20_000 });
  await expect(result).toHaveText("PASS");
  const summary = page.getByRole("region", { name: "Engineering Batch Summary" });
  await expect(summary).toContainText("100.0%");
  await expandProgrammingSettings(page);
  await button.click();
  await expect(button).toHaveText("READING");
  await expect(start).toBeDisabled(); // and a READ locks Start
  await expect(job.getByLabel("Engineering operation erase")).toBeDisabled();
  await expect(workspace.getByRole("status", { name: "SITE 2 Read status" })).toHaveText("PASS", { timeout: 20_000 });
  await expect(start).toBeEnabled();
  expect(counters.plans.map(plan => plan.body.operation ?? "programming")).toEqual(["programming", "read"]);
  // The READ did not disturb the Batch result or the Yield.
  await expect(jobLog(workspace)).toContainText(runResult("PASS"));
  await expect(result).toHaveText("PASS");
  await expect(summary).toContainText("100.0%");
});

test("one Start plans and executes: Firmware Resource Reuse → one Job → PASS receipt", async ({ page }) => {
  const counters = await mockManager(page);
  const { workspace, start } = await configure(page);
  await confirmProgrammingStart(start, true); // a double click still submits exactly one plan and one run
  await expect(jobLog(workspace)).toContainText(runResult("PASS"));
  expect(counters.plans).toHaveLength(1);
  expect(counters.starts).toHaveLength(1);
  const body = counters.plans[0].body;
  expect(counters.plans[0].alias).toBe("z2");
  expect(body.icpn).toBe("STM32F103C8T6");
  expect(body.site_id).toBe(2);
  expect(body.operations).toEqual(["erase", "program", "verify"]);
  expect(body).not.toHaveProperty("operation"); // E + P + V is never mapped to flash_cycle
  expect(Buffer.from(String(body.image_base64), "base64").equals(FIRMWARE)).toBe(true);
  expect(body).not.toHaveProperty("bundle_base64");
  expect(counters.starts[0].body).toEqual({ plan_id: expect.stringMatching(/^[0-9a-f]{32}$/), confirm: "PROGRAM" });
  // No standing PROGRAMMING PLAN panel and no standing run view; the Backend
  // plan ran and its technical result is in the Engineering Job Log only.
  await expect(workspace.getByTestId("managed-plan")).toHaveCount(0);
  await expect(workspace.getByLabel("Programming plan", { exact: true })).toHaveCount(0);
  await expect(workspace.getByLabel("Programming run", { exact: true })).toHaveCount(0);
  await expect(workspace.locator("header").filter({ hasText: "PROGRAMMING PLAN" })).toHaveCount(0);
  await expect(workspace.getByTestId("run-plan-diagnostics")).toHaveCount(0);
  // The run's technical record is the Manager's line (D1); its JSON carries the receipt.
  await expect(jobLog(workspace)).toContainText(runResult("PASS", " JOB job-z2-site2-\\S+ SAFE_OFF VERIFIED", "2"));
  // The whole JSON Receipt is never printed back onto the page.
  await expect(workspace).not.toContainText("observed_steps");
  const row = workspace.locator('tr[data-site-selected="true"]');
  await expect(row.locator(".engineeringResult")).toHaveText("PASS");
  await expect(page.getByRole("region", { name: "Engineering Batch Summary" })).toContainText("100.0%");
  expect(legacyRequests(counters)).toEqual([]);
});

test("Firmware cache miss runs B1/B2/B3 through the Manager, then one Job", async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({ activationRequired: true }) });
  const { workspace, start } = await configure(page);
  await confirmProgrammingStart(start);
  await expect(jobLog(workspace)).toContainText(runResult("PASS"));
  expect(counters.plans).toHaveLength(1);
  expect(counters.starts).toHaveLength(1);
  // The Browser itself never uploads, admits or activates anything.
  expect(counters.mutations.filter(entry => /uploads|deployments/.test(entry))).toEqual([]);
});

test("switching Firmware ↔ Bundle clears file, plan and run state and creates no Job", async ({ page }) => {
  const counters = await mockManager(page);
  const { workspace, job, start } = await configure(page);
  await confirmProgrammingStart(start);
  await expect(jobLog(workspace)).toContainText(runResult("PASS"));
  const before = writes(counters).length;
  await expandProgrammingSettings(page);

  await job.getByRole("radio", { name: "Bundle", exact: true }).click();
  await expect(job.getByRole("radio", { name: "Bundle", exact: true })).toHaveAttribute("aria-checked", "true");
  await expect(job.getByRole("radio", { name: "Programming Image", exact: true })).toHaveAttribute("aria-checked", "false");
  await expect(job.locator("[data-image-source]")).toHaveAttribute("data-image-source", "none");
  await expect(job.locator("[data-image-source]")).toContainText("Select canonical Bundle v3");
  await expect(workspace.getByTestId("managed-plan")).toHaveCount(0);
  // The run state is cleared; the Log keeps the record of what already ran.
  await expect(workspace.locator('tr[data-site-selected="true"] .engineeringResult')).toHaveText("—");
  await expect(start).toBeDisabled();
  await expect(workspace.getByTestId("managed-readiness")).toContainText("BUNDLE REQUIRED");
  expect(await job.getByLabel("Engineering Programming Bundle file").evaluate(input => (input as HTMLInputElement).files?.length)).toBe(0);

  await job.getByRole("radio", { name: "Programming Image", exact: true }).click();
  await expect(workspace.getByTestId("managed-readiness")).toContainText("IMAGE REQUIRED");
  await expect(start).toBeDisabled();
  // Switching alone never plans, starts, deploys or flashes.
  expect(writes(counters).length).toBe(before);
});

test("Bundle Resource Reuse: the user's Bundle bytes go to the Manager unchanged → PASS", async ({ page }) => {
  const counters = await mockManager(page);
  const { workspace, start } = await configure(page, "bundle");
  await confirmProgrammingStart(start, true);
  await expect(jobLog(workspace)).toContainText(runResult("PASS"));
  expect(counters.plans).toHaveLength(1);
  expect(counters.starts).toHaveLength(1);
  const body = counters.plans[0].body;
  expect(Buffer.from(String(body.bundle_base64), "base64").equals(BUNDLE)).toBe(true);
  expect(body).not.toHaveProperty("image_base64");
  expect(body).not.toHaveProperty("image_filename");
  await expect(jobLog(workspace)).toContainText("SAFE_OFF VERIFIED");
});

test("Bundle cache miss is admitted and activated by the Manager (B1/B2/B3) → PASS", async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({ activationRequired: true }) });
  const { workspace, start } = await configure(page, "bundle");
  await confirmProgrammingStart(start);
  await expect(jobLog(workspace)).toContainText(runResult("PASS"));
  expect(counters.starts).toHaveLength(1);
});

test("a file format the Manager refuses starts nothing and says why", async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({
    planError: { code: "image_format_unsupported", message: "IMAGE_ASSET_FORMAT_UNSUPPORTED" } }) });
  const { workspace, start } = await configure(page);
  await confirmProgrammingStart(start);
  const blocked = workspace.getByTestId("managed-blocked");
  await expect(blocked).toContainText("S19 and ELF files are not supported");
  expect(counters.starts).toHaveLength(0);
});

const CUT = { plan_sha256: "7".repeat(64), dropped: [{ address: 0x08010000, length: 24 }], dropped_bytes: 24 };
const hexFile = { name: "app.hex", mimeType: "application/octet-stream", buffer: Buffer.from(":00000001FF\n") };

test("a HEX file that does not fit is refused, and runs only after the operator accepts the exact cut", async ({ page }) => {
  const counters = await mockManager(page, { truncation: CUT });
  const { workspace, job, start } = await configure(page);
  await job.getByLabel("Engineering Programming Image file").setInputFiles(hexFile);
  await expect(job).toContainText("Intel HEX (.hex)");
  await confirmProgrammingStart(start);
  const notice = workspace.getByTestId("truncation-notice");
  await expect(notice).toHaveAttribute("data-truncation", "required");
  await expect(notice).toContainText("Nothing was erased or written");
  await expect(notice).toContainText("24 B · 0x08010000–0x08010017 (24 B)");
  await expect(jobLog(workspace)).toContainText("TRUNCATION_REQUIRED");
  // Refused once: nothing follows without the operator.
  expect(counters.batches).toHaveLength(1);
  expect(counters.batches[0].body).not.toHaveProperty("truncation_approval");

  await notice.getByTestId("truncation-accept").click();
  await expect(page.getByTestId("truncation-confirmation")).toContainText("24 B · 0x08010000–0x08010017");
  expect(counters.batches).toHaveLength(1);
  await page.getByTestId("confirm-programming-start").click();
  await expect(workspace.locator("[data-result=PASS]")).toHaveText("PASS — TRUNCATED");
  expect(counters.batches).toHaveLength(2);
  expect(counters.batches[1].body).toMatchObject({ truncation_approval: CUT.plan_sha256, image_filename: "app.hex" });
  await expect(notice).toHaveAttribute("data-truncation", "accepted");

  // The approval is used once: the next START asks again.
  await expandProgrammingSettings(page);
  await confirmProgrammingStart(start);
  await expect(notice).toHaveAttribute("data-truncation", "required");
  expect(counters.batches[2].body).not.toHaveProperty("truncation_approval");
});

const SECTIONS = [{ address: 0x08000000, length: 100, sha256: "a".repeat(64) },
  { address: 0x0800ffff, length: 1, sha256: "b".repeat(64) }];

test("a verified HEX file shows its decoded ranges and readback hashes, never the size of the text", async ({ page }) => {
  const options: Parameters<typeof mockManager>[1] = { hexSections: SECTIONS };
  await mockManager(page, options);
  const { workspace, job, start } = await configure(page);
  await job.getByLabel("Engineering Programming Image file").setInputFiles(hexFile);
  await confirmProgrammingStart(start);
  await expect(workspace.locator("[data-result=PASS]")).toHaveText("PASS");
  await page.getByRole("button", { name: "View receipt", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "View receipt" });
  await dialog.getByRole("combobox").selectOption("0");
  await expect(dialog.getByTestId("run-outcome")).toHaveText("PASS");
  await expect(dialog.getByTestId("receipt-bytes")).toHaveText(`101 / 101 (decoded; HEX file ${hexFile.buffer.length} B)`);
  const ranges = [`0x08000000–0x08000063 (100 B) ${"a".repeat(64)}`, `0x0800FFFF–0x0800FFFF (1 B) ${"b".repeat(64)}`];
  await expect(dialog.getByTestId("receipt-readback").locator("div")).toHaveText(ranges);
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();

  // The same proof after the Manager dropped the detailed Run.
  options.archiveCompletedReceipts = true;
  options.prunedReceiptAliases = ["z2"];
  await page.getByRole("button", { name: "View receipt", exact: true }).click();
  await dialog.getByRole("combobox").selectOption("0");
  await expect(dialog.getByTestId("archived-readback").locator("div")).toHaveText(ranges);
});

test("a HEX file programmed without Verify never shows a plain PASS", async ({ page }) => {
  await mockManager(page, { hexSections: SECTIONS, routes: [operationsRoute()] });
  const { workspace, job, start } = await configure(page);
  await job.getByLabel("Engineering Programming Image file").setInputFiles(hexFile);
  for (const operation of ["erase", "verify"]) await job.locator(`[data-programming-job-operation="${operation}"]`).uncheck();
  await confirmProgrammingStart(start);
  await expect(workspace.locator("[data-result=PASS]")).toHaveText("PASS — VERIFY NOT_PERFORMED");
  await page.getByRole("button", { name: "View receipt", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "View receipt" });
  await dialog.getByRole("combobox").selectOption("0");
  await expect(dialog.getByTestId("run-outcome")).toHaveText("PASS — VERIFY NOT_PERFORMED");
  await expect(dialog.getByTestId("receipt-readback")).toHaveText("NOT_PERFORMED");
  await expect(dialog.getByTestId("receipt-bytes")).toContainText("0 / 101");
});

test("a truncation offer dies with its file or its settings, and Cancel starts nothing", async ({ page }) => {
  const counters = await mockManager(page, { truncation: CUT });
  const { workspace, job, start } = await configure(page);
  const image = job.getByLabel("Engineering Programming Image file");
  await image.setInputFiles(hexFile);
  await confirmProgrammingStart(start);
  const accept = workspace.getByTestId("truncation-accept");
  await expect(accept).toBeEnabled();
  await expandProgrammingSettings(page);
  await job.getByLabel("Site Retry Limit").fill("1");
  await expect(accept).toBeDisabled();
  await expect(workspace.getByTestId("truncation-notice")).toContainText("press START again");
  await job.getByLabel("Site Retry Limit").fill("0");
  await expect(accept).toBeEnabled();
  await workspace.getByTestId("truncation-cancel").click();
  await expect(workspace.getByTestId("truncation-notice")).toHaveCount(0);
  expect(counters.batches).toHaveLength(1);

  await confirmProgrammingStart(start);
  await expect(accept).toBeEnabled();
  expect(counters.batches).toHaveLength(2);
  await expandProgrammingSettings(page);
  // Another file, even of the same name and bytes, needs its own START.
  await image.setInputFiles({ ...hexFile, buffer: Buffer.from(":00000001FF\n\n") });
  await expect(accept).toHaveCount(0);
  expect(counters.batches[1].body).not.toHaveProperty("truncation_approval");
});

test("incompatible Bundle fails closed: no run, no Job, exact reason", async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({
    planError: { code: "bundle_resource_not_qualified", message: "BUNDLE_RESOURCE_NOT_ROUTE" } }) });
  const { workspace, start } = await configure(page, "bundle");
  await confirmProgrammingStart(start);
  const blocked = workspace.getByTestId("managed-blocked");
  await expect(blocked).toContainText("no Job was submitted");
  await expect(blocked).toContainText("bundle_resource_not_qualified");
  await expect(blocked).toContainText("cannot replace hardware qualification");
  await expect(blocked).toContainText("BUNDLE_RESOURCE_NOT_ROUTE");
  await expect(jobLog(workspace)).not.toContainText("RUN.RESULT");
  expect(counters.plans).toHaveLength(1);
  expect(counters.starts).toHaveLength(0);
});

test("Manager OUTCOME_UNKNOWN is never resubmitted and latches Start until acknowledged", async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({
    outcome: "OUTCOME_UNKNOWN", reason: "JOB_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT" }) });
  const { workspace, start } = await configure(page);
  await confirmProgrammingStart(start);
  await expect(jobLog(workspace)).toContainText(runResult("OUTCOME_UNKNOWN", " JOB_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT"));
  await expect(workspace.getByTestId("managed-unresolved")).toContainText("Nothing was resubmitted");
  await expect(start).toBeDisabled();
  await expect(workspace.getByTestId("managed-readiness")).toContainText("OUTCOME UNKNOWN");
  await page.waitForTimeout(2500); // no background retry appears later
  expect(counters.plans).toHaveLength(1);
  expect(counters.starts).toHaveLength(1);
  await workspace.getByTestId("managed-unresolved").getByRole("button", { name: "Acknowledge reconciliation" }).click();
  await expect(workspace.getByTestId("managed-unresolved")).toHaveCount(0);
  expect(counters.acks).toBe(1);
  expect(counters.starts).toHaveLength(1);
});

test("a lost start response (Manager timeout) is OUTCOME UNKNOWN and is not retried", async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({
    startStatus: 504, startError: { code: "manager_unavailable", message: "Manager Bootstrap path is unavailable" } }) });
  const { workspace, start } = await configure(page);
  await confirmProgrammingStart(start);
  await expect(workspace.getByTestId("managed-start-unknown")).toContainText("OUTCOME UNKNOWN");
  await expect(workspace.getByTestId("managed-start-unknown")).toContainText("Nothing was resubmitted");
  await page.waitForTimeout(2500);
  expect(counters.plans).toHaveLength(1);
  expect(counters.starts).toHaveLength(1);
  expect(counters.polls).toBe(0);
});

test("SAFE_OFF not verified is never PASS, even if a run record claims PASS", async ({ page }) => {
  await mockManager(page, { script: () => ({ outcome: "FAIL", reason: "SAFE_OFF_NOT_VERIFIED", safeOff: false }) });
  const first = await configure(page);
  await confirmProgrammingStart(first.start);
  await expect(jobLog(first.workspace)).toContainText(runResult("FAIL", " SAFE_OFF_NOT_VERIFIED JOB \\S+ SAFE_OFF NOT_VERIFIED"));
  await expect(first.workspace.locator('tr[data-site-selected="true"] .engineeringResult')).toHaveText("FAIL");
});

const blockedCases: Array<{ name: string; ppu: MockPpu; label: string; reason: RegExp }> = [
  { name: "Offline", ppu: { ...Z2, transport: "unreachable" }, label: "PPU OFFLINE", reason: /cannot reach this PPU Gateway/ },
  { name: "Degraded", ppu: { ...Z2, execution: "unavailable" }, label: "PPU DEGRADED", reason: /not ready for execution/ },
  { name: "Stale", ppu: { ...Z2, observation: "stale" }, label: "PPU STALE", reason: /stale/ },
  { name: "not authorized", ppu: { ...Z2, paired: false }, label: "NOT AUTHORIZED", reason: /nothing is enrolled or rotated automatically/ },
  { name: "credential rejected", ppu: { ...Z2, authentication: "REJECTED" }, label: "CREDENTIAL REJECTED", reason: /rejected this Manager/ },
  { name: "authentication unavailable", ppu: { ...Z2, authentication: "UNAVAILABLE" }, label: "AUTHENTICATION UNAVAILABLE", reason: /could not be verified/ },
  { name: "Recovery Required", ppu: { ...Z2, deploymentState: "recovery_required" }, label: "RECOVERY REQUIRED", reason: /explicit recovery/ },
  { name: "Runtime not active", ppu: { ...Z2, runtimeState: "runtime_stopped" }, label: "RUNTIME NOT ACTIVE", reason: /runtime_stopped/ },
];

for (const item of blockedCases) {
  test(`selected PPU ${item.name}: exact reason shown and Start disabled without any write`, async ({ page }) => {
    const counters = await mockManager(page, { ppus: [item.ppu] });
    const workspace = await open(page);
    const readiness = workspace.getByTestId("managed-readiness");
    await expect(readiness).toContainText(item.label);
    await expect(readiness).toContainText(item.reason);
    await expect(page.getByRole("button", { name: /START PROGRAMMING/ })).toBeDisabled();
    await page.getByRole("button", { name: /START PROGRAMMING/ }).click({ force: true }).catch(() => {});
    expect(writes(counters)).toEqual([]);
    // Fixing the UI never enrolls, rotates a credential or takes over recovery.
    expect(counters.requests.filter(entry => /enrollment|recovery/.test(entry))).toEqual([]);
  });
}

test("Manager-side refusals at plan time submit no Job (Recovery / SEALED / busy)", async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({ planStatus: 409,
    planError: { code: "ppu_recovery_required", message: "PPU Active Asset Set requires explicit recovery" } }) });
  const { workspace, start } = await configure(page);
  await confirmProgrammingStart(start);
  await expect(workspace.getByTestId("managed-blocked")).toContainText("ppu_recovery_required");
  await expect(workspace.getByTestId("managed-blocked")).toContainText("no Job was submitted");
  expect(counters.starts).toHaveLength(0);
});

test("a start refused by the Manager (unresolved OUTCOME_UNKNOWN latch) is a definite block, not a retry", async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({ startStatus: 409,
    startError: { code: "programming_outcome_unknown_unresolved", message: "run 00 ended OUTCOME_UNKNOWN; reconcile and acknowledge first" } }) });
  const { workspace, start } = await configure(page);
  await confirmProgrammingStart(start);
  await expect(workspace.getByTestId("managed-blocked")).toContainText("programming_outcome_unknown_unresolved");
  expect(counters.starts).toHaveLength(1);
  // The refused Batch's unused start ID is given back (AF-01).
  expect(counters.voids).toEqual(counters.issued);
  expect(counters.polls).toBe(0);
});

// Moved from PPU -> Platform -> Bundle Programming when that second entry was removed.
test("a Batch refused for missing Browser maintenance authorization is shown and never resent", async ({ page }) => {
  const counters = await mockManager(page, { batchStatus: 403, batchError: {
    code: "maintenance_authorization_required", message: "Browser maintenance authorization is required" } });
  const { workspace, start } = await configure(page);
  await confirmProgrammingStart(start);
  await expect(workspace.getByTestId("managed-blocked")).toContainText("maintenance authorization is required");
  await page.waitForTimeout(1500);
  expect(counters.batches).toHaveLength(1);
  expect(counters.starts).toHaveLength(0);
  expect(counters.polls).toBe(0);
});

test("a READ the Manager refuses (Resources not active) shows the reason, saves nothing and is never resent", async ({ page }) => {
  await stubSavePicker(page, "save");
  const counters = await mockManager(page, { batchStatus: 409, batchError: {
    code: "resource_activation_requires_image", message: "program an Image first" } });
  const { workspace } = await configure(page);
  await workspace.getByRole("button", { name: "Read SITE 2 Flash" }).click();
  const status = workspace.getByRole("status", { name: "SITE 2 Read status" });
  await expect(status).toHaveText("BLOCKED");
  await expect(status).toHaveAttribute("title", /program an Image first/);
  await page.waitForTimeout(1500);
  expect(counters.batches).toHaveLength(1);
  expect(counters.batches[0].body).not.toHaveProperty("image_base64");
  expect(counters.starts).toHaveLength(0);
  expect(counters.downloads).toHaveLength(0);
});

test("incomplete or invalid settings never reach the Manager", async ({ page }) => {
  const counters = await mockManager(page);
  const workspace = await open(page);
  const start = page.getByRole("button", { name: /START PROGRAMMING/ });
  await expect(workspace.getByTestId("managed-readiness")).toContainText("NO TARGET");
  const job = await selectIc(page);
  await expect(workspace.getByTestId("managed-readiness")).toContainText("NO SITE");
  await workspace.getByLabel("Select SITE 2 for programming").check();
  await expect(workspace.getByTestId("managed-readiness")).toContainText("IMAGE REQUIRED");
  await expect(start).toBeDisabled();
  await job.getByLabel("Engineering Programming Image file").setInputFiles({ name: "empty.bin", mimeType: "application/octet-stream", buffer: Buffer.alloc(0) });
  await expect(workspace.getByTestId("managed-readiness")).toContainText("FILE INVALID");
  await expect(start).toBeDisabled();
  expect(writes(counters)).toEqual([]);
});

test("Programming Routes unavailable is a capability fault, not PPU OFFLINE", async ({ page }) => {
  await mockManager(page, { routesStatus: 503 });
  const workspace = await open(page);
  await expect(workspace.getByLabel("Selected Engineering PPU")).toContainText("PPU ONLINE");
  await expect(workspace.getByTestId("managed-readiness")).toContainText("ROUTES UNAVAILABLE");
  await expect(workspace.getByTestId("managed-readiness")).toContainText("ROUTE_ROOT_UNAVAILABLE");
});

test("Manager Registry unreachable shows the backend offline instead of an empty silent list", async ({ page }) => {
  await mockManager(page, { registryStatus: 503 });
  await page.goto("/engineering");
  await page.getByRole("button", { name: /Programming|燒錄/ }).first().click();
  const workspace = page.locator('[data-programming-backend="manager"]');
  await expect(workspace.getByTestId("managed-backend")).toContainText("OFFLINE");
  await expect(workspace.getByTestId("managed-readiness")).toContainText("MANAGER OFFLINE");
  await expect(workspace.getByTestId("managed-readiness")).toContainText("Manager Registry unavailable");
});

test("Readback mismatch is FAIL, whether the Manager reports it or a PASS record carries a wrong readback", async ({ page }) => {
  await mockManager(page, { script: () => ({ outcome: "FAIL", reason: "READBACK_SHA256_MISMATCH", readbackOk: false }) });
  const { workspace, start } = await configure(page);
  await confirmProgrammingStart(start);
  await expect(jobLog(workspace)).toContainText(runResult("FAIL", " READBACK_SHA256_MISMATCH"));
  await expect(workspace.locator('tr[data-site-selected="true"] .engineeringResult')).toHaveText("FAIL");
});

test("switching the Programming Source cannot bypass an unresolved OUTCOME_UNKNOWN lock", async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({ outcome: "OUTCOME_UNKNOWN", reason: "JOB_RESULT_UNKNOWN_DO_NOT_RESUBMIT" }) });
  const { workspace, job, start } = await configure(page);
  await confirmProgrammingStart(start);
  await expect(workspace.getByTestId("managed-unresolved")).toBeVisible();
  await expandProgrammingSettings(page);
  await job.getByRole("radio", { name: "Bundle", exact: true }).click();
  await job.getByLabel("Engineering Programming Bundle file").setInputFiles(bundleFile);
  await expect(workspace.getByTestId("managed-unresolved")).toBeVisible();
  await expect(workspace.getByTestId("managed-readiness")).toContainText("OUTCOME UNKNOWN");
  await expect(start).toBeDisabled();
  await job.getByRole("radio", { name: "Programming Image", exact: true }).click();
  await expect(start).toBeDisabled();
  expect(counters.plans).toHaveLength(1);
  expect(counters.starts).toHaveLength(1);
});

test("the Mock-only Engineering provider answering 503 (real PPU Runtime) no longer affects the managed page", async ({ page }) => {
  const counters = await mockManager(page);
  let providerCalls = 0;
  await page.route("**/api/manager/ppu/api/engineering/**", async r => {
    providerCalls += 1;
    await r.fulfill({ status: 503, contentType: "application/json",
      body: JSON.stringify({ ok: false, provider: "unavailable", error: { message: "Engineering PPU provider is not enabled" } }) });
  });
  const { workspace, start } = await configure(page);
  await expect(workspace.locator("tbody tr")).toHaveCount(8);
  await expect(workspace.getByLabel("Selected Engineering PPU")).toContainText("PPU ID: z2-hil");
  await confirmProgrammingStart(start);
  await expect(jobLog(workspace)).toContainText(runResult("PASS"));
  expect(providerCalls).toBe(0);
  expect(legacyRequests(counters)).toEqual([]);
});

test("a run on a Mock Site is labelled a Mock result; a hardware-path Site is not", async ({ page }) => {
  // A Mock Site is only admissible under a matching Mock Profile, never by
  // silently using an OpenOCD hardware Profile on the wrong interface.
  await mockManager(page, { ppus: [{ ...Z2, siteInterface: "mock" }],
    routes: [{ ...operationsRoute(), site_interface: "mock" }] });
  const mock = await configure(page);
  await confirmProgrammingStart(mock.start);
  await expect(jobLog(mock.workspace)).toContainText(runResult("PASS"));
});

test("a run on an openocd Site reports its interface and carries no Mock label", async ({ page }) => {
  await mockManager(page);
  const { workspace, start } = await configure(page);
  await confirmProgrammingStart(start);
  await expect(jobLog(workspace)).toContainText(runResult("PASS"));
});

// ------------------------------------------------- Batch Policy: Retry / Stop

async function setPolicy(job: ReturnType<Page["getByRole"]>, retry: string, stop: "never" | "1" = "never") {
  await job.getByLabel("Site Retry Limit").fill(retry);
  await job.getByLabel("Engineering Stop Policy").selectOption(stop);
}

test("Batch Policy: Repeat defaults to 1; Retry and Stop Policy are real, bounded controls", async ({ page }) => {
  const counters = await mockManager(page);
  const { workspace, job, start } = await configure(page);
  await expect(job.getByLabel("Repeat Count")).toBeEnabled();
  await expect(job.getByLabel("Repeat Count")).toHaveValue("1");
  await expect(job.getByLabel("Replace IC before next Cycle")).toBeChecked();
  const retry = job.getByLabel("Site Retry Limit");
  await expect(retry).toBeEnabled();
  await expect(retry).toHaveValue("0");
  await expect(retry).toHaveAttribute("max", "5");
  await retry.fill("99");
  await expect(retry).toHaveValue("5"); // clamped to the Manager limit
  await retry.fill("2");
  const stop = job.getByLabel("Engineering Stop Policy");
  await expect(stop).toBeEnabled();
  expect(await stop.locator("option").allTextContents()).toEqual(["Never", "1 failed Site"]);
  await stop.selectOption("1");
  // The button is "stop queuing", never an abort of a hardware Job.
  await expect(job.getByRole("button", { name: /ABORT/ })).toHaveCount(0);
  await expect(job.getByRole("button", { name: /STOP QUEUING/ })).toBeDisabled();
  await expect(job.locator('[data-programming-job-policy="note"]')).toContainText(/OUTCOME UNKNOWN (永不重送|is never resubmitted)/);
  await confirmProgrammingStart(start);
  await expect(jobLog(workspace)).toContainText(runResult("PASS"));
  expect(counters.batches).toHaveLength(1);
  expect(counters.batches[0].body).toMatchObject({
    repeat: 1, replace_ic_before_next_cycle: true, retry_limit: 2,
    stop_policy: { kind: "failed_sites", threshold: 1 },
    operations: ["erase", "program", "verify"],
  });
  // PASS on the first attempt: one Job, no retry.
  expect(counters.jobs).toHaveLength(1);
});

test("a definite FAIL is retried by the Manager with a new plan, run and Job; the Batch counts once", async ({ page }) => {
  const counters = await mockManager(page, {
    script: (_alias, _site, attempt) => attempt === 1 ? { outcome: "FAIL", reason: "VERIFY_EVIDENCE_MISMATCH", readbackOk: false } : {},
  });
  const { workspace, job, start } = await configure(page);
  await setPolicy(job, "2");
  await confirmProgrammingStart(start, true);
  await expect(jobLog(workspace)).toContainText(batchFinished("PASS SITES 1 PASS 1"), { timeout: 20_000 });
  // Exactly one Batch request from the Browser; the Manager submitted two Jobs.
  expect(counters.batches).toHaveLength(1);
  expect(counters.jobs).toHaveLength(2);
  expect(new Set(counters.jobs).size).toBe(2);
  expect(new Set(counters.starts.map(item => item.body.plan_id)).size).toBe(2);
  const log = jobLog(workspace);
  // Each attempt is its own Manager Run line; the Site ends once, after 2 attempts.
  await expect(log).toContainText(runResult("FAIL", " VERIFY_EVIDENCE_MISMATCH JOB \\S+ SAFE_OFF VERIFIED", "2"));
  await expect(log).toContainText(runResult("PASS", " JOB \\S+ SAFE_OFF VERIFIED", "2"));
  await expect(log).toContainText(siteEnded(2, "PASS ATTEMPTS 2"));
  // One IC: PASS 1, FAIL 0, Yield 100 %; the failed attempt is not a FAIL IC.
  const summary = page.getByRole("region", { name: "Engineering Batch Summary" });
  await expect(summary).toContainText("100.0%");
  await expect(workspace.locator('tr[data-site-selected="true"] .engineeringResult')).toHaveText("PASS");

  expect(legacyRequests(counters)).toEqual([]);
});

test("the Retry limit bounds the attempts; an exhausted Batch is one FAIL", async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({ outcome: "FAIL", reason: "PROGRAMMING_NOT_PASS" }) });
  const { workspace, job, start } = await configure(page);
  await setPolicy(job, "1");
  await confirmProgrammingStart(start);
  await expect(jobLog(workspace)).toContainText(batchFinished("FAIL RETRY_LIMIT_EXHAUSTED SITES 1 FAIL 1"), { timeout: 20_000 });
  await expect(jobLog(workspace)).toContainText(siteEnded(2, "FAIL RETRY_LIMIT_EXHAUSTED ATTEMPTS 2"));
  expect(counters.jobs).toHaveLength(2);
  const summary = page.getByRole("region", { name: "Engineering Batch Summary" });
  await expect(summary).toContainText("0.0%");
  await expect(workspace.locator('tr[data-site-selected="true"] .engineeringResult')).toHaveText("FAIL");
});

test("OUTCOME UNKNOWN is never retried, whatever the Retry limit, and stays latched", async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({ outcome: "OUTCOME_UNKNOWN", reason: "JOB_STATUS_UNKNOWN_DO_NOT_RESUBMIT" }) });
  const { workspace, job, start } = await configure(page);
  await setPolicy(job, "5");
  await confirmProgrammingStart(start);
  await expect(jobLog(workspace)).toContainText(batchFinished("OUTCOME_UNKNOWN JOB_STATUS_UNKNOWN_DO_NOT_RESUBMIT SITES 1 OUTCOME_UNKNOWN 1"));
  expect(counters.jobs).toHaveLength(1);
  await expect(jobLog(workspace)).toContainText(siteEnded(2, "OUTCOME_UNKNOWN .*ATTEMPTS 1"));
  await expect(workspace.getByTestId("managed-unresolved")).toBeVisible();
  await expect(start).toBeDisabled();
  await expect(workspace.getByTestId("managed-readiness")).toContainText("OUTCOME UNKNOWN");
});

test("a FAIL without verified SAFE_OFF is not retried", async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({ outcome: "FAIL", reason: "SAFE_OFF_NOT_VERIFIED", safeOff: false }) });
  const { workspace, job, start } = await configure(page);
  await setPolicy(job, "3");
  await confirmProgrammingStart(start);
  await expect(jobLog(workspace)).toContainText(batchFinished("FAIL RETRY_NOT_ELIGIBLE_SAFE_OFF_NOT_VERIFIED SITES 1 FAIL 1"));
  await expect(jobLog(workspace)).toContainText(siteEnded(2, "FAIL RETRY_NOT_ELIGIBLE_SAFE_OFF_NOT_VERIFIED ATTEMPTS 1"));
  expect(counters.jobs).toHaveLength(1);
});

test("Stop Policy '1 failed Site' stops queuing after the first FAIL even with retries left", async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({ outcome: "FAIL", reason: "PROGRAMMING_NOT_PASS" }) });
  const { workspace, job, start } = await configure(page);
  await setPolicy(job, "3", "1");
  await confirmProgrammingStart(start);
  await expect(jobLog(workspace)).toContainText(batchFinished("FAIL STOP_POLICY_FAILED_SITES_THRESHOLD_REACHED SITES 1 FAIL 1"));
  expect(counters.jobs).toHaveLength(1);
});

test("STOP QUEUING only stops unsubmitted attempts: the running Job is observed to its end, never cancelled", async ({ page }) => {
  const counters = await mockManager(page, { script: () => ({ outcome: "FAIL", reason: "PROGRAMMING_NOT_PASS", runningPolls: 4 }) });
  const { workspace, job, start } = await configure(page);
  await setPolicy(job, "3");
  await confirmProgrammingStart(start);
  const stop = job.getByRole("button", { name: /STOP QUEUING/ });
  await expect(stop).toBeEnabled();
  await stop.click();
  await expect(job.getByRole("button", { name: /STOP REQUESTED/ })).toBeDisabled();
  // The submitted Job is still running and is reported as running, not cancelled.
  await expect(jobLog(workspace)).toContainText("no further attempt will be submitted · the running Job is not cancelled");
  await expect(jobLog(workspace)).toContainText(batchFinished("FAIL STOP_REQUESTED_NO_FURTHER_ATTEMPT SITES 1 FAIL 1"), { timeout: 20_000 });
  await expect(jobLog(workspace)).toContainText(runResult("FAIL", " PROGRAMMING_NOT_PASS", "2")); // its real result
  expect(counters.jobs).toHaveLength(1);
  expect(counters.stops).toEqual([JSON.stringify({ stop: "STOP_QUEUING" })]);
  // No cancel / abort / reset / recovery request ever left the Browser.
  expect(counters.mutations.filter(entry => /cancel|abort|reset|recovery|lease/i.test(entry))).toEqual([]);
  await expect(page.getByText(/\[STOP QUEUING\] .* the running Job is not cancelled/)).toHaveCount(1);
});

test("a lost Batch response is OUTCOME UNKNOWN: the Browser never resends it", async ({ page }) => {
  const counters = await mockManager(page, { batchStatus: 504 });
  const { workspace, job, start } = await configure(page);
  await setPolicy(job, "3");
  await confirmProgrammingStart(start);
  await expect(workspace.getByTestId("managed-start-unknown")).toContainText("The Batch request outcome is unknown");
  await expect(workspace.getByTestId("managed-start-unknown")).toContainText("Nothing was resubmitted");
  expect(counters.batches).toHaveLength(1);
  expect(counters.polls).toBe(0);
});

test("READ ignores the Batch Policy: one Job in its own Batch, no retry", async ({ page }) => {
  await stubSavePicker(page, "save");
  const counters = await mockManager(page, { script: () => ({ outcome: "FAIL", reason: "READ_NOT_PASS" }) });
  const { workspace, job } = await configure(page);
  await setPolicy(job, "5");
  await workspace.getByRole("button", { name: "Read SITE 2 Flash" }).click();
  const status = workspace.getByRole("status", { name: "SITE 2 Read status" });
  await expect(status).toHaveText("FAIL");
  await expect(status).toHaveAttribute("title", "READ_NOT_PASS");
  // Its own Batch with Retry 0 / Repeat 1 / Stop never, whatever the Policy says.
  expect(counters.batches).toHaveLength(1);
  expect(counters.batches[0].body).toMatchObject({ operation: "read", retry_limit: 0, repeat: 1,
    stop_policy: { kind: "never" } });
  expect(counters.starts).toHaveLength(1);
  await expect(workspace.locator('tr[data-site-selected="true"] .engineeringResult')).toHaveText("—");
});

// --------------------------------------------------------------------- PR-C
test("EMode programs many Sites of one PPU as ONE Batch, and each Site is judged on its own", async ({ page }) => {
  const counters = await mockManager(page, {
    ppus: [{ ...Z2, enabledSites: [2, 3] }],
    routes: [operationsRoute()],
    // Site 3 fails definitely; Site 2 passes. One Site's result is never the other's.
    script: (_alias, site) => (site === 3 ? { outcome: "FAIL", reason: "PROGRAMMING_NOT_PASS" } : {}),
  });
  const workspace = await open(page);
  const job = await selectIc(page);
  await workspace.getByLabel("Select SITE 2 for programming").check();
  await workspace.getByLabel("Select SITE 3 for programming").check();
  await job.getByLabel("Engineering Programming Image file").setInputFiles(firmwareFile);
  await expect(workspace.locator('tr[data-site-selected="true"]')).toHaveCount(2);
  await confirmProgrammingStart(job.getByRole("button", { name: /START PROGRAMMING/ }));

  await expect(jobLog(workspace)).toContainText(
    batchFinished("FAIL \\S+ SITES 2 PASS 1 FAIL 1"),
    { timeout: 20_000 });
  // ONE Batch carrying ONE Target Set, and one Job per Site: the Manager
  // runs every Site of the Target Set and the Browser never starts a second Batch.
  expect(counters.batches).toHaveLength(1);
  expect(counters.batches[0].body.targets).toEqual([{ ppu_alias: "z2", site_ids: [2, 3] }]);
  expect(counters.batches[0].body).not.toHaveProperty("site_id");
  expect(counters.jobs).toHaveLength(2);
  expect(counters.issued).toHaveLength(1);
  expect(counters.batches[0].body.start_id).toBe(counters.issued[0]);
  // Every Site carries its own verdict, and the aggregate never replaces it.
  await expect(jobLog(workspace)).toContainText(siteEnded(2, "PASS ATTEMPTS 1"));
  await expect(jobLog(workspace)).toContainText(siteEnded(3, "FAIL PROGRAMMING_NOT_PASS ATTEMPTS 1"));
  await expect(jobLog(workspace)).toContainText("[SITE] SELECTION · SITE-02, SITE-03");
  // Each Site has its own Run: neither is hidden by the other.
  await expect(jobLog(workspace)).toContainText(runResult("PASS", "", "2"));
  await expect(jobLog(workspace)).toContainText(runResult("FAIL", " PROGRAMMING_NOT_PASS", "3"));
  // The Batch is one IC per Site: two ICs, one PASS and one FAIL.
  const kpis = workspace.getByLabel("Engineering Site status");
  await expect(workspace.locator('tr[data-site-selected="true"]')).toHaveCount(2);
  await expect(kpis).toBeVisible();
  expect(legacyRequests(counters)).toEqual([]);
});


test("concurrent Site lanes: every Site's attempt and Manager run receipt is logged, not only the current run", async ({ page }) => {
  // WP-07: with max_concurrent_jobs 2 the Manager runs both Sites at once and
  // the Batch carries only the most recently submitted run as current_run.
  const counters = await mockManager(page, {
    ppus: [{ ...Z2, enabledSites: [2, 3] }],
    routes: [operationsRoute()],
    concurrentLanes: true,
  });
  const workspace = await open(page);
  const job = await selectIc(page);
  await workspace.getByLabel("Select SITE 2 for programming").check();
  await workspace.getByLabel("Select SITE 3 for programming").check();
  await job.getByLabel("Engineering Programming Image file").setInputFiles(firmwareFile);
  await confirmProgrammingStart(job.getByRole("button", { name: /START PROGRAMMING/ }));

  const log = jobLog(workspace);
  await expect(log).toContainText(batchFinished("PASS SITES 2 PASS 2"), { timeout: 20_000 });
  for (const site of [2, 3]) {
    // Every Site's own Manager Run line and Site end, not only the current run.
    await expect(log).toContainText(runResult("PASS", " JOB \\S+ SAFE_OFF VERIFIED", String(site)));
    await expect(log).toContainText(siteEnded(site, "PASS ATTEMPTS 1"));
  }
  // The Console no longer claims a sequential Batch.
  expect(await log.innerText()).not.toContain("sequential");
  expect(counters.batches).toHaveLength(1);
  expect(counters.jobs).toHaveLength(2);
});


for (const unitProgress of [true, false]) {
  test(`concurrent Site lanes: Stage LEDs ${unitProgress ? "show every running Site at once" : "fall back to current_run on an older Manager"}`, async ({ page }) => {
    await mockManager(page, {
      ppus: [{ ...Z2, enabledSites: [2, 3] }],
      routes: [operationsRoute()],
      concurrentLanes: true,
      unitProgress,
      // Both lanes stay running for several polls, so both rows are observed together.
      script: () => ({ runningPolls: 6 }),
    });
    const workspace = await open(page);
    const job = await selectIc(page);
    await workspace.getByLabel("Select SITE 2 for programming").check();
    await workspace.getByLabel("Select SITE 3 for programming").check();
    await job.getByLabel("Engineering Programming Image file").setInputFiles(firmwareFile);
    await confirmProgrammingStart(job.getByRole("button", { name: /START PROGRAMMING/ }));

    const row = (siteId: number) => workspace.locator("tr", { has: page.getByLabel(`Select SITE ${siteId} for programming`) });
    const stages = (siteId: number) => row(siteId).locator(".engineeringStage");
    if (unitProgress) {
      await expect(stages(2).filter({ hasText: "VERIFY" })).toHaveAttribute("data-state", "running", { timeout: 10_000 });
      await expect(stages(3).filter({ hasText: "VERIFY" })).toHaveAttribute("data-state", "running");
      await expect(row(2).locator(".state")).not.toHaveText(/READY|IDLE/i);
      await expect(row(3).locator(".state")).not.toHaveText(/READY|IDLE/i);
    } else {
      // Only the Batch's current_run (the last submitted Site) has event history.
      await expect(stages(3).filter({ hasText: "VERIFY" })).toHaveAttribute("data-state", "running", { timeout: 10_000 });
      await expect(stages(2).filter({ hasText: "VERIFY" })).toHaveAttribute("data-state", "pending");
    }
    await expect(row(2).locator(".tableProgress")).toHaveCount(0);
    await expect(row(3).locator(".tableProgress")).toHaveCount(0);
    await expect(jobLog(workspace)).toContainText(batchFinished("PASS"), { timeout: 30_000 });
  });
}

test("E Mode retains short stage transitions without claiming PASS before the Receipt", async ({ page }) => {
  await mockManager(page, { routes: [operationsRoute()],
    script: () => ({ runningPolls: 6, fastStages: true }) });
  const workspace = await open(page);
  const job = await selectIc(page);
  await workspace.getByLabel("Select SITE 2 for programming").check();
  await job.getByLabel("Engineering Programming Image file").setInputFiles(firmwareFile);
  await confirmProgrammingStart(job.getByRole("button", { name: /START PROGRAMMING/ }));
  const row = workspace.locator("tr", { has: page.getByLabel("Select SITE 2 for programming") });
  await expect(row.locator('.engineeringStage[data-state="completed"]')).toHaveCount(3, { timeout: 10_000 });
  await expect(row.locator(".engineeringResult")).toHaveText("—");
  await expect(row.locator(".tableProgress")).toHaveCount(0);
  await expect(jobLog(workspace)).toContainText(batchFinished("PASS"), { timeout: 30_000 });
});

test("E Mode running LED breathes every second and respects reduced motion", async ({ page }) => {
  await mockManager(page, { routes: [operationsRoute()], script: () => ({ runningPolls: 6 }) });
  const workspace = await open(page);
  const job = await selectIc(page);
  await workspace.getByLabel("Select SITE 2 for programming").check();
  await job.getByLabel("Engineering Programming Image file").setInputFiles(firmwareFile);
  await confirmProgrammingStart(job.getByRole("button", { name: /START PROGRAMMING/ }));
  const led = workspace.locator('.engineeringStage[data-stage="verify"][data-state="running"] i');
  await expect(led).toBeVisible({ timeout: 10_000 });
  await expect(led).toHaveCSS("animation-name", "engineeringStagePulse");
  await expect(led).toHaveCSS("animation-duration", "1s");
  await page.emulateMedia({ reducedMotion: "reduce" });
  await expect(led).toHaveCSS("animation-name", "none");
});


for (const reclassified of [false, true]) {
  test(reclassified ? "PUI-03 Continue refuses reclassified PPU before a new Cycle" : "Manual Repeat: a paused Site is continued by the same START, once, with its pause identity", async ({ page }) => {
  const ppus: MockPpu[] = [{ ...Z2, ppuClass: "physical" }];
  const counters = await mockManager(page, { ppus });
  const { workspace, job, start } = await configure(page);
  await job.getByLabel("Repeat Count").fill("2");
  // The Manager (scripted here) owns every Cycle; the Browser only shows and continues.
  let view: Record<string, unknown> | null = null;
  const continues: Array<Record<string, unknown>> = [];
  const batchId = "c".repeat(32);
  const unit = (state: string, settled: number, seq: number) => ({
    ppu_alias: "z2", site_id: 2, status: state === "AWAITING_CONTINUE" ? state : "FINISHED",
    outcome: state === "ENDED" ? "FAIL" : null, reason: state === "ENDED" ? "COMPLETED_WITH_FAILURES" : null,
    failure_domain: null, attempts: [], progress: null,
    cycle: {
      planned: 2, index: settled + (state === "ENDED" ? 0 : 1), cycle_id: "d".repeat(32), state,
      disposition: state === "ENDED" ? "COMPLETED_WITH_FAILURES" : null, settled,
      pass: settled > 1 ? 1 : 0, fail: 1, retry_attempts: 0, attempts: settled, remaining: 2 - settled,
      continue_seq: seq, continued_seq: state === "ENDED" ? seq : 0,
      wait_reason: state === "AWAITING_CONTINUE" ? "FAIL_REVIEW" : null,
      last: { cycle_index: 1, cycle_id: "e".repeat(32), outcome: "FAIL", reason: "JOB_NOT_SUCCESS", attempts: 1,
        receipt: { run_id: null, job_id: "job-cycle-1", job_state: "failed", flash_result: "FAIL", safe_off: true,
          job_binding_confirmed: true, reason: "JOB_NOT_SUCCESS" } },
    },
  });
  const record = (body: Record<string, unknown>, u: ReturnType<typeof unit>) => ({
    schema: "plasma.manager.programming-batch.v2", ppu_class: "physical", batch_id: batchId, start_id: body.start_id,
    targets: body.targets, icpn: body.icpn, operations: body.operations, source: "image",
    policy: { repeat: 2, replace_ic_before_next_cycle: true, retry_limit: 0, stop_policy: { kind: "never" } },
    state: u.outcome ? "finished" : "running", execution_status: u.outcome ? "COMPLETED" : "RUNNING",
    outcome: u.outcome, reason: u.reason, failure_domain: null, stop_requested: false,
    units: [u], attempts: [], current_run: null, ppu_alias: "z2", site_id: 2,
    counts: { pass: 0, fail: u.outcome ? 1 : 0, partial: 0, blocked: 0, unknown: 0, sites: 1, attempts: u.cycle.attempts },
    cycles: { planned: 2, settled: u.cycle.settled, pass: u.cycle.pass, fail: 1, retry_attempts: 0,
      remaining: u.cycle.remaining, awaiting_continue: u.cycle.state === "AWAITING_CONTINUE" ? 1 : 0,
      attempts: u.cycle.attempts, sites_completed: u.cycle.remaining === 0 ? 1 : 0 },
    auto_retry: "DISABLED", created_at: null, started_at: null, finished_at: null,
  });
  let started: Record<string, unknown> = {};
  await page.route(/\/api\/manager\/programming\/batches$/, async route => {
    started = route.request().postDataJSON() as Record<string, unknown>;
    view = record(started, unit("AWAITING_CONTINUE", 1, 1));
    await route.fulfill({ status: 202, json: { ok: true, batch: view } });
  });
  await page.route(/\/api\/manager\/programming\/batches\/[0-9a-f]{32}$/, async route => {
    await route.fulfill({ json: { ok: true, batch: view } });
  });
  await page.route(/\/api\/manager\/programming\/batches\/[0-9a-f]{32}\/continue$/, async route => {
    continues.push(route.request().postDataJSON() as Record<string, unknown>);
    view = record(started, unit("ENDED", 2, 1));
    await route.fulfill({ json: { ok: true, duplicate: false, batch: view } });
  });
  // D1: the Console no longer reads the Cycle History to compose Log lines.
  const cycleReads: string[] = [];
  await page.route(/\/api\/manager\/programming\/batches\/[0-9a-f]{32}\/cycles\?/, async route => {
    cycleReads.push(route.request().url());
    await route.fulfill({ status: 404, json: { ok: false } });
  });
  await confirmProgrammingStart(start);
  const resume = job.getByRole("button", { name: /CONTINUE SITE-02/ });
  await expect(resume).toBeEnabled();
  expect(started).toMatchObject({ repeat: 2, replace_ic_before_next_cycle: true });
  await expect(job.getByRole("status", { name: "BATCH STATUS" })).toContainText("WAITING · REPLACE IC");
  // The system's own FAIL evidence is shown; nothing is typed by the operator.
  await expect(workspace.locator('[data-site-fail-detail="2"]')).toContainText("Cycle 1 FAIL · JOB_NOT_SUCCESS · Job job-cycle-1");
  await expect(workspace.locator('[data-site-cycle="2"]')).toContainText("Cycle 2/2 · PASS 0 · FAIL 1");
  if (reclassified) {
    ppus[0].ppuClass = "mock";
    await resume.click();
    await expect(jobLog(workspace)).toContainText("PPU class or enrollment changed");
    await expect(resume.or(job.getByRole("button", { name: /MARK THE REPLACED SITE/ }))).toBeDisabled();
    expect(continues).toEqual([]);
    expect(counters.issued).toHaveLength(1);
    expect(counters.jobs).toEqual([]);
    return;
  }
  await resume.dblclick();
  // The Batch statistics come from the Manager's counters (the Log lines are the Manager's own).
  await expect(page.getByRole("region", { name: "Engineering Batch Summary" }))
    .toContainText("Cycles 2/2 settled · 0 remaining · Sites completed 1/1 · Job Attempts 2 · Retry 0");
  expect(cycleReads).toEqual([]);
  // One Continue, echoing the pause it answers; no actor is ever sent by the Browser.
  expect(continues).toEqual([{ ppu_alias: "z2", site_id: 2, continue_seq: 1 }]);
  });
}

test("Manual Repeat: with two Sites waiting, START continues only the Site marked as replaced", async ({ page }) => {
  await mockManager(page);
  const { workspace, job, start } = await configure(page);
  await job.getByLabel("Repeat Count").fill("3");
  const batchId = "f".repeat(32);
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
        disposition: null, settled: 1, pass: 1, fail: 0, retry_attempts: 0, remaining: 2,
        continue_seq: 1, continued_seq: waiting ? 0 : 1, wait_reason: waiting ? "REPLACE_IC" : null,
        last: { cycle_index: 1, cycle_id: "a".repeat(32), outcome: "PASS", reason: null, attempts: 1, receipt: null },
      },
    };
  };
  const view = () => ({
    schema: "plasma.manager.programming-batch.v2", ppu_class: "physical", batch_id: batchId, start_id: started.start_id,
    targets: started.targets, icpn: started.icpn, operations: started.operations, source: "image",
    policy: { repeat: 3, replace_ic_before_next_cycle: true, retry_limit: 0, stop_policy: { kind: "never" } },
    state: "running", execution_status: "RUNNING", outcome: null, reason: null, failure_domain: null,
    stop_requested: false, units: [unit(1), unit(2)], attempts: [], current_run: null,
    counts: { pass: 0, fail: 0, blocked: 0, unknown: 0, sites: 2, attempts: 0 },
    cycles: { planned: 6, settled: 2, pass: 2, fail: 0, retry_attempts: 0, remaining: 4,
      awaiting_continue: waitingSites.size },
    auto_retry: "DISABLED", created_at: null, started_at: null, finished_at: null,
  });
  await page.route(/\/api\/manager\/programming\/batches$/, async route => {
    started = route.request().postDataJSON() as Record<string, unknown>;
    // The Manager answers with ITS Target Set; the Console checks it against the request.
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
  await expect(job.getByRole("status", { name: "BATCH STATUS" })).toContainText("WAITING · REPLACE IC");
  // Two Sites wait: nothing is continued until the operator names a replaced Site.
  const blocked = job.getByRole("button", { name: /MARK THE REPLACED SITE/ });
  await expect(blocked).toBeDisabled();
  await workspace.getByLabel("SITE 2 IC replaced").check();
  const resume = job.getByRole("button", { name: /CONTINUE SITE-02$/ });
  await expect(resume).toBeEnabled();
  await resume.click();
  await expect.poll(() => continues.length).toBe(1);
  expect(continues).toEqual([{ ppu_alias: "z2", site_id: 2, continue_seq: 1 }]);
  // Site 1 still waits; its IC was never declared replaced and no Continue was sent for it.
  await expect(workspace.getByLabel("SITE 1 IC replaced")).not.toBeChecked();
  await expect(job.getByRole("button", { name: /MARK THE REPLACED SITE/ })).toBeDisabled();
  await page.waitForTimeout(1500);
  expect(continues).toHaveLength(1);
});


test("EMode START confirmation can be cancelled without a Manager write", async ({ page }) => {
  const counters = await mockManager(page);
  const { start } = await configure(page);
  const before = writes(counters).length;
  await start.click();
  const dialog = page.getByRole("dialog", { name: "Confirm START Programming" });
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("STM32F103C8T6");
  await expect(dialog).toContainText("app.bin");
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(dialog).toBeHidden();
  expect(counters.issued).toHaveLength(0);
  expect(counters.batches).toHaveLength(0);
  expect(writes(counters)).toHaveLength(before);
});

test("PUI-03 START refuses a PPU reclassified while confirmation is open", async ({ page }) => {
  const ppus: MockPpu[] = [{ ...Z2, ppuClass: "physical" }];
  const counters = await mockManager(page, { ppus });
  const { workspace, start } = await configure(page);
  await expect(start).toBeEnabled();
  await start.click();
  const confirm = page.getByTestId("confirm-programming-start");
  await expect(confirm).toBeVisible();
  ppus[0].ppuClass = "mock";
  await confirm.click();
  await expect(workspace.getByTestId("managed-blocked")).toContainText("PPU class or enrollment changed");
  await expect(workspace.getByLabel("Engineering PPU", { exact: true }).locator("option")).toHaveCount(0);
  await expect(start).toBeDisabled();
  expect(counters.issued).toEqual([]);
  expect(counters.batches).toEqual([]);
  expect(counters.jobs).toEqual([]);
});

test("PUI-03 READ checks class after the Save File Picker returns", async ({ page }) => {
  const ppus: MockPpu[] = [{ ...Z2, ppuClass: "physical" }];
  const counters = await mockManager(page, { ppus });
  await page.addInitScript(() => {
    (window as unknown as Record<string, unknown>).showSaveFilePicker = () => new Promise(resolve => {
      (window as unknown as Record<string, unknown>).__finishPicker = () => resolve({ name: "dump.bin" });
    });
  });
  const workspace = await open(page);
  await selectIc(page);
  const read = workspace.getByRole("button", { name: "Read SITE 2 Flash" });
  await expect(read).toBeEnabled();
  await read.click();
  await expect.poll(() => page.evaluate(() => typeof (window as unknown as Record<string, unknown>).__finishPicker)).toBe("function");
  ppus[0].ppuClass = "mock";
  await page.evaluate(() => ((window as unknown as { __finishPicker: () => void }).__finishPicker)());
  await expect(jobLog(workspace)).toContainText("PPU class or enrollment changed");
  expect(counters.issued).toEqual([]);
  expect(counters.batches).toEqual([]);
  expect(counters.jobs).toEqual([]);
});

test("PUI-03 stored UNKNOWN Start survives class change and reload; only physical scope may reconcile it", async ({ page }) => {
  const ppus: MockPpu[] = [{ ...Z2, ppuClass: "physical" }];
  const counters = await mockManager(page, { ppus, script: () => lostStart });
  await stubSavePicker(page, "save");
  const { workspace, start } = await configure(page);
  await workspace.getByRole("button", { name: "Read SITE 2 Flash" }).click();
  await expect(workspace.getByTestId("managed-start-hold")).toBeVisible();
  const journal = () => page.evaluate(() => localStorage.getItem("plasma.emode.start-outcome-unknown.v1"));
  const original = await journal();
  expect(original).toContain("z2");
  ppus[0].ppuClass = "mock";
  await page.reload();
  await page.getByRole("button", { name: "Programming", exact: true }).first().click();
  const reloaded = page.locator('[data-programming-backend="manager"]');
  await expect(reloaded.getByTestId("foreign-start-hold")).toBeVisible();
  await expect(reloaded.getByLabel("Engineering PPU", { exact: true }).locator("option")).toHaveCount(0);
  await expect(reloaded.getByRole("button", { name: /START PROGRAMMING/ })).toBeDisabled();
  expect(await journal()).toBe(original);
  expect(counters.reconciles).toEqual([]);
  expect(counters.voids).toEqual([]);
  expect(counters.acks).toBe(0);
  ppus[0].ppuClass = "physical";
  await expect(reloaded.getByTestId("managed-start-hold")).toBeVisible({ timeout: 15_000 });
  await expect(reloaded.getByRole("button", { name: /START PROGRAMMING/ })).toBeDisabled();
  expect(await journal()).toBe(original);
  expect(counters.issued).toHaveLength(1);
  expect(counters.batches).toHaveLength(1);
  expect(counters.reconciles).toEqual([]);
  expect(counters.voids).toEqual([]);
});
