import { expect, test } from "@playwright/test";

const initialSettings = {
  profile_id: "default",
  revision: 1,
  enabled: true,
  default_image_size_bytes: 262144,
  seed: { mode: "auto", fixed_seed: null },
  operations: {
    erase: { error_rate_per_mille: 1, base_time_ms: 1000, throughput_bytes_per_second: 2097152, jitter_ms: 200 },
    program: { error_rate_per_mille: 50, base_time_ms: 500, throughput_bytes_per_second: 524288, jitter_ms: 200 },
    verify: { error_rate_per_mille: 20, base_time_ms: 300, throughput_bytes_per_second: 1048576, jitter_ms: 100 },
    read: { error_rate_per_mille: 5, base_time_ms: 200, throughput_bytes_per_second: 1048576, jitter_ms: 100 },
  },
};

test("Mock Demo settings apply per-mille error, timing, seed and show server-applied summary", async ({ page }) => {
  let posted: Record<string, unknown> | null = null;
  await page.route("**/api/mock/runtime?scope=mock-fleet", async route => {
    const request = route.request();
    if (request.method() === "GET") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ ok: true, rest_contract_version: "3", mock_runtime: initialSettings }),
      });
      return;
    }
    if (request.method() === "POST") {
      posted = request.postDataJSON() as Record<string, unknown>;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          ok: true,
          rest_contract_version: "3",
          mock_runtime: {
            ...initialSettings,
            ...(posted ?? {}),
            revision: 2,
          },
        }),
      });
      return;
    }
    await route.fulfill({ status: 405, contentType: "application/json", body: JSON.stringify({ ok: false }) });
  });

  await page.goto("/fleet/mock");

  await expect(page.getByRole("heading", { name: /^Mock (設定|Settings)$/ })).toBeVisible();
  await expect(page.getByText("REV 1", { exact: true })).toBeVisible();
  await expect(page.getByLabel("Program error rate percent")).toHaveValue("5");
  await expect(page.getByLabel("Program throughput KiB per second")).toHaveValue("512");

  const guide = page.getByRole("region", { name: "Mock Settings Guide" });
  await expect(guide).toBeVisible();
  await expect(guide).toContainText("Mock 設定說明");
  await expect(guide).toContainText("基本 PASS 測試");
  await expect(guide).toContainText("Program Error Rate 設為 100.0%");
  await expect(guide).toContainText("不能宣稱 Z2、FPGA、socket、OpenOCD 或真實 IC programming 已驗證");

  await page.getByLabel("Program error rate percent").fill("7.5");
  await page.getByLabel("Default Image Size (KiB)").fill("4096");
  await expect(page.getByRole("button", { name: "Apply Settings", exact: true })).toBeDisabled();
  await page.getByLabel("Default Image Size (KiB)").fill("1024");
  await page.getByLabel("Seed Mode").selectOption("fixed");
  await page.getByLabel("Fixed Seed").fill("12345");
  await page.getByRole("button", { name: "Apply Settings", exact: true }).click();

  await expect.poll(() => posted).not.toBeNull();
  const body = posted as {
    enabled: boolean;
    default_image_size_bytes: number;
    seed: { mode: string; fixed_seed: number };
    operations: { program: { error_rate_per_mille: number } };
    profile_id?: string;
    revision?: number;
  };
  expect(body.profile_id).toBeUndefined();
  expect(body.revision).toBeUndefined();
  expect(body.default_image_size_bytes).toBe(1024 * 1024);
  expect(body.seed).toEqual({ mode: "fixed", fixed_seed: 12345 });
  expect(body.operations.program.error_rate_per_mille).toBe(75);

  await expect(page.getByText("REV 2", { exact: true })).toBeVisible();
  const applied = page.getByRole("region", { name: "Applied Configuration" });
  await expect(applied).toContainText("7.5%");
  await expect(applied).toContainText("fixed · 12345");
  await expect(applied).toContainText("1024 KiB");
});

test("the operator starts and stops the Mock fleet and sees why a stop is refused", async ({ page }) => {
  const fleet = { state: "stopped", ready_ppus: 0, expected_ppus: 8, error: null as string | null };
  let busy = true;
  await page.route("**/api/mock/runtime?scope=mock-fleet", route =>
    route.fulfill({ json: { ok: true, mock_runtime: initialSettings } }));
  await page.route("**/api/manager/mock-fleet**", async route => {
    const request = route.request();
    if (request.method() === "GET") {
      if (fleet.state === "starting") Object.assign(fleet, { state: "running", ready_ppus: 8 });
      return route.fulfill({ json: { ok: true, mock_fleet: fleet } });
    }
    expect(request.postDataJSON()).toEqual({});
    if (request.url().endsWith("/start")) fleet.state = "starting";
    else if (busy) return route.fulfill({ status: 409, json: { ok: false, error: {
      code: "mock_fleet_busy", message: "a Batch is still running on the Mock fleet" } } });
    else Object.assign(fleet, { state: "stopped", ready_ppus: 0 });
    return route.fulfill({ status: 202, json: { ok: true, mock_fleet: fleet } });
  });

  await page.goto("/fleet/mock");
  const control = page.getByRole("region", { name: "Mock fleet control" });
  const state = control.locator("[data-mock-fleet-state]");
  const start = control.getByRole("button", { name: "啟動 Mock" });
  const stop = control.getByRole("button", { name: "停止 Mock" });
  await expect(state).toHaveText("已停止");
  await expect(stop).toBeDisabled();
  await expect(page.getByRole("heading", { name: "Mock 設定", exact: true })).toHaveCount(0);

  await start.click();
  await expect(state).toHaveText("執行中 · 8/8 PPU");
  await expect(start).toBeDisabled();
  await expect(page.getByRole("heading", { name: "Mock 設定", exact: true })).toBeVisible();

  await stop.click();
  await expect(control.getByRole("alert")).toHaveText("Mock 仍有工作進行中，無法停止。 (a Batch is still running on the Mock fleet)");
  await expect(state).toHaveText("執行中 · 8/8 PPU");
  busy = false;
  await stop.click();
  await expect(state).toHaveText("已停止");
  await expect(control.getByRole("alert")).toHaveCount(0);

  Object.assign(fleet, { state: "failed", error: "the Mock launcher exited; see its log" });
  await expect(state).toHaveText("失敗", { timeout: 10_000 });
  await expect(start).toBeEnabled();
  Object.assign(fleet, { state: "unsupported", error: null });
  await expect(state).toHaveText("此平台不支援 Mock", { timeout: 10_000 });
  await expect(start).toHaveCount(0);
});

test("a locked Mock is recovered in two explicit steps, once per item", async ({ page }) => {
  const id = (n: number) => String(n).repeat(32);
  const ppu = (n: number) => ({ ppu_alias: `mock-ppu-0${n}`, operation_state: "BOOTING", reason: "RUNTIME_RESTARTED", recovery_id: id(n), batch_id: id(9) });
  const fleet = {
    state: "recovery_required", ready_ppus: 6, expected_ppus: 8, error: null,
    recovery: { ppus: [ppu(1), ppu(2)], unknown_runs: [2, 1].map(n => ({ run_id: id(n), ppu_alias: "mock-ppu-01", site_id: n, job_id: `job-${n}`, batch_id: id(9) })) },
  };
  const sent: unknown[] = [];
  let refuse = true;
  await page.route("**/api/mock/runtime?scope=mock-fleet", route =>
    route.fulfill({ json: { ok: true, mock_runtime: initialSettings } }));
  await page.route("**/api/manager/mock-fleet**", route => route.fulfill({ json: { ok: true, mock_fleet: fleet } }));
  await page.route("**/api/manager/registry/*/bootstrap/**", async route => {
    const alias = route.request().url().split("/registry/")[1].split("/")[0];
    const body = route.request().postDataJSON();
    sent.push([alias, body]);
    if (body.action === "reservation.recover") {
      if (alias === "mock-ppu-02" && refuse) return route.fulfill({ status: 409, json: { ok: false, error: { code: "RESERVATION_RECOVERY_REFUSED", message: "no matching recovery" } } });
      fleet.recovery.ppus = fleet.recovery.ppus.filter(item => item.ppu_alias !== alias);
      if (!fleet.recovery.ppus.length) Object.assign(fleet, { state: "running", ready_ppus: 8 });
    } else fleet.recovery.unknown_runs = fleet.recovery.unknown_runs.filter(run => !route.request().url().includes(run.run_id));
    return route.fulfill({ json: { ok: true } });
  });

  await page.goto("/fleet/mock");
  const control = page.getByRole("region", { name: "Mock fleet control" });
  const unlock = control.locator('[data-mock-recovery-step="unlock"]');
  const acknowledge = control.locator('[data-mock-recovery-step="acknowledge"]');
  await expect(control.locator("[data-mock-fleet-state]")).toHaveText("需要復原 · 6/8 PPU");
  await expect(unlock.locator("li")).toHaveCount(2);
  await expect(unlock.locator("li").first()).toContainText("mock-ppu-01 · RUNTIME_RESTARTED");
  await expect(unlock.getByRole("button")).toBeDisabled();

  // A confirmation is for the list that was shown: a changed list needs a new one.
  await unlock.getByRole("checkbox").check();
  fleet.recovery.ppus = [{ ...ppu(1), recovery_id: id(7) }, ppu(2)];
  await expect(unlock.getByRole("checkbox")).not.toBeChecked();
  await expect(unlock.getByRole("button")).toBeDisabled();
  expect(sent).toEqual([]);                             // nothing is sent by showing or polling

  await unlock.getByRole("checkbox").check();
  await unlock.getByRole("button").click();
  await expect(unlock.getByRole("alert")).toContainText("mock-ppu-02");
  await expect(unlock.getByRole("alert")).toContainText("PPU 拒絕解鎖");
  await expect(unlock.locator("li")).toHaveCount(1);
  const recover = (n: number, recovery_id: string) =>
    [`mock-ppu-0${n}`, { action: "reservation.recover", recovery_id, explicit_request: true }];
  await page.waitForTimeout(2_500);                     // a refusal is never repeated by itself
  expect(sent).toEqual([recover(1, id(7)), recover(2, id(2))]);

  refuse = false;
  await unlock.getByRole("checkbox").check();
  await unlock.getByRole("button").click();
  await expect(unlock).toHaveCount(0);
  await expect(acknowledge.locator("li")).toHaveText([/SITE 1 · job-1/, /SITE 2 · job-2/]);
  expect(sent).toHaveLength(3);                         // an unlock acknowledges nothing

  await acknowledge.getByRole("checkbox").check();
  await acknowledge.getByRole("button").click();
  await expect(acknowledge).toHaveCount(0);
  expect(sent.slice(3)).toEqual([1, 2].map(() => ["mock-ppu-01", { acknowledge: "OUTCOME_UNKNOWN_RECONCILED" }]));
});
