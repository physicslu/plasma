import { expect, test, type Page, type Route } from "@playwright/test";
import { Z2, mockManager, type Counters, type MockPpu } from "./managed-programming-helpers";

// Diagnostics: the operator sees and chooses the PPU, and only that PPU is tested.

const SECOND: MockPpu = { ...Z2, alias: "z3", ppuId: "z3-hil" };
const NEW: MockPpu = { ...Z2, alias: "z4", ppuId: "z4-hil", lifecycle: "pending" };

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
});

/** Answers the diagnostics like the Manager; `answerAs` is the PPU the answer claims to be from. */
async function open(page: Page, options: { answerAs?: string; hold?: Promise<void> } = {}) {
  const counters = await mockManager(page, { ppus: [Z2, SECOND, NEW] });
  const answer = async (route: Route, payload: (request: Record<string, unknown>, alias: string) => object) => {
    const alias = new URL(route.request().url()).pathname.split("/")[4];
    await options.hold;
    await route.fulfill({ json: payload(route.request().postDataJSON(), options.answerAs ?? alias) });
  };
  const manager = (alias: string) => ({ relay: "pass-through", ppu_alias: alias, manager_rtt_ms: 2 });
  await page.route(/\/registry\/[^/]+\/diagnostics\/loopback$/, route => answer(route, (request, alias) => ({
    ok: true, diagnostic_protocol_version: "1", manager: manager(alias), payload_base64: request.payload_base64,
    loopback: { ...request, source: "ps", transform: "echo", rx_crc32: request.tx_crc32, ppu_rtt_ms: 1 },
  })));
  await page.route(/\/registry\/[^/]+\/diagnostics\/openocd-control-plane$/, route => answer(route, (request, alias) => ({
    ok: true, result: "PASS", site_id: request.site_id, openocd_version: "0.12.0", openocd_version_banner: "Open On-Chip Debugger",
    runtime_id: "runtime-1", process_state: "stopped", probe_process_state: "running", tcl_rpc_state: "pass", rpc_scope: "loopback",
    architecture: "armv7l", host_architecture: "armv7l", worker_generation: 1, latency_ms: 5,
    execution_capability: "openocd-control-plane-only", hardware_runtime_ready: false, manager: manager(alias), not_claimed: ["swd"],
  })));
  await page.route(/\/registry\/[^/]+\/bootstrap\/ps-loopback$/, route => answer(route, (request, alias) => ({
    ok: true, loopback: { ...request, source: "ps", ppu_rtt_ms: 1 },
    manager: { relay: "platform-maintenance", context: "platform", ppu_alias: alias, manager_rtt_ms: 2 },
  })));
  await page.goto("/engineering");
  await page.locator(".engineeringSidebar nav").getByRole("button", { name: "Diagnostics", exact: true }).click();
  const target = page.getByLabel("Target PPU");
  await expect(target.locator("option")).toHaveCount(4);
  return { counters, target };
}

const diagnostics = (counters: Counters) => counters.mutations.filter(entry => /diagnostics|ps-loopback/.test(entry));
const start = (page: Page, name: RegExp) => page.getByRole("button", { name });

test("no PPU is preselected and choosing one starts nothing", async ({ page }) => {
  const { counters, target } = await open(page);
  await expect(target).toHaveValue("");
  await expect(target.locator("option")).toHaveText(["— Choose a PPU —", "z2 (z2-hil)", "z3 (z3-hil)", "z4 (z4-hil) — Not registered"]);
  await expect(start(page, /Start Test|Run PS Loop Test/)).toHaveCount(0);
  for (const alias of ["z2", "z3", "z4", ""]) await target.selectOption(alias);
  await page.waitForTimeout(500);
  expect(diagnostics(counters)).toEqual([]);
});

test("each test goes to the chosen PPU only and its result names that PPU", async ({ page }) => {
  const { counters, target } = await open(page);
  await target.selectOption("z3");
  await start(page, /▷ Start Test/).click();
  await expect(page.locator(".loopbackResultEvidence")).toContainText("PPU z3");
  await expect(page.locator(".loopbackResultBadge.pass")).toHaveCount(3);
  await start(page, /^Start Test$/).click();
  await expect(page.getByText("PPU z3 · Control-plane status")).toBeVisible();
  expect(diagnostics(counters)).toEqual([
    ...Array(3).fill("POST /api/manager/registry/z3/diagnostics/loopback"),
    "POST /api/manager/registry/z3/diagnostics/openocd-control-plane",
  ]);
  // A result never stays on screen under another PPU.
  await target.selectOption("z2");
  await expect(page.locator(".loopbackResultEvidence")).toHaveCount(0);
  await expect(page.getByText("No test has been executed.")).toBeVisible();
  expect(diagnostics(counters)).toHaveLength(4);
});

test("an answer from another PPU is never PASS", async ({ page }) => {
  const { target } = await open(page, { answerAs: "z2" });
  await target.selectOption("z3");
  await start(page, /▷ Start Test/).click();
  await expect(page.locator(".loopbackResultBadge.error")).toHaveCount(3);
  await expect(page.locator(".loopbackResultBadge.pass")).toHaveCount(0);
  await start(page, /^Start Test$/).click();
  await expect(page.getByRole("alert").filter({ hasText: "The answer is from another PPU: z2" })).toBeVisible();
  await target.selectOption("z4");
  await start(page, /Run PS Loop Test/).click();
  await expect(page.getByRole("alert").filter({ hasText: "The answer is from another PPU: z2" })).toBeVisible();
  await expect(page.getByRole("status", { name: "PS Loop Test result" })).toHaveCount(0);
});

test("the PPU cannot be changed and no second test can start while a test runs", async ({ page }) => {
  let release!: () => void;
  const hold = new Promise<void>(resolve => { release = resolve; });
  const { counters, target } = await open(page, { hold });
  await target.selectOption("z2");
  await start(page, /^Start Test$/).click();
  await expect(target).toBeDisabled();
  await expect(start(page, /▷ Start Test/)).toBeDisabled();
  release();
  await expect(target).toBeEnabled();
  expect(diagnostics(counters)).toHaveLength(1);
});

test("a PPU that is not registered keeps its PS test through the maintenance path", async ({ page }) => {
  const { counters, target } = await open(page);
  await target.selectOption("z4");
  await expect(page.getByRole("heading", { name: "OpenOCD Control Plane Test" })).toHaveCount(0);
  await start(page, /Run PS Loop Test/).click();
  await expect(page.getByRole("status", { name: "PS Loop Test result" })).toContainText("PPU z4");
  expect(diagnostics(counters)).toEqual(["POST /api/manager/registry/z4/bootstrap/ps-loopback"]);
});
