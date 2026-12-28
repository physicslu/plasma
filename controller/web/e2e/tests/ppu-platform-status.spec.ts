import { expect, test } from "@playwright/test";
import { mockManager } from "./managed-programming-helpers";

// Host-only Console acceptance of the PPU page. The Manager BFF is mocked at
// the Browser boundary; this is NOT physical evidence.

const ALIAS = "z2";

const bootstrapStatus = {
  ok: true, ppu_alias: ALIAS, bootstrap_endpoint_policy: "z2-ps-same-host:18081",
  pairing: { paired: true, device_id: "ppu-device-0123456789abcdef", device_match: true, device_authenticated: true, authentication: "PROVEN",
    credential_persistence: "file", updated_at: "2026-11-09T00:00:00+00:00" },
  bootstrap: {
    schema_version: 1, bootstrap: { api_version: "1", version: "0.1.0", state: "bootstrap_ready" },
    target: { platform: "linux-armv7", board: "pynq-z2", fpga_part: "xc7z020clg400-1" },
    identity: { device_id: "ppu-device-0123456789abcdef", ppu_id: "z2-hil", facility_id: "lab", hardware_revision: null },
    runtime: { state: "runtime_active", release_id: "0.2.1-a1b1c6f3b142", product_version: "0.2.1",
      git_sha: "a1b1c6f3b1424ce38d1de7e597ef22d0ef4460f2", target: "linux-armv7l", reason: null },
    fpga: { pl_version: null, pl_compatibility: "not_managed", pl_qualification: "not_qualified" },
    capabilities: { runtime_deployment: true, identity_update: false, fpga_update: false },
    deployment: null,
  },
};

const json = (body: unknown, status = 200) => ({ status, contentType: "application/json", body: JSON.stringify(body) });

test("Platform observes an existing transaction through disconnect and reconnect without a deployment write", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
  await mockManager(page);
  const transactionId = "7".repeat(32);
  let disconnected = false;
  let authenticated = true;
  let state = "running";
  let writes = 0;
  await page.route(/\/api\/manager\/registry\/z2\/bootstrap$/, r => r.fulfill(disconnected
    ? json({ ok: false, error: { code: "ppu_transport_error", message: "temporary Bootstrap disconnect" } }, 503)
    : json({
      ...bootstrapStatus,
      pairing: { ...bootstrapStatus.pairing, device_authenticated: authenticated },
      bootstrap: { ...bootstrapStatus.bootstrap, deployment: {
        transaction_id: transactionId, upload_id: "8".repeat(32), state,
        started_at_epoch_s: 1, updated_at_epoch_s: 2, error: null, result: null,
      } },
    })));
  await page.route(/\/api\/manager\/registry\/z2\/bootstrap\/deployments$/, r => {
    writes += 1;
    return r.fulfill(json({ ok: false, error: "unexpected write" }, 500));
  });
  await page.goto("/engineering");
  await page.getByRole("button", { name: "PPU", exact: true }).click();
  const platform = page.getByRole("region", { name: "PPU Platform Release", exact: true });
  const deployment = platform.getByRole("region", { name: "Platform deployment status" });
  await expect(deployment.getByText(transactionId)).toBeHidden(); // a detail
  await deployment.getByText("Transaction details").click();
  await expect(deployment.getByText(transactionId)).toBeVisible();
  const details = page.getByRole("region", { name: "PPU maintenance details" });
  await details.getByText("Component Inventory", { exact: true }).click();
  await expect(details.getByText("Authenticated device declaration")).toBeVisible();
  await expect(details.getByText("xc7z020clg400-1", { exact: true })).toBeVisible();
  disconnected = true;
  await expect(platform.getByText("Reconnecting — current Platform status unavailable")).toBeVisible({ timeout: 15000 });
  await expect(deployment).toContainText(transactionId);
  await expect(deployment).toContainText("Last observed: running (not current)");
  // Both primary operations stay disabled without a current authoritative status.
  await platform.locator("summary", { hasText: "Register" }).click();
  await expect(platform.getByRole("button", { name: /^Register/ })).toBeDisabled();
  await expect(platform.getByRole("button", { name: "Update", exact: true })).toBeDisabled();
  disconnected = false;
  authenticated = false;
  state = "succeeded";
  await expect(deployment).toContainText("succeeded", { timeout: 15000 });
  await expect(deployment).toContainText(transactionId);
  await expect(details.getByText("Not verified", { exact: true })).toBeVisible();
  await expect(details.getByText("xc7z020clg400-1", { exact: true })).toHaveCount(0);
  expect(writes).toBe(0);
});
