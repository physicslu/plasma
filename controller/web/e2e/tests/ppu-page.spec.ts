import { expect, test, type Page } from "@playwright/test";
import { Z2, mockManager, type MockPpu } from "./managed-programming-helpers";

// The one PPU page: add, pair, register, update, disable and remove. The
// Manager is mocked at the Browser boundary; this is NOT physical evidence.

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
});

const json = (body: unknown, status = 200) => ({ status, contentType: "application/json", body: JSON.stringify(body) });
const platform = (page: Page) => page.getByRole("region", { name: "PPU Platform Release", exact: true });
const INVENTORY = {
  schema: "plasma.ppu.platform-inventory.v1",
  components: [{ id: "runtime-release", version: "0.2.1", installed: true, integrity: "VERIFIED", running: true, active: true, qualification: "UNKNOWN" }],
  compatibility: [{ check: "runtime_release_target", result: "PASS" }],
};

/** The mock Manager plus a Registry, pairing and Inventory that follow the writes. */
async function open(page: Page, ppus: MockPpu[], options: { bootstrap?: "missing"; hold?: Promise<void> } = {}) {
  const counters = await mockManager(page, { ppus });
  const writes: Array<[string, unknown]> = [];
  const entry = (ppu: MockPpu) => ({ alias: ppu.alias, endpoint: "http://192.0.2.10:18080", lifecycle: ppu.lifecycle ?? "commissioned", registered_at: "", updated_at: "" });
  const registry = () => ({ ok: true, service: "plasma-manager", contract_version: "1", mutable: true, storage: "file", ppus: ppus.map(entry) });
  await page.route(/\/api\/manager\/registry$/, r => {
    if (r.request().method() !== "POST") return r.fulfill(json(registry()));
    const body = r.request().postDataJSON();
    writes.push(["add", body]);
    ppus.push({ ...Z2, alias: body.alias, ppuId: `${body.alias}-hil`, lifecycle: "pending", paired: false, operationState: "IDLE" });
    return r.fulfill(json({ ok: true, entry: entry(ppus.at(-1)!), registry: registry() }));
  });
  await page.route(/\/api\/manager\/registry\/[^/]+$/, r => {
    const alias = new URL(r.request().url()).pathname.split("/")[4];
    const index = ppus.findIndex(ppu => ppu.alias === alias);
    writes.push([`${r.request().method()} ${alias}`, r.request().postDataJSON()]);
    const removed = entry(ppus[index]);
    if (r.request().method() === "DELETE") ppus.splice(index, 1);
    else ppus[index].lifecycle = r.request().postDataJSON().lifecycle;
    return r.fulfill(json({ ok: true, entry: removed, removed, registry: registry() }));
  });
  await page.route(/\/registry\/[^/]+\/bootstrap$/, async r => {
    if (options.bootstrap === "missing") return r.fulfill(json({ ok: false, error: { message: "not found" } }, 404));
    const alias = new URL(r.request().url()).pathname.split("/")[4];
    const ppu = ppus.find(item => item.alias === alias)!;
    const paired = ppu.paired ?? true;
    return r.fulfill(json({
      ok: true, ppu_alias: alias, bootstrap_endpoint_policy: "same-host:18081",
      pairing: { paired, device_id: paired ? "device" : null, device_match: true, device_authenticated: paired,
        authentication: paired ? "PROVEN" : "NOT_PAIRED", credential_persistence: "file", updated_at: "" },
      bootstrap: { schema_version: 1, bootstrap: { api_version: "1", version: "0.1.0", state: "bootstrap_ready" },
        identity: { device_id: "device", ppu_id: null, facility_id: null, hardware_revision: null },
        runtime: { state: ppu.runtimeState ?? "runtime_active", release_id: "r", product_version: "0.2.1", git_sha: "a".repeat(40), target: "linux-armv7l", reason: null },
        fpga: {}, capabilities: { runtime_deployment: true, identity_update: false, fpga_update: false }, inventory: INVENTORY,
        deployment: ppu.deploymentState ? { transaction_id: "t", state: ppu.deploymentState, upload_id: "u", started_at_epoch_s: 0, updated_at_epoch_s: 0, error: null, result: null } : null,
        operation: { schema: "plasma.ppu.operation.v1", reason: null, deployment: null, operation_state: ppu.operationState ?? "IDLE" } },
    }));
  });
  await page.route(/\/bootstrap\/enrollment$/, async r => {
    const alias = new URL(r.request().url()).pathname.split("/")[4];
    const body = r.request().postDataJSON();
    writes.push([`enroll ${alias}`, body]);
    await options.hold;
    if (body.step === "start") return r.fulfill(json({ ok: true, state: "AWAITING_BUTTON" }));
    ppus.find(ppu => ppu.alias === alias)!.paired = true;
    return r.fulfill(json({ ok: true, state: "ENROLLED", controller_generation: 1, controller_mode: "NORMAL" }));
  });
  await page.goto("/engineering");
  await page.locator(".engineeringSidebar nav").getByRole("button", { name: "PPU", exact: true }).click();
  await expect(page.getByLabel("Known PPUs")).toBeVisible();
  return { counters, writes };
}

const connection = (page: Page) => page.getByLabel("Connection Management", { exact: true });
const lifecycleWrites = (writes: Array<[string, unknown]>) => writes.filter(([name]) => /^(PATCH|DELETE)/.test(name));

test("a new PPU is added, paired and registered on one page", async ({ page }) => {
  const { writes } = await open(page, [{ ...Z2, operationState: "IDLE" }]);
  await page.getByRole("button", { name: "+ Add PPU" }).click();
  await page.getByLabel("Console Alias").fill("z9");
  await page.getByLabel("Plasma Gateway Endpoint").fill("http://192.0.2.19:18080");
  await page.getByRole("button", { name: "Add Connection" }).click();
  await expect(page.getByLabel("Selected PPU", { exact: true }).getByRole("heading", { name: "z9" })).toBeVisible();
  // Not paired: Update says what is missing, and nothing is registered by itself.
  await expect(platform(page).getByText("Update needs a paired PPU. Start with Register.")).toBeVisible();
  await page.getByRole("button", { name: "Register — Start PPU Button Enrollment" }).click();
  await page.getByRole("button", { name: "Register — Complete Enrollment" }).click();
  const register = page.getByRole("button", { name: "Register", exact: true });
  await expect(register).toBeEnabled();
  expect(lifecycleWrites(writes)).toEqual([]);
  await register.click();
  await expect(page.getByRole("row", { name: /z9/ })).toContainText("Registered");
  expect(lifecycleWrites(writes)).toEqual([["PATCH z9", { lifecycle: "commissioned" }]]);
  expect(writes.filter(([name]) => name.startsWith("enroll")).map(([, body]) => body)).toEqual([
    { entry: "button", step: "start" }, { entry: "button", step: "claim" }]);
});

test("Disable and Remove act on the chosen PPU, and Remove asks first", async ({ page }) => {
  const { writes } = await open(page, [{ ...Z2, operationState: "IDLE" }, { ...Z2, alias: "z3", ppuId: "z3-hil", operationState: "IDLE" }]);
  await page.getByRole("button", { name: "z3", exact: true }).click();
  await expect(page.getByRole("button", { name: "Disable Registration" })).toBeHidden();
  await expect(page.getByRole("button", { name: "Remove Connection" })).toBeHidden();
  await connection(page).locator("summary").click();
  await page.getByRole("button", { name: "Disable Registration" }).click();
  await expect(page.getByRole("row", { name: /z3/ })).toContainText("Registered / Disabled");
  await page.getByRole("button", { name: "Remove Connection" }).click();
  await page.getByRole("button", { name: "Cancel" }).click();
  expect(lifecycleWrites(writes)).toEqual([["PATCH z3", { lifecycle: "disabled" }]]);
  await page.getByRole("button", { name: "Remove Connection" }).click();
  await page.getByRole("button", { name: "Confirm Remove" }).click();
  await expect(page.getByRole("row", { name: /z3/ })).toHaveCount(0);
  expect(lifecycleWrites(writes).at(-1)).toEqual(["DELETE z3", null]);
});

test("open results are shown before the removal and a person closes them afterwards", async ({ page }) => {
  await open(page, [{ ...Z2, alias: "z3" }, { ...Z2 }]);
  const deletes: string[] = [];
  const closes: unknown[] = [];
  let removed = false;
  await page.route(/\/api\/manager\/registry\/z3(\?.*)?$/, r => {
    const url = new URL(r.request().url());
    deletes.push(url.search);
    if (url.search !== "?open_items=confirmed") {
      return r.fulfill(json({ ok: false, open_items: { pending_acks: 2, unknown_runs: 1 }, error: { code: "ppu_open_items", message: "open" } }, 409));
    }
    removed = true;
    return r.fulfill(json({ ok: true, removed: {}, registry: {} }));
  });
  await page.route(/\/api\/manager\/programming\/removed-ppu-acks(\?ppu_alias=z3)?$/, r => {
    if (r.request().method() === "POST" && r.request().url().endsWith("?ppu_alias=z3")) { closes.push(r.request().postDataJSON()); removed = false; return r.fulfill(json({ ok: true, closed: ["a", "b"] })); }
    return r.fulfill(json({ ok: true, removed_ppus: removed ? [{ ppu_alias: "z3", pending_acks: 2, unknown_runs: 1 }] : [] }));
  });
  await page.getByRole("row", { name: /z3/ }).click();
  await connection(page).locator("summary").click();
  await page.getByRole("button", { name: "Remove Connection" }).click();
  await page.getByRole("button", { name: "Confirm Remove" }).click();
  await expect(connection(page)).toContainText("has not confirmed 2 results, and 1 unknown results are not acknowledged");
  expect(deletes).toEqual([""]);
  await page.getByRole("button", { name: "Remove anyway" }).click();
  const left = page.getByRole("region", { name: "Removed PPUs with open results" });
  await expect(left).toContainText("2 results not confirmed");
  expect(deletes).toEqual(["", "?open_items=confirmed"]);
  const close = left.getByRole("button", { name: "Close without confirmation" });
  await expect(close).toBeDisabled();
  await left.getByLabel("Reason for z3").fill("board is broken");
  await close.click();
  await expect(left).toHaveCount(0);
  expect(closes).toEqual([{ ppu_alias: "z3", reason: "board is broken", close: "PPU_REMOVED_FOR_GOOD" }]);
});

test("a PPU with a running Job can be neither disabled nor removed", async ({ page }) => {
  await open(page, [{ ...Z2, busySites: [2], operationState: "BUSY" }]);
  await expect(page.getByLabel("PPU Sites")).toContainText("1 busy");
  await connection(page).locator("summary").click();
  await expect(page.getByRole("button", { name: "Disable Registration" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Remove Connection" })).toBeDisabled();
});

test("a first install shows its required fields next to Update and needs all of them", async ({ page }) => {
  await open(page, [{ ...Z2, lifecycle: "pending", runtimeState: "runtime_absent", operationState: "IDLE" }]);
  const update = platform(page).getByRole("button", { name: "Update", exact: true });
  await platform(page).getByLabel(/PPU Release Package/).setInputFiles({ name: "plasma-z2-ps-kit-1.tar.gz", mimeType: "application/gzip", buffer: Buffer.from("kit") });
  await expect(update).toBeEnabled();
  for (const field of ["PPU ID", "Facility ID", "Display Name"]) {
    const input = platform(page).getByLabel(field, { exact: true });
    await expect(input).toBeVisible();
    const value = await input.inputValue();
    await input.fill("");
    await expect(update).toBeDisabled();
    await input.fill(value);
    await expect(update).toBeEnabled();
  }
});

test("an unpaired PPU in RECOVERY can be paired, then only repaired", async ({ page }) => {
  const { writes } = await open(page, [{ ...Z2, lifecycle: "pending", paired: false, deploymentState: "recovery_required", operationState: "RECOVERY" }]);
  await page.getByRole("button", { name: "Register — Start PPU Button Enrollment" }).click();
  await page.getByRole("button", { name: "Register — Complete Enrollment" }).click();
  await expect(page.getByRole("button", { name: "Force Deployment" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Register", exact: true })).toBeDisabled();
  expect(lifecycleWrites(writes)).toEqual([]);
});

test("a PPU without the Bootstrap route can still be registered, on its Fleet state", async ({ page }) => {
  const ppus: MockPpu[] = [{ ...Z2, lifecycle: "pending", execution: "unavailable" }];
  const { writes } = await open(page, ppus, { bootstrap: "missing" });
  await expect(page.getByText("Not Supported", { exact: true })).toBeVisible();
  const register = page.getByRole("button", { name: "Register", exact: true });
  await expect(register).toBeDisabled();
  await expect(platform(page)).toContainText("Failing prerequisites: Execution ready, Not degraded.");
  ppus[0].execution = "ready";
  await expect(register).toBeEnabled({ timeout: 10_000 });
  await register.click();
  await expect(page.getByRole("row", { name: /z2/ })).toContainText("Registered");
  expect(lifecycleWrites(writes)).toEqual([["PATCH z2", { lifecycle: "commissioned" }]]);
});

test("the chosen PPU cannot change while an operation runs", async ({ page }) => {
  let release!: () => void;
  const hold = new Promise<void>(resolve => { release = resolve; });
  await open(page, [{ ...Z2, lifecycle: "pending", paired: false, operationState: "IDLE" }, { ...Z2, alias: "z3", ppuId: "z3-hil", operationState: "IDLE" }], { hold });
  await connection(page).locator("summary").click();
  await page.getByRole("button", { name: "Register — Start PPU Button Enrollment" }).click();
  for (const name of ["z3", "Remove Connection", "Refresh"]) await expect(page.getByRole("button", { name, exact: true })).toBeDisabled();
  release();
  await expect(page.getByRole("button", { name: "z3", exact: true })).toBeEnabled();
});

test("Register is collapsed for a registered PPU and open for one that needs it", async ({ page }) => {
  await open(page, [{ ...Z2, operationState: "IDLE" }, { ...Z2, alias: "z3", ppuId: "z3-hil", paired: false, operationState: "IDLE" },
    { ...Z2, alias: "z4", ppuId: "z4-hil", lifecycle: "pending", operationState: "IDLE" }]);
  const register = platform(page).locator("details", { hasText: "Programming Registration" });
  await expect(register.locator("summary")).toContainText("Registered");
  await expect(register).not.toHaveAttribute("open");
  await register.locator("summary").click();
  await expect(page.getByRole("button", { name: "Register", exact: true })).toBeDisabled();
  // Registered, but no longer paired: that needs the operator.
  await page.getByRole("button", { name: "z3", exact: true }).click();
  await expect(page.getByRole("button", { name: "Register — Start PPU Button Enrollment" })).toBeVisible();
  await page.getByRole("button", { name: "z4", exact: true }).click();
  await expect(page.getByRole("button", { name: "Register", exact: true })).toBeEnabled();
});

test("the state of every Site is shown without opening or reading the configuration", async ({ page }) => {
  await open(page, [{ ...Z2, busySites: [2], operationState: "BUSY" }]);
  const reads: string[] = [];
  page.on("request", request => { if (/\/registry\/[^/]+\/sites$/.test(new URL(request.url()).pathname)) reads.push(request.url()); });
  const states = page.getByLabel("Site states").locator("li");
  await expect(states).toHaveCount(8);
  await expect(states.nth(1)).toHaveText("SITE2Busy");
  await page.waitForTimeout(3_000);
  expect(reads).toEqual([]);
});

test("the PPU page is Chinese by default", async ({ page }, testInfo) => {
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "zh-TW"));
  await open(page, [{ ...Z2, operationState: "IDLE" }]);
  await expect(page.getByLabel("Selected PPU", { exact: true })).toContainText("維護授權已配對");
  await expect(page.getByRole("row", { name: /z2/ })).toContainText("已註冊");
  await expect(platform(page).getByRole("button", { name: "更新", exact: true })).toBeVisible();
  await testInfo.attach("ppu-page-zh", { body: await page.screenshot({ fullPage: true }), contentType: "image/png" });
  await connection(page).locator("summary").click();
  await expect(page.getByRole("button", { name: "停用註冊" })).toBeEnabled();
  await platform(page).locator("summary", { hasText: "註冊" }).click();
  for (const name of ["元件清單", "進階工程診斷"]) await page.getByText(name, { exact: true }).click();
  await testInfo.attach("ppu-page-zh-open", { body: await page.screenshot({ fullPage: true }), contentType: "image/png" });
});

test("a low, full or unknown storage is told for its PPU only, beside the health", async ({ page }, testInfo) => {
  const ppus: MockPpu[] = [
    { ...Z2, operationState: "IDLE", storageState: "FULL" },
    { ...Z2, alias: "z3", ppuId: "z3-hil", operationState: "IDLE", storageState: "LOW" },
    { ...Z2, alias: "z4", ppuId: "z4-hil", operationState: "IDLE", storageState: "UNKNOWN" },
    { ...Z2, alias: "z5", ppuId: "z5-hil", operationState: "IDLE", storageState: "OK" },
    { ...Z2, alias: "z6", ppuId: "z6-hil", operationState: "IDLE" },
  ];
  await open(page, ppus);
  const selected = page.getByLabel("Selected PPU", { exact: true });
  await expect(selected.getByRole("alert")).toContainText("The PPU refuses new Jobs until space is free.");
  for (const [alias, state] of [["z2", "Storage Full"], ["z3", "Storage Low"], ["z4", "Storage Unknown"], ["z5", ""], ["z6", ""]]) {
    const row = page.getByRole("row", { name: new RegExp(alias) });
    await expect(row).toContainText("Healthy");
    await expect(row.locator("[data-storage-state]")).toHaveText(state ? [state] : []);
  }
  await testInfo.attach("storage-en", { body: await page.screenshot({ fullPage: true }), contentType: "image/png" });
  await page.getByRole("button", { name: "z5", exact: true }).click();
  await expect(selected.getByRole("alert")).toHaveCount(0);
  await page.getByRole("button", { name: "z3", exact: true }).click();
  await expect(selected.getByText("Below 1 GiB the PPU refuses new Jobs.")).toBeVisible();
});

test("the storage warning is Chinese by default", async ({ page }, testInfo) => {
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "zh-TW"));
  await open(page, [{ ...Z2, operationState: "IDLE", storageState: "FULL" }]);
  await expect(page.getByRole("row", { name: /z2/ })).toContainText("儲存空間已滿");
  await expect(page.getByLabel("Selected PPU", { exact: true }).getByRole("alert")).toContainText("PPU 拒絕新的 Job");
  await testInfo.attach("storage-zh", { body: await page.screenshot({ fullPage: true }), contentType: "image/png" });
});

// --- #2119: end a Bundle installation whose result was lost ---

const TX = "a".repeat(32);
const CLEAR = "Try to Clear RECOVERY";
const interrupted = { transaction_id: TX, state: "recovery_required", upload_id: "b".repeat(32), started_at_epoch_s: 0,
  updated_at_epoch_s: 0, error: "lost", error_code: "b3_install_outcome_unreconciled", result: null, fpga_load: false };
const ENDED = { ...interrupted, state: "failed", error_code: "b3_install_reconciled_not_started" };
type Answer = "ended" | "refused" | "lost";

/** The PPU page whose Bootstrap status carries exactly this record. */
async function openInterrupted(page: Page, options: { record?: object; state?: MockPpu["operationState"]; paired?: boolean; answer?: Answer } = {}) {
  const ppu: MockPpu = { ...Z2, paired: options.paired ?? true, operationState: options.state ?? "RECOVERY", deploymentState: "recovery_required" };
  const requests: unknown[] = [];
  const state = { statusReads: 0, selfTest: () => { ppu.operationState = "IDLE"; }, fail: () => { ppu.operationState = "RECOVERY"; },
    // null: the status read is lost.
    record: (options.record ?? interrupted) as object | null };
  // `open` owns the status route, so only its deployment record is replaced, in the page.
  await page.addInitScript(() => {
    const real = window.fetch;
    window.fetch = async (input, init) => {
      const response = await real(input, init);
      if (!/\/registry\/[^/]+\/bootstrap$/.test(String(input)) || !response.ok) return response;
      const body = await response.json();
      const record = await (window as unknown as { record: () => Promise<object | null> }).record();
      if (!record) return new Response(JSON.stringify({ ok: false, error: { message: "status lost" } }), { status: 503 });
      body.bootstrap.deployment = record;
      return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    };
  });
  await page.exposeFunction("record", () => { state.statusReads += 1; return state.record; });
  await open(page, [ppu]);
  await page.route(/\/bootstrap\/deployment\/reconcile$/, async r => {
    requests.push(r.request().postDataJSON());
    if (options.answer === "lost") return r.abort();
    if (options.answer === "refused") {
      return r.fulfill(json({ ok: false, error: "deployment_reconciliation_denied", code: "RECONCILE_COORDINATOR_PAST_VERIFICATION", detail: { kind: "bundle", state: "staging" } }, 409));
    }
    state.record = ENDED;
    return r.fulfill(json({ ok: true, reconciliation: { deployment: ENDED } }));
  });
  await expect.poll(() => state.statusReads).toBeGreaterThan(0);
  return { requests, state };
}

test("an interrupted Bundle installation is ended after one question, with one request", async ({ page }) => {
  const { requests, state } = await openInterrupted(page);
  await page.getByRole("button", { name: CLEAR, exact: true }).click();
  const question = page.getByRole("alertdialog", { name: "Try to clear RECOVERY?" });
  await expect(question).toContainText("The Bundle is not installed again and no Job is sent again.");
  await question.getByRole("button", { name: "Cancel" }).click();
  await expect(question).toBeHidden();
  expect(requests).toEqual([]);
  await page.getByRole("button", { name: CLEAR, exact: true }).click();
  await question.getByRole("button", { name: `Confirm: ${CLEAR}` }).click();
  await expect(platform(page)).toContainText("The interrupted installation was ended as failed");
  await expect(page.getByRole("button", { name: CLEAR, exact: true })).toBeHidden();
  // The PPU returns to IDLE by its own self-test; the page follows by itself
  // and does not send the operator to a Force Deployment meanwhile.
  const selected = page.getByLabel("Selected PPU", { exact: true });
  await expect(selected).toContainText("a Force Deployment is not needed for this");
  await expect(selected).not.toContainText("requires an explicit Force Deployment");
  await expect(page.locator("[data-operation-state=RECOVERY]")).toBeVisible();
  state.selfTest();
  await expect(page.locator("[data-operation-state=IDLE]")).toBeVisible({ timeout: 10_000 });
  expect(requests).toEqual([{ action: "bundle.install.reconcile", transaction_id: TX, explicit_request: true }]);
});

// The advice to wait belongs to the ended transaction only. Each case is well
// inside the 120 s of the wait.
const WAIT = "a Force Deployment is not needed for this";
const NORMAL = "requires an explicit Force Deployment";

async function endAndWait(page: Page) {
  const opened = await openInterrupted(page);
  await page.getByRole("button", { name: CLEAR, exact: true }).click();
  await page.getByRole("button", { name: `Confirm: ${CLEAR}` }).click();
  const selected = page.getByLabel("Selected PPU", { exact: true });
  await expect(selected).toContainText(WAIT);
  return { ...opened, selected };
}

test("after IDLE a new RECOVERY shows its normal reason", async ({ page }) => {
  const { requests, state, selected } = await endAndWait(page);
  state.selfTest();
  await expect(page.locator("[data-operation-state=IDLE]")).toBeVisible({ timeout: 10_000 });
  await expect(selected).not.toContainText(WAIT);
  await expect(selected).not.toContainText(NORMAL, { timeout: 20_000 }); // the Fleet has seen IDLE too
  // The deployment record is still the ended one: only IDLE tells the two apart.
  state.fail();
  await expect(page.locator("[data-operation-state=RECOVERY]")).toBeVisible({ timeout: 20_000 });
  await expect(selected).toContainText(NORMAL);
  await expect(selected).not.toContainText(WAIT);
  expect(requests).toHaveLength(1);
});

test("another transaction in RECOVERY ends the wait", async ({ page }) => {
  const { requests, state, selected } = await endAndWait(page);
  state.record = { ...interrupted, transaction_id: "c".repeat(32), error_code: "coordinator_result_unreconciled" };
  await expect(selected).toContainText(NORMAL, { timeout: 10_000 });
  await expect(selected).not.toContainText(WAIT);
  // The ended record coming back does not start the wait again.
  state.record = ENDED;
  const reads = state.statusReads;
  await page.getByRole("button", { name: "Refresh", exact: true }).first().click();
  await expect.poll(() => state.statusReads).toBeGreaterThan(reads);
  await expect(selected).toContainText(NORMAL);
  await expect(selected).not.toContainText(WAIT);
  expect(requests).toHaveLength(1);
});

test("a lost status ends the wait, also when the same record returns", async ({ page }) => {
  const { requests, state, selected } = await endAndWait(page);
  state.record = null;
  await expect(selected).toContainText(NORMAL, { timeout: 10_000 });
  await expect(selected).not.toContainText(WAIT);
  state.record = ENDED;
  await expect(page.locator("[data-operation-state=RECOVERY]")).toBeVisible({ timeout: 10_000 });
  await expect(selected).toContainText(NORMAL);
  await expect(selected).not.toContainText(WAIT);
  expect(requests).toHaveLength(1);
});

test("a refusal shows the PPU's reason and keeps RECOVERY", async ({ page }) => {
  const { requests } = await openInterrupted(page, { answer: "refused" });
  await page.getByRole("button", { name: CLEAR, exact: true }).click();
  await page.getByRole("button", { name: `Confirm: ${CLEAR}` }).click();
  await expect(platform(page).getByRole("alert").first()).toContainText("RECONCILE_COORDINATOR_PAST_VERIFICATION");
  await expect(platform(page).getByRole("alert").first()).toContainText("staging");
  await expect(page.locator("[data-operation-state=RECOVERY]")).toBeVisible();
  expect(requests).toHaveLength(1);
});

test("a lost answer is not sent again: the status is read and decides", async ({ page }) => {
  const { requests, state } = await openInterrupted(page, { answer: "lost" });
  await page.getByRole("button", { name: CLEAR, exact: true }).click();
  const reads = state.statusReads;
  await page.getByRole("button", { name: `Confirm: ${CLEAR}` }).click();
  await expect(platform(page)).toContainText("The request is not sent again");
  expect(state.statusReads).toBeGreaterThan(reads);
  await expect(page.getByRole("button", { name: CLEAR, exact: true })).toBeEnabled();
  expect(requests).toHaveLength(1);
});

for (const [name, options, shown] of [
  ["a restarted Bootstrap", { record: { ...interrupted, error_code: "interrupted_service_restart" } }, true],
  ["an FPGA load", { record: { ...interrupted, fpga_load: true } }, false],
  ["a Runtime update", { record: { ...interrupted, error_code: "interrupted_service_restart", fpga_load: undefined } }, false],
  ["another error", { record: { ...interrupted, error_code: "coordinator_result_unreconciled" } }, false],
  ["an ended installation", { record: { ...interrupted, state: "failed" } }, false],
  ["a PPU that is IDLE", { state: "IDLE" }, false],
  ["a PPU that is not paired", { paired: false }, false],
] as Array<[string, Parameters<typeof openInterrupted>[1], boolean]>) {
  test(`${shown ? "offered" : "not offered"}: ${name}`, async ({ page }) => {
    await openInterrupted(page, options);
    await expect(page.getByLabel("Selected PPU", { exact: true })).toContainText("Operation State");
    await expect(page.getByRole("button", { name: CLEAR, exact: true })).toHaveCount(shown ? 1 : 0);
  });
}
