import { spawn, type ChildProcess } from "node:child_process";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { createServer } from "node:net";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { createInterface, type Interface } from "node:readline";
import { expect, test, type Page } from "@playwright/test";
import { batchRuns, imagePattern, managerBatch, observeManagedTraffic, settledManagerBatch } from "./mock-cd-managed-helpers";
import { confirmProgrammingStart, programmingJobAction, programmingJobStatusValue } from "./programming-job-test-helpers";

// #2052 P4, the whole way of a customer native Route through the product Console,
// its BFF, a real Manager and a PPU whose Runtime, Site Worker and native C program
// are real. FPGA IP and chip are simulated: NOT hardware evidence.
const ROOT = fileURLToPath(new URL("../../../..", import.meta.url));
const FIXTURE = join(ROOT, "controller/integration/tests/fixtures/native-project-stack.py");
const ROUTE = "customer.native-c8t6";
const MARK = "CUSTOMER / NOT QUALIFIED";
const IMAGE_ID = "z2-swd-opp-v1-cd216fca3509";
const firmware = { name: "line.bin", mimeType: "application/octet-stream", buffer: imagePattern(4096, 0, 0x5a) };
const sha = (bytes: Buffer) => createHash("sha256").update(bytes).digest("hex");

type Facts = { programmer_sha256: string; fpga_image: string | null; argvs: string[][]; flash_sha256: string; gaps_us: number[]; files: string[] };
let ppu: ChildProcess, web: ChildProcess, lines: Interface, base: string;

async function freePort(): Promise<number> {
  const server = createServer().listen(0, "127.0.0.1");
  await once(server, "listening");
  const { port } = server.address() as { port: number };
  await new Promise(resolve => server.close(resolve));
  return port;
}
async function ask(command = "facts"): Promise<Facts> {
  const answer = once(lines, "line");
  ppu.stdin!.write(`${command}\n`);
  return JSON.parse((await answer)[0]) as Facts;
}

test.describe.configure({ mode: "serial" });

test.beforeAll(async () => {
  test.setTimeout(90_000);
  const [managerPort, webPort] = [await freePort(), await freePort()];
  ppu = spawn(process.env.PYTHON ?? "python", [FIXTURE, String(managerPort)], { stdio: ["pipe", "pipe", "inherit"] });
  lines = createInterface({ input: ppu.stdout! });
  await Promise.race([once(lines, "line"), once(ppu, "exit").then(() => { throw new Error("the PPU fixture ended early"); })]);
  base = `http://127.0.0.1:${webPort}`;
  web = spawn("node", ["dist/standalone/server.js"], { cwd: join(ROOT, "controller/web"), stdio: "inherit", env: { ...process.env,
    PLASMA_FLEET_UI_ENABLED: "1", PLASMA_MANAGER_API_URL: `http://127.0.0.1:${managerPort}`, PLASMA_CONTROL_STATION_MODE: "managed",
    PLASMA_MANAGER_PPU_ALIAS: "sim", HOST: "127.0.0.1", PORT: String(webPort) } });
  await expect.poll(async () => (await fetch(`${base}/api/manager/registry/sim/bootstrap/programming/routes`).catch(() => null))?.status,
    { timeout: 60_000 }).toBe(200);
});
test.afterAll(async () => {
  web?.kill();
  ppu?.stdin?.end();
  if (ppu?.exitCode === null) await once(ppu, "exit");
});

async function openEMode(page: Page) {
  // No Save File Picker: the Project comes as a download, so the test holds the real file.
  await page.addInitScript(() => { localStorage.setItem("plasma-locale", "en-US");
    (window as unknown as Record<string, unknown>).showSaveFilePicker = undefined; });
  await page.goto(`${base}/engineering`);
  await expect(page.getByTestId("managed-backend")).toContainText("ONLINE", { timeout: 30_000 });
  const job = page.getByRole("region", { name: "Engineering Programming Job" });
  return { job, start: programmingJobAction(job, "start"), status: programmingJobStatusValue(job),
    files: job.getByRole("group", { name: "Project file" }), site: page.getByLabel("Select SITE 2 for programming") };
}
const chooseIc = async (page: Page, job: ReturnType<Page["getByRole"]>) => {
  await job.getByLabel("Target IC").fill("STM32F103C8T6");
  await job.getByRole("option", { name: /^STM32F103C8T6(\s|$)/ }).first().click();
};
/** The settled Batch of the last START and its one Run on Site 2. */
async function settled(page: Page, traffic: ReturnType<typeof observeManagedTraffic>, index: number) {
  await expect.poll(() => traffic.batches[index]?.batchId, { timeout: 30_000 }).toMatch(/^[0-9a-f]{32}$/);
  const request = { get: (path: string) => page.request.get(`${base}${path}`) } as unknown as typeof page.request;
  const batch = await settledManagerBatch(request, traffic.batches[index].batchId!);
  return { batch: batch as unknown as Record<string, never> & typeof batch, runs: await batchRuns(request, batch) };
}
let project = "";

test("Config Editor -> Save Project -> Open Project -> START -> Batch -> Receipt", async ({ page }) => {
  const traffic = observeManagedTraffic(page);
  const { job, files } = await openEMode(page);
  await job.getByRole("radio", { name: "Project", exact: true }).click();
  await chooseIc(page, job);
  await job.getByLabel("Engineering Config", { exact: true }).selectOption(`builtin:${ROUTE}`);
  await job.getByRole("button", { name: "New", exact: true }).click();
  const editor = job.getByRole("region", { name: "Config Editor" });
  await editor.getByLabel("Profile display name").fill("Native 80");
  await editor.getByRole("tab", { name: "Provider Settings" }).click();
  await editor.getByLabel("Programming pacing us").fill("80");
  await editor.getByLabel("BSY check").uncheck();
  await editor.getByRole("tab", { name: "Job Settings" }).click();
  const image = editor.getByLabel("Config FPGA Image");
  await image.selectOption(await image.locator("option", { hasText: IMAGE_ID }).getAttribute("value") ?? "");
  await editor.getByLabel("Config Completion Policy").selectOption("RESET_RUN");
  await editor.getByLabel("Config Job Retry").selectOption("2");
  await editor.locator('[data-profile-action="save"]').click();
  await expect(job.locator("[data-programming-profile-notice]")).toContainText("Saved revision 1");
  await editor.locator('[data-profile-action="close"]').click();

  await job.getByLabel("Engineering Programming Image file").setInputFiles(firmware);
  const download = page.waitForEvent("download");
  await files.getByRole("button", { name: "Save Project" }).click();
  project = test.info().outputPath("line.plasma");
  await (await download).saveAs(project);
  const kept = (await ask()).files;
  expect(kept.filter(name => /project|plasma/i.test(name))).toEqual([]);

  // A new page knows nothing: everything below comes from the file.
  await page.goto("about:blank");
  const opened = await openEMode(page);
  await opened.job.getByRole("radio", { name: "Project", exact: true }).click();
  await opened.job.getByLabel("Project file to open").setInputFiles(project);
  const summary = opened.job.locator("[data-programming-setup]");
  for (const text of ["Native 80 · r1", MARK, ROUTE, IMAGE_ID, "Pacing 80 µs · BSY OFF", "ERASE → PROGRAM → VERIFY", "RESET_RUN", "line.bin"]) {
    await expect(summary).toContainText(text);
  }
  expect((await ask()).files).toEqual(kept);  // Save and Open leave nothing on the Controller
  await opened.site.check();
  await expect(opened.status).toHaveText("BATCH READY");
  await confirmProgrammingStart(opened.start);

  const { batch, runs } = await settled(page, traffic, 0);
  const facts = await ask();
  await test.info().attach("batch-run-facts", { body: JSON.stringify({ batch, runs, facts }, null, 1), contentType: "application/json" });
  expect(batch.outcome).toBe("PASS");
  expect(traffic.batches[0].body).not.toHaveProperty("route_id");
  expect(batch).toMatchObject({ icpn: "STM32F103C8T6", operations: ["erase", "program", "verify"], target_finalization: "RESET_RUN",
    ppu_class: "physical", policy: { retry_limit: 2 }, customer_route: { route_id: ROUTE },
    project: { filename: "line.plasma", qualification: MARK, fpga_image: { image_id: IMAGE_ID },
      config: { kind: "customer", display_name: "Native 80", revision: 1 },
      programmer: { component: "native-programmer", executable_sha256: facts.programmer_sha256 } } });
  expect(runs).toHaveLength(1);
  const { plan, receipt } = runs[0].run as unknown as Record<string, Record<string, unknown>>;
  expect(plan.programmer).toMatchObject({ component: "native-programmer", executable_sha256: facts.programmer_sha256 });
  expect(receipt).toMatchObject({ job_state: "success", safe_off: true, target: "STM32F103C8T6",
    observed_operations: ["erase", "program", "verify"], observed_image_sha256: sha(firmware.buffer), readback_sha256: sha(firmware.buffer),
    provider_settings: { planned: { programming_pacing_us: 80, busy_check_enable: false } },
    finalization: { requested: "RESET_RUN", execution: "SUCCEEDED" } });
  expect(receipt.observed_resource_set_sha256).toBe(receipt.expected_resource_set_sha256);
  // And what really ran: the PPU loaded this Image, the program got these settings,
  // the chip saw at least 80 us between two writes, and it holds the firmware.
  expect(facts.fpga_image).toBe(IMAGE_ID);
  expect(facts.argvs).toHaveLength(1);
  expect(facts.argvs[0]).toEqual(expect.arrayContaining(["pacing_us=80", "busy_check=0"]));
  expect(facts.gaps_us[0]).toBeGreaterThanOrEqual(80);
  const whole = Buffer.concat([firmware.buffer, Buffer.alloc(65536 - firmware.buffer.length, 0x11)]);
  expect(facts.flash_sha256).toBe(sha(whole));
});

/** Open the saved Project in a new page and START it. */
async function startProject(page: Page) {
  const traffic = observeManagedTraffic(page);
  const { job, start, status, site } = await openEMode(page);
  await job.getByRole("radio", { name: "Project", exact: true }).click();
  await job.getByLabel("Project file to open").setInputFiles(project);
  await site.check();
  await expect(status).toHaveText("BATCH READY");
  await confirmProgrammingStart(start);
  return traffic;
}
const runProject = async (page: Page) => settled(page, await startProject(page), 0);

test("Export Project -> Import on a Controller without the Programmer Package -> START", async ({ page }) => {
  const traffic = observeManagedTraffic(page);
  const first = await openEMode(page);
  await first.job.getByRole("radio", { name: "Project", exact: true }).click();
  await first.job.getByLabel("Project file to open").setInputFiles(project);
  const download = page.waitForEvent("download");
  await first.files.getByRole("button", { name: "Export Project…" }).click();
  const exported = test.info().outputPath("line.plasma-export");
  expect((await download).suggestedFilename()).toBe("line.plasma-export");
  await (await download).saveAs(exported);

  const packages = (files: string[]) => files.filter(name => /^programmer-packages\/./.test(name));
  expect(packages((await ask()).files)).toHaveLength(1);
  expect(packages((await ask("forget-package")).files)).toEqual([]);
  await page.goto("about:blank");
  const { job, start, status, site } = await openEMode(page);
  await job.getByRole("radio", { name: "Project", exact: true }).click();
  await job.getByLabel("Project file to open").setInputFiles(exported);
  await expect(job.locator("[data-project-name]")).toHaveText("line.plasma");
  expect(packages((await ask()).files)).toHaveLength(1);
  await site.check();
  await expect(status).toHaveText("BATCH READY");
  await confirmProgrammingStart(start);
  const { batch, runs } = await settled(page, traffic, 0);
  expect(batch).toMatchObject({ outcome: "PASS", project: { qualification: MARK } });
  expect(runs).toHaveLength(1);
});

test("Job Retry of the Config takes effect: a chip that loses a write fails three times", async ({ page }) => {
  await ask("fault drop-write=100");
  const { batch, runs } = await runProject(page);
  await ask("fault ");
  expect(batch.outcome).toBe("FAIL");
  expect(runs.map(item => item.run.outcome)).toEqual(["FAIL", "FAIL", "FAIL"]);
});

test("another Programmer on the PPU is refused before any Job", async ({ page }) => {
  const before = (await ask("programmer other")).argvs.length;
  const { batch, runs } = await runProject(page);
  const after = await ask("programmer released");
  expect(batch.outcome).not.toBe("PASS");
  expect(JSON.stringify(batch)).toMatch(/programmer_identity_mismatch/i);
  expect(runs).toEqual([]);
  expect(after.argvs.length).toBe(before);
});

test("another FPGA Image than the one of the Project programs nothing", async ({ page }) => {
  // #2107: the PPU proves that it touched nothing. The Site waits for the operator
  // with the real reason; it is no FAIL and nothing is sent again by itself.
  const before = await ask("image other");
  const traffic = await startProject(page);
  const job = page.getByRole("region", { name: "Engineering Programming Job" });
  const log = page.getByLabel("Engineering job log");
  await expect(log).toContainText("OPF_FPGA_IDENTITY_UNVERIFIED", { timeout: 60_000 });
  await expect(log).toContainText("AWAITING CONTINUE 1 SITE_DENIED_BEFORE_HARDWARE");
  await expect.poll(() => traffic.batches[0]?.batchId).toMatch(/^[0-9a-f]{32}$/);
  const request = { get: (path: string) => page.request.get(`${base}${path}`) } as unknown as typeof page.request;
  const waiting = await managerBatch(request, traffic.batches[0].batchId!);
  expect(waiting.outcome).toBeNull();
  expect(waiting.units.map(unit => unit.cycle)).toMatchObject([
    { state: "AWAITING_CONTINUE", wait_reason: "SITE_DENIED_BEFORE_HARDWARE", settled: 0, fail: 0 }]);
  const attempts = waiting.attempts.length;
  await page.waitForTimeout(2_000);
  expect((await managerBatch(request, waiting.batch_id)).attempts).toHaveLength(attempts);

  await programmingJobAction(job, "abort").click();
  const { batch } = await settled(page, traffic, 0);
  const after = await ask("image loaded");
  expect(batch.outcome).not.toBe("PASS");
  expect([after.argvs.length, after.flash_sha256]).toEqual([before.argvs.length, before.flash_sha256]);
});

test("Quick Programming takes the Official Config only, never the native one, and leaves no Project", async ({ page }) => {
  // This PPU has no OpenOCD, which the Official Config needs.
  const traffic = observeManagedTraffic(page);
  const before = await ask();
  const { job, start, site } = await openEMode(page);
  await job.getByRole("radio", { name: "Quick Programming", exact: true }).click();
  await chooseIc(page, job);
  await site.check();
  await job.getByLabel("Engineering Programming Image file").setInputFiles(firmware);
  await confirmProgrammingStart(start);
  const { batch, runs } = await settled(page, traffic, 0);
  const after = await ask();
  expect(batch.outcome).not.toBe("PASS");
  expect(JSON.stringify(batch)).toMatch(/programmer_identity_not_reported/i);
  expect(batch).not.toHaveProperty("project");
  expect(runs).toEqual([]);
  expect(after.argvs.length).toBe(before.argvs.length);
  expect(after.files.filter(name => /project|plasma/i.test(name))).toEqual([]);
});
