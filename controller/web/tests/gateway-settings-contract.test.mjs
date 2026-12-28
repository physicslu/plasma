import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const sharedSettingsCss = await readFile(new URL("../app/operator-ui/settings-ui.css", import.meta.url), "utf8");
const sharedSurfaceCss = await readFile(new URL("../app/operator-ui/operator-surface-primitives.css", import.meta.url), "utf8");
const engineeringPage = await readFile(new URL("../app/engineering/page.tsx", import.meta.url), "utf8");
const engineeringWorkspace = await readFile(new URL("../app/engineering/managed-programming-workspace.tsx", import.meta.url), "utf8");
const batchStatistics = await readFile(new URL("../app/programming/batch-statistics.ts", import.meta.url), "utf8");
const productionWorkspace = await readFile(new URL("../app/fleet/factory-console-v2.tsx", import.meta.url), "utf8");
const gatewayModule = await readFile(new URL("../../../software/python/plasma_web/gateway.py", import.meta.url), "utf8");
const managerServer = await readFile(new URL("../../manager/src/plasma_manager/server.py", import.meta.url), "utf8");
const retiredBatchRuntime = new URL("../../../software/python/plasma_web/batch_runtime.py", import.meta.url);

test("the Console has no Gateway policy page; the REST resource and its Manager relay stay", () => {
  assert.doesNotMatch(engineeringPage, /MockRuntimeSettingsPanel|settingsSection|mockLabel|data-settings-group="simulation"/);
  assert.doesNotMatch(engineeringPage, /GatewaySettingsPanel|Plasma Gateway<\/span>/);
  assert.match(gatewayModule, /"\/api\/settings\/gateway"/);
  assert.match(managerServer, /settings\/gateway/);
});

test("Shared Settings controls consume the Loopback-aligned operator surface geometry", () => {
  assert.match(sharedSurfaceCss, /min-height:\s*36px/);
  assert.match(sharedSurfaceCss, /border-radius:\s*6px/);
  assert.match(sharedSurfaceCss, /font:\s*11px var\(--font-mono\)/);
  assert.match(sharedSurfaceCss, /\.settingsActions button,[\s\S]*min-height:\s*38px/);
  assert.match(sharedSurfaceCss, /font:\s*700 11px\/1\.2 var\(--font-sans\)/);
  assert.doesNotMatch(sharedSettingsCss, /--settings-control-height|--settings-action-height/);
});

test("Shared Settings Guide renders explicit full-width-colon step numbers", () => {
  assert.match(sharedSettingsCss, /counter-reset:\s*settings-test-step/);
  assert.match(sharedSettingsCss, /counter-increment:\s*settings-test-step/);
  assert.match(sharedSettingsCss, /content:\s*counter\(settings-test-step\)\s*"："/);
  assert.match(sharedSettingsCss, /list-style:\s*none/);
});

test("the PPU runs no Batch: Gateway policy is not frozen into a PPU-local Batch (U10)", async () => {
  // The Console issues no direct Jobs or PPU-local Batches, and the PPU-local
  // Batch runtime is retired: every Batch is Manager-owned.
  assert.doesNotMatch(engineeringWorkspace, /cachedGatewaySettings|getGatewayLiveness|withCommunicationRetry|gateway-settings-api/);
  await assert.rejects(readFile(retiredBatchRuntime, "utf8"), { code: "ENOENT" });
  assert.match(gatewayModule, /PPU_BATCH_RETIRED/);
  assert.doesNotMatch(gatewayModule, /batch_runtime|BatchRuntimeManager/);
});

test("manufacturing Yield is undefined until an IC has a PASS or FAIL outcome", () => {
  // EMode and PMode share Batch Statistics v1: YIELD is N/A until a Cycle settles.
  assert.match(batchStatistics, /return settled > 0 \? `\$\{\(\(pass \/ settled\) \* 100\)\.toFixed\(1\)\}%` : "N\/A";/);
  assert.match(engineeringWorkspace, /const kpis = statisticsKpis\(statistics, formatElapsed\(elapsed\)\);/);
  // PMode (Batch Statistics v1): N/A without a settled Cycle, never 100%.
  assert.match(productionWorkspace, /statisticsKpis\(statistics,/);
  assert.match(productionWorkspace, /communicationState === "reconnecting"/);
});
