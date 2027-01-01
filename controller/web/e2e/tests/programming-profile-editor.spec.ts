import { confirmProgrammingStart } from "./programming-job-test-helpers";
import { expect, test, type Page } from "@playwright/test";
import { FIRMWARE, Z2, mockManager } from "./managed-programming-helpers";

// Programming Profile v2 Phase 3 at the Browser boundary: EMode creates, edits
// and saves a Profile and starts a Batch that names the saved revision; PMode
// only selects it. Mock Manager / Mock PPU: NOT physical PPU, FPGA or DUT
// evidence.

const firmwareFile = { name: "app.bin", mimeType: "application/octet-stream", buffer: FIRMWARE };

async function openEMode(page: Page) {
  await page.goto("/engineering");
  await page.getByRole("button", { name: /Programming|燒錄/ }).first().click();
  const workspace = page.locator('[data-programming-backend="manager"]');
  await expect(workspace.getByTestId("managed-backend")).toContainText("ONLINE");
  const job = page.getByRole("region", { name: "Engineering Programming Job" });
  await job.getByPlaceholder("Search ICPN / IC identifier...").fill("STM32F103");
  await job.getByRole("option", { name: /STM32F103C8T6/ }).click();
  return { workspace, job };
}

test.beforeEach(async ({ page }) => {
  // These workflow tests assert English UI copy; locale is explicit, not an implicit default.
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
});

test("EMode: New -> edit -> Save -> the Batch names only the saved revision", async ({ page }) => {
  const counters = await mockManager(page);
  const { workspace, job } = await openEMode(page);
  const select = job.getByLabel("Engineering Config");
  await expect(select).toHaveValue("builtin:z2-site2-stm32f103c8t6-operations");
  await expect(job.locator("[data-programming-profile-summary]")).toContainText(/Built-in|內建/);
  await expect(job.getByLabel("Job Completion Policy")).toHaveValue("NO_RESET");
  // Only what the Profile permits is selectable (the Route permits NO_RESET only).
  await expect(job.getByLabel("Job Completion Policy").locator('option[value="RESET_RUN"]')).toHaveJSProperty("disabled", true);

  await job.getByRole("button", { name: /^(New|新增)$/ }).click();
  const editor = job.getByRole("region", { name: "Config Editor" });
  await expect(editor.getByRole("tab")).toHaveCount(7);
  await editor.getByLabel("Profile display name").fill("Fast SWD");
  await editor.getByRole("tab", { name: /Provider (Settings|設定)/ }).click();
  await editor.getByLabel("SWD clock kHz").fill("2000");
  await expect(editor.getByLabel("SWD clock limits")).toContainText(/No manufacturer evidence|無原廠證據/);
  await editor.getByRole("tab", { name: "Memory Regions" }).click();
  await editor.getByLabel("Region size").fill("32768");
  await editor.getByRole("tab", { name: /Completion Policy|完成策略/ }).click();
  await expect(editor.getByLabel("Permit NO_RESET")).toBeDisabled();
  await expect(editor.getByLabel("Permit RESET_RUN")).toBeDisabled();
  await editor.getByRole("tab", { name: /Electrical \/ Hardware|電氣 \/ 硬體能力/ }).click();
  await expect(editor.getByLabel("Site hardware capability")).toContainText("programmable_vdd");
  await expect(editor.locator('[data-capability-state="UNSUPPORTED"]').first()).toBeVisible();
  await expect(editor.getByLabel("Power source").locator('option[value="ppu"]')).toHaveJSProperty("disabled", true);
  await editor.getByLabel("Reference manufacturer baseline").check();
  await expect(editor.locator("[data-profile-dirty-note]")).toBeVisible();
  await page.screenshot({ path: test.info().outputPath("emode-profile-editor.png"), fullPage: false });
  await editor.locator('[data-profile-action="save"]').click();
  await expect(job.locator("[data-programming-profile-notice]")).toContainText(/revision 1/);
  await expect(select).toHaveValue(/^user:/);
  await expect(job.locator("[data-programming-profile-summary]")).toContainText("Fast SWD · r1");
  await expect(job.locator("[data-programming-profile-summary]")).toContainText("SWD 2000 kHz");

  await workspace.getByLabel("Select SITE 2 for programming").check();
  await job.getByLabel("Engineering Programming Image file").setInputFiles(firmwareFile);
  const savedId = (await select.inputValue()).slice("user:".length);
  await confirmProgrammingStart(job.getByRole("button", { name: /START PROGRAMMING/ }));
  await expect.poll(() => counters.batches.length).toBe(1);
  const body = counters.batches[0].body;
  expect(body.profile).toEqual({ profile_id: savedId, revision: 1,
    snapshot_sha256: expect.stringMatching(/^[0-9a-f]{64}$/) });
  // NO_RESET is the default and is never sent as an explicit request.
  expect(body.target_finalization).toBeUndefined();
});

test("EMode: a revision conflict is shown and nothing is overwritten", async ({ page }) => {
  await mockManager(page, { profileConflict: true });
  const { job } = await openEMode(page);
  await job.getByRole("button", { name: /^(New|新增)$/ }).click();
  const editor = job.getByRole("region", { name: "Config Editor" });
  await editor.locator('[data-profile-action="save"]').click();
  await expect(job.locator("[data-programming-profile-notice]")).toContainText(/Revision (conflict|衝突)/);
  await expect(job.getByLabel("Engineering Config")).toHaveValue("builtin:z2-site2-stm32f103c8t6-operations");
  await expect(editor.locator("[data-profile-dirty-note]")).toBeVisible();
});

test("PMode selects and views a Profile but offers no Editor", async ({ page }) => {
  await mockManager(page, { ppus: [Z2] });
  await page.goto("/fleet");
  const factory = page.locator('main[data-programming-backend="manager"]');
  await expect(factory).toBeVisible();
  const job = page.getByRole("region", { name: "Production Programming Job" });
  await job.getByLabel("Target IC").fill("STM32F103");
  await job.getByRole("option", { name: /STM32F103C8T6/ }).click();
  await expect(job.getByLabel("Production Config")).toHaveValue("builtin:z2-site2-stm32f103c8t6-operations");
  await expect(job.getByLabel("Job Completion Policy")).toBeVisible();
  for (const name of [/^(New|新增)$/, /^(Edit|編輯)$/, /^(Duplicate|複製)$/, /^(Delete|刪除)$/]) {
    await expect(job.getByRole("button", { name })).toHaveCount(0);
  }
  await expect(job.getByRole("region", { name: "Config Editor" })).toHaveCount(0);
});

test("EMode Edit / Duplicate / Delete, then PMode runs the saved revision", async ({ page }) => {
  // Phase 4: one mock Manager store across EMode and PMode (same Browser).
  const counters = await mockManager(page, { ppus: [Z2] });
  const { job } = await openEMode(page);
  const select = job.getByLabel("Engineering Config");
  const summary = job.locator("[data-programming-profile-summary]");
  const notice = job.locator("[data-programming-profile-notice]");
  const editor = job.getByRole("region", { name: "Config Editor" });
  const save = editor.locator('[data-profile-action="save"]');
  const clock = async (khz: string) => {
    await editor.getByRole("tab", { name: /Provider (Settings|設定)/ }).click();
    await editor.getByLabel("SWD clock kHz").fill(khz);
  };

  await job.getByRole("button", { name: /^(New|新增)$/ }).click();
  await editor.getByLabel("Profile display name").fill("Fast SWD");
  await clock("2000");
  await save.click();
  await expect(notice).toContainText(/revision 1/);
  const savedId = (await select.inputValue()).slice("user:".length);

  await job.getByRole("button", { name: /^(Edit|編輯)$/ }).click();
  await expect(editor).toContainText(/revision 1/);
  await clock("3000");
  await save.click();
  await expect(notice).toContainText(/revision 2/);
  await expect(summary).toContainText("Fast SWD · r2");
  await expect(summary).toContainText("SWD 3000 kHz");

  await job.getByRole("button", { name: /^(Duplicate|複製)$/ }).click();
  await editor.getByRole("tab").first().click();          // General / IC Identity
  await expect(editor.getByLabel("Profile display name")).toHaveValue("Fast SWD (copy)");
  await save.click();
  await expect(notice).toContainText(/revision 1/);
  await expect(summary).toContainText("Fast SWD (copy) · r1");
  await expect(summary).toContainText("SWD 3000 kHz");
  const copyId = (await select.inputValue()).slice("user:".length);
  expect(copyId).not.toBe(savedId);
  await expect(select.locator('option[value^="user:"]')).toHaveCount(2);

  await job.getByRole("button", { name: /^(Delete|刪除)$/ }).click();
  await expect(notice).toContainText(/Deleted|已刪除/);
  await expect(select).toHaveValue("builtin:z2-site2-stm32f103c8t6-operations");
  await expect(select.locator('option[value^="user:"]')).toHaveCount(1);
  await expect(select.locator(`option[value="user:${copyId}"]`)).toHaveCount(0);

  // PMode selects the Profile EMode saved (selector only) and sends revision 2.
  await page.goto("/fleet");
  await expect(page.locator('main[data-programming-backend="manager"]')).toBeVisible();
  await expect(page.locator(".productionTreeFacility").first()).toBeVisible();
  await page.evaluate(() => document.querySelectorAll("details").forEach(item => { item.open = true; }));
  await page.getByLabel("Production Set lab z2 SITE-02").check();
  await page.getByRole("button", { name: "SET PRODUCTION SITES" }).click();
  const production = page.getByRole("region", { name: "Production Programming Job" });
  await production.getByLabel("Target IC").fill("STM32F103");
  await page.getByRole("option", { name: /STM32F103C8T6/ }).click();
  const pmode = production.getByLabel("Production Config");
  await pmode.selectOption(`user:${savedId}`);
  await expect(production.locator("[data-programming-profile-summary]")).toContainText("Fast SWD · r2");
  await production.getByLabel("Production Programming Image file").setInputFiles(firmwareFile);
  await confirmProgrammingStart(production.getByRole("button", { name: /START PROGRAMMING/ }));
  await expect.poll(() => counters.batches.length).toBe(1);
  expect(counters.batches[0].body.profile).toEqual({ profile_id: savedId, revision: 2,
    snapshot_sha256: expect.stringMatching(/^[0-9a-f]{64}$/) });
});

test("the user decides about pacing and the BSY check; the risk is shown before START and nothing is refused", async ({ page }) => {
  const counters = await mockManager(page, { programmingSettings: true });
  const { workspace, job } = await openEMode(page);
  await job.getByRole("button", { name: "New", exact: true }).click();
  const editor = job.getByRole("region", { name: "Config Editor" });
  await editor.getByLabel("Profile display name").fill("Paced");
  await editor.getByRole("tab", { name: "Provider Settings" }).click();
  const effective = editor.locator("[data-effective-programming]");
  const risk = (code: string) => editor.locator(`[data-programming-risk="${code}"]`);
  await expect(editor.locator("[data-manufacturer-reference]")).toContainText("40 / 52.5 / 70 µs");
  await expect(effective).toContainText("Pacing 0 µs · BSY ON");
  // A pacing of 0 keeps the check on, whatever the user chose.
  await editor.getByLabel("BSY check").uncheck();
  await expect(effective).toContainText("Pacing 0 µs · BSY ON");
  await expect(risk("BUSY_CHECK_OFF")).toHaveCount(0);
  await editor.getByLabel("Programming pacing us").fill("60");
  await expect(effective).toContainText("Pacing 60 µs · BSY OFF");
  await expect(risk("PACING_BELOW_MANUFACTURER_PROGRAM_TIME")).toContainText("writes can be lost");
  await expect(risk("BUSY_CHECK_OFF")).toHaveCount(0);
  // From the manufacturer's longest time on: no claim that writes get lost.
  await editor.getByLabel("Programming pacing us").fill("69");
  await expect(risk("PACING_BELOW_MANUFACTURER_PROGRAM_TIME")).toBeVisible();
  await editor.getByLabel("Programming pacing us").fill("70");
  await expect(risk("PACING_BELOW_MANUFACTURER_PROGRAM_TIME")).toHaveCount(0);
  await expect(risk("BUSY_CHECK_OFF")).toContainText("waits by time");
  // 64 KiB are 32,768 Flash writes: a hint only, the Manager checks the file.
  const time = editor.locator("[data-pacing-time]");
  await editor.getByLabel("Programming pacing us").fill("5493");
  await expect(time).toHaveCount(0);
  await editor.getByLabel("Programming pacing us").fill("5494");
  await expect(time).toContainText("at least 181 s, but one Job has 180 s");
  const save = editor.locator('[data-profile-action="save"]');
  await expect(save).toBeEnabled();
  for (const wrong of ["1000001", "80.5", "-1"]) {
    await editor.getByLabel("Programming pacing us").fill(wrong);
    await expect(save).toBeDisabled();
  }
  await editor.getByLabel("SWD clock kHz").fill("2000");
  await editor.getByLabel("Programming pacing us").fill("80");
  await expect(risk("BUSY_CHECK_OFF")).toBeVisible();
  await expect(risk("PACING_BELOW_MANUFACTURER_PROGRAM_TIME")).toHaveCount(0);
  await editor.getByText("All timing parameters").click();
  await expect(editor.getByLabel("Timing parameters").locator('[data-parameter-state="READ_ONLY"]')).toHaveCount(1);
  const parameter = (name: string) => editor.getByLabel("Timing parameters").getByRole("row").filter({ hasText: name });
  await expect(parameter("programming_pacing_us")).toContainText("80 us");
  await expect(parameter("job_timeout")).toContainText("CONFIGURABLE");
  await expect(parameter("job_timeout")).toContainText("180 s");
  await expect(parameter("hardware_watchdog")).toContainText("NOT_IMPLEMENTED");
  await save.click();
  await expect(job.locator("[data-programming-profile-summary]")).toContainText("Pacing 80 µs · BSY OFF");

  await workspace.getByLabel("Select SITE 2 for programming").check();
  await job.getByLabel("Engineering Programming Image file").setInputFiles(firmwareFile);
  const start = job.getByRole("button", { name: /START PROGRAMMING/ });
  const dialog = page.getByRole("dialog");
  await start.click();
  await expect(dialog).toContainText("Verify is recommended");
  await expect(dialog).not.toContainText("no Verify");
  await page.keyboard.press("Escape");
  // The Config decides the operations: one place to change them.
  await expect(job.getByLabel("Engineering operation verify")).toBeDisabled();
  await job.getByRole("button", { name: /^(Edit|編輯)$/ }).click();
  await editor.getByRole("tab", { name: /Job (Settings|設定)/ }).click();
  await editor.getByLabel("Config runs verify").uncheck();
  await editor.locator('[data-profile-action="save"]').click();
  await expect(job.locator("[data-programming-profile-notice]")).toContainText(/revision 2/);
  await start.click();
  await expect(dialog).toContainText("BSY check off and no Verify");
  await page.getByTestId("confirm-programming-start").click();
  await expect.poll(() => counters.batches.length).toBe(1);
  expect(counters.batches[0].body.operations).toEqual(["erase", "program"]);
});

test("a Provider without these settings shows who decides them and offers no field", async ({ page }) => {
  await mockManager(page);
  const { job } = await openEMode(page);
  await job.getByRole("button", { name: "New", exact: true }).click();
  const editor = job.getByRole("region", { name: "Config Editor" });
  await editor.getByRole("tab", { name: "Provider Settings" }).click();
  await expect(editor.locator("[data-manufacturer-reference]")).toContainText("NOT_DECLARED");
  await expect(editor.getByLabel("Programming pacing us")).toHaveCount(0);
  await editor.getByText("All timing parameters").click();
  await expect(editor.locator('[data-parameter-state="PROVIDER_MANAGED"]')).toHaveCount(1);
});

test("the unit timeouts, the polling interval and the Job Timeout are chosen in the Config and sent", async ({ page }) => {
  const counters = await mockManager(page, { programmingSettings: true });
  const { workspace, job } = await openEMode(page);
  await job.getByRole("button", { name: "New", exact: true }).click();
  const editor = job.getByRole("region", { name: "Config Editor" });
  const save = editor.locator('[data-profile-action="save"]');
  await editor.getByLabel("Profile display name").fill("Timed");
  await editor.getByRole("tab", { name: "Provider Settings" }).click();
  const effective = editor.locator("[data-effective-programming]");
  const risk = editor.locator('[data-programming-risk="ERASE_TIMEOUT_BELOW_MANUFACTURER_TIME"]');
  const field = (name: string) => editor.getByLabel(name, { exact: true });
  await expect(effective).toContainText("Program ≤ 100 ms · Erase ≤ 200 ms · Poll 0 µs");
  for (const [name, wrong, right] of [["Program Unit Timeout", ["0", "1001", "1.5"], "50"],
    ["Erase Unit Timeout", ["0", "2001", "x"], "39"], ["Busy Polling Interval", ["1001", "-1"], "500"]] as const) {
    for (const value of wrong) {
      await field(name).fill(value);
      await expect(save).toBeDisabled();
    }
    await field(name).fill(right);
    await expect(save).toBeEnabled();
  }
  await expect(effective).toContainText("Program ≤ 50 ms · Erase ≤ 39 ms · Poll 500 µs");
  // Shorter than the manufacturer's longest time: a warning, not a refusal.
  await expect(risk).toContainText("a good IC can end as FAIL");
  await field("Erase Unit Timeout").fill("40");
  await expect(risk).toHaveCount(0);
  // The polling interval must be shorter than both timeouts.
  await field("Program Unit Timeout").fill("1");
  await field("Busy Polling Interval").fill("1000");
  await expect(save).toBeDisabled();
  await field("Program Unit Timeout").fill("50");
  await field("Busy Polling Interval").fill("500");

  await editor.getByRole("tab", { name: /Job (Settings|設定)/ }).click();
  const timeout = field("Config Job Timeout");
  await expect(timeout).toHaveAttribute("placeholder", "180");
  for (const value of ["9", "301", "60.5"]) {
    await timeout.fill(value);
    await expect(save).toBeDisabled();
  }
  await timeout.fill("300");
  await expect(save).toBeEnabled();
  await save.click();
  await workspace.getByLabel("Select SITE 2 for programming").check();
  await job.getByLabel("Engineering Programming Image file").setInputFiles(firmwareFile);
  await job.getByRole("button", { name: /START PROGRAMMING/ }).click();
  await page.getByTestId("confirm-programming-start").click();
  await expect.poll(() => counters.batches.length).toBe(1);
  expect(counters.batches[0].body.job_timeout_s).toBe(300);
});
