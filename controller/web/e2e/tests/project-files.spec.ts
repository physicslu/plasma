import { expect, test, type Page } from "@playwright/test";
import { confirmProgrammingStart, programmingJobAction, programmingJobStatusValue } from "./programming-job-test-helpers";
import { commitProductionSites, programmingJob } from "./production-console-helpers";
import { FIRMWARE, IMAGE_A, mockManager, operationsRoute, Z2 } from "./managed-programming-helpers";

// #2052 P4 at the Browser boundary: Config Editor, Project files, Quick
// Programming, History. Mock Manager and Mock PPU: NOT hardware evidence.
const NATIVE = "customer.c8t6-native";
const MARK = "CUSTOMER / NOT QUALIFIED";
const native = { ...operationsRoute(), route_id: NATIVE, driver_abi: "plasma_swd_native:5", qualification: MARK, status: "VALID", route_sha256: "d".repeat(64) };
const app = { name: "app.bin", mimeType: "application/octet-stream", buffer: FIRMWARE };
const other = { ...app, name: "other.bin", buffer: Buffer.alloc(512, 7) };

/** `picker`: a browser with the Save File Picker; its files are kept in window.saved. */
async function openEMode(page: Page, options: Parameters<typeof mockManager>[1] = {}, picker = true) {
  await page.addInitScript(withPicker => {
    localStorage.setItem("plasma-locale", "en-US");
    const host = window as unknown as Record<string, unknown>;
    const saved: Array<{ name: string; size: number; asked: boolean }> = [];
    let asked = false;
    host.saved = saved;
    host.showSaveFilePicker = withPicker ? async ({ suggestedName }: { suggestedName: string }) => {
      if (host.cancelPicker) throw new DOMException("cancelled", "AbortError");
      asked = true;
      const name = (host.nextName as string) ?? suggestedName;
      return { name, createWritable: async () => ({
        write: async (blob: Blob) => { saved.push({ name, size: blob.size, asked }); asked = false; }, close: async () => {} }) };
    } : undefined;
  }, picker);
  const counters = await mockManager(page, { ppus: [Z2], configs: true, programmingSettings: true, customerRoutes: [native], ...options });
  await page.goto("/engineering");
  await expect(page.getByTestId("managed-backend")).toContainText("ONLINE");
  const job = page.getByRole("region", { name: "Engineering Programming Job" });
  const source = (name: string) => job.getByRole("radio", { name, exact: true }).click();
  const chooseIc = async () => {
    await job.getByLabel("Target IC").fill("STM32F103");
    await job.getByRole("option", { name: /STM32F103C8T6/ }).click();
  };
  return { counters, job, source, chooseIc, files: job.getByRole("group", { name: "Project file" }),
    start: programmingJobAction(job, "start"), firmware: job.getByLabel("Engineering Programming Image file"),
    status: programmingJobStatusValue(job), site: page.getByLabel("Select SITE 2 for programming") };
}
const saved = (page: Page) => page.evaluate(() => (window as unknown as { saved: unknown[] }).saved);

test("Config with a customer native Route -> Project -> START: every setting comes from the Editor", async ({ page }) => {
  const ui = await openEMode(page);
  await ui.source("Project");
  await expect(ui.status).toHaveText("PROJECT REQUIRED");
  await ui.chooseIc();
  const config = ui.job.getByLabel("Engineering Config", { exact: true });
  await expect(config.locator("option:checked")).toHaveText("Official Config · STM32F103C8T6");
  await config.selectOption(`builtin:${NATIVE}`);
  await expect(ui.job.locator("[data-customer-route]")).toHaveText(MARK);
  await expect(ui.files.getByRole("button", { name: "Save Project" })).toBeDisabled();

  await ui.job.getByRole("button", { name: "New", exact: true }).click();
  const editor = ui.job.getByRole("region", { name: "Config Editor" });
  await editor.getByLabel("Profile display name").fill("Native 80");
  await editor.getByRole("tab", { name: "Provider Settings" }).click();
  await editor.getByLabel("Programming pacing us").fill("80");
  await editor.getByLabel("BSY check").uncheck();
  await editor.getByRole("tab", { name: "Job Settings" }).click();
  // An Image for another board is shown and cannot be chosen.
  await expect(editor.getByLabel("Config FPGA Image").locator("option", { hasText: "other-board" })).toHaveJSProperty("disabled", true);
  await editor.getByLabel("Config FPGA Image").selectOption(IMAGE_A.fpga_package_sha256);
  await editor.getByLabel("Config runs verify").uncheck();
  await expect(editor.locator('[data-programming-risk="BUSY_CHECK_OFF_NO_VERIFY"]')).toBeVisible();
  await editor.getByLabel("Config runs verify").check();
  await editor.getByLabel("Config Job Retry").selectOption("2");
  await editor.locator('[data-profile-action="save"]').click();
  await expect(ui.job.locator("[data-programming-profile-notice]")).toContainText("Saved revision 1");
  await editor.locator('[data-profile-action="close"]').click();

  await ui.firmware.setInputFiles(app);
  await ui.files.getByRole("button", { name: "Save Project" }).click();
  await expect(ui.files.locator("[data-project-name]")).toHaveText("app.plasma");
  expect(ui.counters.projects[0]).toMatchObject({ icpn: "STM32F103C8T6", image_filename: "app.bin", config: { revision: 1 } });
  expect(await saved(page)).toMatchObject([{ name: "app.plasma", asked: true }]);
  const summary = ui.job.locator("[data-programming-setup]");
  for (const text of ["Native 80 · r1", MARK, NATIVE, IMAGE_A.image_id, "Pacing 80 µs · BSY OFF", "ERASE → PROGRAM → VERIFY"]) await expect(summary).toContainText(text);
  await expect(ui.job.getByLabel("Site Retry Limit")).toHaveValue("2");
  await expect(ui.job.getByLabel("Site Retry Limit")).toBeDisabled();
  await expect(ui.job.getByLabel("Engineering operation verify")).toBeDisabled();
  await expect(ui.job.getByLabel("Target IC")).toHaveValue("STM32F103C8T6");
  await expect(ui.job.getByLabel("Target IC")).toBeDisabled();

  await ui.site.check();
  await ui.start.click();
  const dialog = page.getByRole("dialog");
  for (const text of ["app.plasma", "app.bin", MARK, "Pacing 80 µs · BSY OFF"]) await expect(dialog).toContainText(text);
  await page.getByTestId("confirm-programming-start").click();
  await expect.poll(() => ui.counters.batches.length).toBe(1);
  // The file is the one authority: nothing it decides is said a second time.
  expect(Object.keys(ui.counters.batches[0].body).sort()).toEqual(["project_base64", "project_filename", "repeat",
    "replace_ic_before_next_cycle", "start_id", "stop_policy", "targets"]);
  expect(ui.counters.batches[0].body.project_filename).toBe("app.plasma");
  await expect(page.locator('[data-result="PASS"]')).toBeVisible({ timeout: 20_000 });
});

test("Save writes the same file again, Save As another one; changed firmware runs only after a Save", async ({ page }) => {
  const ui = await openEMode(page);
  await ui.source("Project");
  await ui.chooseIc();
  await ui.site.check();
  await ui.firmware.setInputFiles(app);
  await ui.files.getByRole("button", { name: "Save Project" }).click();
  await expect(ui.status).toHaveText("BATCH READY");
  expect(ui.counters.projects[0].config).toEqual({ official: "physical" });
  await expect(ui.job.locator("[data-programming-setup]")).toContainText("OFFICIAL");

  await ui.firmware.setInputFiles(other);
  await expect(ui.files.locator("[data-project-name]")).toHaveText("app.plasma *");
  await expect(ui.status).toHaveText("PROJECT NOT SAVED");
  await expect(ui.start).toBeDisabled();
  await ui.files.getByRole("button", { name: "Save Project" }).click();
  await expect(ui.status).toHaveText("BATCH READY");
  // The frozen Config of the open file, not one that may have changed since.
  expect(Object.keys(ui.counters.projects[1].config as object)).toEqual(["project_base64"]);
  await expect(ui.job.locator("[data-programming-setup]")).toContainText("other.bin");

  await page.evaluate(() => { (window as unknown as Record<string, unknown>).nextName = "Line 2.plasma"; });
  await ui.files.getByRole("button", { name: "Save As…" }).click();
  await expect(ui.files.locator("[data-project-name]")).toHaveText("Line 2.plasma");
  expect(ui.counters.projects).toHaveLength(2);  // the same bytes: the Manager is not asked
  expect(await saved(page)).toMatchObject([{ name: "app.plasma", asked: true }, { name: "app.plasma", asked: false }, { name: "Line 2.plasma", asked: true }]);

  await ui.files.getByRole("button", { name: "New Project" }).click();
  await expect(ui.status).toHaveText("PROJECT REQUIRED");
  await page.evaluate(() => { (window as unknown as Record<string, unknown>).cancelPicker = true; });
  await ui.firmware.setInputFiles(app);
  await ui.files.getByRole("button", { name: "Save Project" }).click();
  await expect(ui.files.locator("[data-project-notice]")).toHaveText("Not saved.");
  await expect(ui.status).toHaveText("PROJECT REQUIRED");
  expect(ui.counters.batches).toEqual([]);
});

test("a browser without the picker downloads the Project; PMode opens that file and only runs it", async ({ page }) => {
  const ui = await openEMode(page, {}, false);
  await ui.source("Project");
  await ui.chooseIc();
  await ui.firmware.setInputFiles(app);
  const waiting = page.waitForEvent("download");
  await ui.files.getByRole("button", { name: "Save Project" }).click();
  const download = await waiting;
  expect(download.suggestedFilename()).toBe("app.plasma");
  const path = test.info().outputPath("app.plasma");
  await download.saveAs(path);

  await page.goto("/fleet");
  await commitProductionSites(page, "lab", "z2", [2]);
  const job = programmingJob(page);
  await job.getByRole("radio", { name: "Project", exact: true }).click();
  await expect(programmingJobStatusValue(job)).toHaveText("PROJECT REQUIRED");
  await expect(job.getByRole("group", { name: "Project file" }).getByRole("button")).toHaveText(["Open Project…"]);
  await expect(job.getByLabel("Production Config", { exact: true })).toBeHidden();
  await job.getByLabel("Project file to open").setInputFiles(path);
  await expect(job.locator("[data-programming-setup]")).toContainText("OFFICIAL");
  await expect(job.getByLabel("Target IC")).toHaveValue("STM32F103C8T6");
  await confirmProgrammingStart(programmingJobAction(job, "start"));
  await expect.poll(() => ui.counters.batches.length).toBe(1);
  expect(ui.counters.batches[0].body).toMatchObject({ project_filename: "app.plasma", targets: [{ ppu_alias: "z2", site_ids: [2] }] });
  expect(ui.counters.batches[0].body).not.toHaveProperty("retry_limit");
  await expect(programmingJobStatusValue(job)).toHaveText("SUCCESS", { timeout: 20_000 });
  await expect(page.getByText("Project app.plasma · OFFICIAL")).toBeVisible();
});

test("a refused Project file is reported and opens nothing", async ({ page }) => {
  const ui = await openEMode(page, { projectError: { code: "project_route_changed", message: "the Programming Route is not the one of this Project" } });
  await ui.source("Project");
  await ui.job.getByLabel("Project file to open").setInputFiles({ ...app, name: "bad.plasma" });
  await expect(ui.files.getByRole("alert")).toContainText("project_route_changed");
  await expect(ui.files.locator("[data-project-name]")).toHaveText("No Project open");
  await expect(ui.start).toBeDisabled();
});

test("a Batch answer for another Project is held, never resent", async ({ page }) => {
  const ui = await openEMode(page, { answeredProject: "f".repeat(64) });
  await ui.source("Project");
  await ui.chooseIc();
  await ui.site.check();
  await ui.firmware.setInputFiles(app);
  await ui.files.getByRole("button", { name: "Save Project" }).click();
  await confirmProgrammingStart(ui.start);
  await expect(page.getByTestId("managed-start-hold")).toBeVisible();
  expect(ui.counters.batches).toHaveLength(1);
});

test("Quick Programming needs the IC and the firmware, and says nothing else", async ({ page }) => {
  const ui = await openEMode(page);
  await ui.source("Quick Programming");
  await ui.chooseIc();
  await ui.site.check();
  await expect(ui.job.getByLabel("Engineering Config", { exact: true })).toBeHidden();
  await expect(ui.job.locator("[data-programming-setup]")).toContainText("Official Config");
  await ui.firmware.setInputFiles(app);
  await confirmProgrammingStart(ui.start);
  await expect.poll(() => ui.counters.batches.length).toBe(1);
  expect(ui.counters.batches[0].body).toMatchObject({ quick: true, icpn: "STM32F103C8T6", image_filename: "app.bin" });
  for (const key of ["operations", "retry_limit", "target_finalization", "route_id", "profile"]) expect(ui.counters.batches[0].body).not.toHaveProperty(key);
  await expect(page.locator('[data-result="PASS"]')).toBeVisible({ timeout: 20_000 });
});

test("without an Official Config there is no Quick Programming", async ({ page }) => {
  const ui = await openEMode(page, { configs: false });
  await ui.source("Quick Programming");
  await ui.chooseIc();
  await expect(ui.status).toHaveText("NO OFFICIAL CONFIG");
  await expect(ui.start).toBeDisabled();
});

test("a Config that names an FPGA Image never runs where that Image would not be checked", async ({ page }) => {
  const ui = await openEMode(page);
  await ui.chooseIc();
  await ui.site.check();
  await ui.firmware.setInputFiles(app);
  await expect(ui.status).toHaveText("BATCH READY");
  await ui.job.getByRole("button", { name: "Duplicate" }).click();
  await ui.job.locator('[data-profile-action="save"]').click();
  await expect(ui.status).toHaveText("PROJECT REQUIRED");
  await expect(ui.start).toBeDisabled();
});

test("History names the Project file, Quick Programming and what SAFE_OFF was", async ({ page }) => {
  const receipt = { run_id: "r", job_id: "j", job_state: "success", safe_off: true, job_binding_confirmed: true };
  await openEMode(page, { history: [
    { seq: 0, type: "cycle", batch_id: "1".repeat(32), ppu_alias: "z2", site_id: 2, cycle_index: 1, outcome: "PASS", settled_at: "2026-12-31T10:00:00+00:00", receipt,
      project: { project_id: "a".repeat(64), filename: "Line 1.plasma", qualification: MARK } },
    { seq: 1, type: "cycle", batch_id: "2".repeat(32), ppu_alias: "z2", site_id: 2, cycle_index: 1, outcome: "FAIL", reason: "VERIFY", receipt: { ...receipt, safe_off: false },
      quick_programming: { qualification: "OFFICIAL" } }] });
  await page.getByRole("navigation", { name: "Engineering Mode" }).getByRole("button", { name: "History", exact: true }).click();
  await page.getByRole("button", { name: "Load", exact: true }).click();
  const rows = page.getByRole("table", { name: "Programming records" }).locator("tbody tr");
  await expect(rows).toHaveCount(2);
  for (const text of ["2026-12-31 10:00:00", "PASS", "Project · Line 1.plasma", MARK, "VERIFIED"]) await expect(rows.nth(1)).toContainText(text);
  for (const text of ["FAIL · VERIFY", "Quick Programming", "OFFICIAL", "NOT VERIFIED"]) await expect(rows.nth(0)).toContainText(text);
});

test("History shows the newest record first, also when records arrive between two pages", async ({ page }) => {
  const day = new Date().toISOString().slice(0, 10);
  const record = (seq: number) => ({ seq, type: "cycle", batch_id: "1".repeat(32), ppu_alias: "z2", site_id: 2, cycle_index: seq + 1,
    outcome: "PASS", settled_at: new Date(Date.parse(`${day}T00:00:00Z`) + seq * 60_000).toISOString() });
  const history = Array.from({ length: 250 }, (_, seq) => record(seq));
  await openEMode(page, { history });
  await page.getByRole("navigation", { name: "Engineering Mode" }).getByRole("button", { name: "History", exact: true }).click();
  await page.getByRole("button", { name: "Load", exact: true }).click();
  const table = page.getByRole("table", { name: "Programming records" }).locator("tbody tr");
  const more = page.getByRole("button", { name: "Load more", exact: true });
  const cycles = () => table.evaluateAll(all => all.map(row => Number(/Cycle (\d+)/.exec(row.textContent ?? "")?.[1])));
  const down = (from: number, to: number) => Array.from({ length: from - to + 1 }, (_, index) => from - index);
  await expect.poll(cycles).toEqual(down(250, 151));
  await expect(page.getByText("100 / 250")).toBeVisible();
  history.push(record(250), record(251));
  await more.click();
  await expect.poll(cycles).toEqual(down(250, 51));
  await more.click();
  await expect.poll(cycles).toEqual(down(250, 1));
  await expect(more).toHaveCount(0);
  const times = await table.locator("td:first-child").allTextContents();
  expect(times).toEqual([...times].sort().reverse());
  await page.getByRole("button", { name: "Load", exact: true }).click();
  await expect.poll(cycles).toEqual(down(252, 153));
});
