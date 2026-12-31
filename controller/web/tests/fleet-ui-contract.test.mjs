import assert from "node:assert/strict";
import fs from "node:fs/promises";
import test from "node:test";

async function handlerFor(name) {
  const serverUrl = new URL("../dist/server/index.js", import.meta.url);
  serverUrl.searchParams.set("test", `${name}-${process.pid}-${Date.now()}`);
  return (await import(serverUrl.href)).default;
}

test("root always enters the Control Station product landing instead of the legacy PPU console", async () => {
  for (const url of ["https://legacy-console.invalid/", "http://localhost/"]) {
    const handler = await handlerFor(`product-root-${new URL(url).hostname}`);
    const response = await handler(new Request(url, { headers: { accept: "text/html" }, redirect: "manual" }));
    assert.equal(response.status, 307);
    assert.equal(new URL(response.headers.get("location"), url).pathname, "/demo");
  }
});

test("demo landing page exposes Production and Engineering as the only product modes", async () => {
  const handler = await handlerFor("demo-page");
  const response = await handler(new Request("http://localhost/demo", { headers: { accept: "text/html" } }));
  assert.equal(response.status, 200);
  const html = await response.text();
  assert.match(html, />選擇產品模式</);
  assert.match(html, /href="\/fleet"/);
  assert.match(html, />量產模式</);
  assert.match(html, /href="\/engineering"/);
  assert.match(html, />工程模式</);
  assert.doesNotMatch(html, />Single PPU Demo</);
  assert.doesNotMatch(html, />Manager \/ Fleet Demo</);
  assert.doesNotMatch(html, />SITE MATRIX</);
  assert.doesNotMatch(html, />PPU CONTROL</);
});

test("Web source defines ProductMode rather than Fleet as a product-mode value", async () => {
  const model = await fs.readFile(new URL("../app/product-mode.ts", import.meta.url), "utf8");
  const nav = await fs.readFile(new URL("../app/global-nav.tsx", import.meta.url), "utf8");
  assert.match(model, /ProductMode\s*=\s*"production"\s*\|\s*"engineering"/);
  assert.match(model, /production:\s*"\/fleet"/);
  assert.match(model, /engineering:\s*"\/engineering"/);
  assert.match(nav, /PRODUCT_MODE_ROUTES\.production/);
  assert.match(nav, /PRODUCT_MODE_ROUTES\.engineering/);
  assert.match(nav, /getBatchExecutionActivityCount/);
  assert.match(nav, /subscribeBatchExecutionActivity/);
  assert.doesNotMatch(nav, /nav\.fleet/);
  assert.doesNotMatch(nav, /nav\.singlePpu/);
});

test("Factory Console v2 separates Production Set from next Batch membership", async () => {
  const handler = await handlerFor("fleet-page");
  const page = await handler(new Request("http://localhost/fleet", { headers: { accept: "text/html" } }));
  assert.equal(page.status, 200);
  const html = await page.text();
  assert.match(html, /PMODE · FACTORY CONSOLE/);

  const route = await fs.readFile(new URL("../app/fleet/page.tsx", import.meta.url), "utf8");
  const source = await fs.readFile(new URL("../app/fleet/factory-console-v2.tsx", import.meta.url), "utf8");
  const workspace = await fs.readFile(new URL("../app/workspace-session.tsx", import.meta.url), "utf8");
  const css = await fs.readFile(new URL("../app/fleet/factory-console-v2.css", import.meta.url), "utf8");
  const sharedPanel = await fs.readFile(new URL("../app/operator-ui/operator-panel.tsx", import.meta.url), "utf8");
  const sharedPanelCss = await fs.readFile(new URL("../app/operator-ui/operator-panel.css", import.meta.url), "utf8");
  const sharedJob = await fs.readFile(new URL("../app/operator-ui/programming-job-panel.tsx", import.meta.url), "utf8");
  const batchSnapshotTypes = await fs.readFile(new URL("../app/batch-snapshot.ts", import.meta.url), "utf8");

  assert.match(route, /factory-console-v2/);
  const catalog = await fs.readFile(new URL("../app/i18n.tsx", import.meta.url), "utf8");
  assert.match(source, /text\.productionSelection/);
  assert.match(catalog, /"pmode\.productionSelection": "PRODUCTION SITE SELECTION"/);
  assert.match(source, /title=\{text\.programmingJob\}/);
  assert.match(catalog, /"pmode\.programmingJob": "PROGRAMMING JOB"/);
  assert.match(source, /title=\{text\.liveStatus\}/);
  assert.match(catalog, /"pmode\.liveStatus": "LIVE SITE STATUS"/);
  assert.match(source, /title=\{text\.factoryLog\}/);
  assert.match(catalog, /"pmode\.factoryLog": "FACTORY LOG"/);
  assert.match(source, /import \{ BatchSummary \} from "\.\.\/operator-ui\/batch-summary"/);
  assert.match(source, /<BatchSummary/);
  assert.doesNotMatch(source, /OperatorKpiStrip/);
  assert.match(source, /OperatorPanel/);
  assert.doesNotMatch(sharedPanel, /BatchSummary|OperatorKpiStrip|operatorKpiStrip/);
  assert.match(sharedPanel, /operatorPanel/);
  assert.match(sharedPanel, /export function OperatorPanelHeader/);
  assert.match(sharedPanel, /export function OperatorPanelToggle/);
  assert.match(sharedPanelCss, /\.operatorPanel/);

  assert.match(workspace, /pmodDraftSelection/);
  assert.match(workspace, /pmodProductionSet/);
  assert.match(workspace, /pmodBatchSelection/);
  assert.match(workspace, /ProductionSet = SelectionMap/);
  assert.match(workspace, /BatchSelection = SelectionMap/);
  assert.match(workspace, /draft = transient tree edit state/);
  assert.match(workspace, /Production Set = committed equipment scope/);
  assert.match(workspace, /Batch Selection = operator intent/);
  assert.match(workspace, /Every Batch is Manager-owned/);

  assert.match(source, /applyProductionSet/);
  assert.match(source, /setProductionSet\(snapshot\)/);
  assert.match(source, /setBatchSelection\(snapshot\)/);
  assert.match(source, /const batchTargets = useMemo/);
  assert.match(source, /productionSet\[facilityId\]\?\.\[ppuId\]/);
  assert.match(source, /const serverBatchState = batchSnapshot\?\.state \?\? null/);
  assert.match(source, /displayedBatchSelection = serverBatchRunning \? serverBatchMembership : batchSelection/);
  // Batch Statistics v1: PMode KPIs come from the shared statistics module.
  assert.match(source, /const kpis = statisticsKpis\(statistics, formatBatchTime\(batchSnapshot, clockNow\), "production-sites"\);/);
  assert.doesNotMatch(source, /setBatchState/);
  assert.match(source, /Batch select \$\{active\.target\.display_name\}/);
  assert.match(source, /Batch select \$\{active\.target\.display_name\} \$\{siteLabel\(site\.id\)\}/);
  assert.match(source, /toggleBatchFacility/);
  assert.match(source, /Batch select \$\{group\.facility\.display_name\}/);
  assert.match(source, /disabled=\{batchRunning \|\| !site\.enabled\}/);
  assert.match(source, /data-batch-selected=\{selected \? "true" : "false"\}/);

  assert.match(source, /<details className="productionTreeFacility"/);
  assert.match(source, /<details className="productionTreePpu"/);
  assert.match(source, /aria-expanded=\{!selectorCollapsed\}/);
  assert.match(css, /\.productionSiteSelection\.is-collapsed \.operatorPanelBody\s*\{\s*display:\s*none;/s);

  assert.match(sharedJob, /ICPickerField/);
  assert.match(source, /<ProgrammingJobPanel[\s\S]*mode="production"/);
  assert.match(source, /targetDevice=\{targetDevice\}/);
  // U10: the Manager Route admits a Target IC; there is no standalone capability resolver.
  assert.match(source, /const icpn = project\?\.view\.icpn \?\? targetDevice\?\.icpn \?\? targetDevice\?\.identifier \?\? customerIc \?\? \(mockOnly \? "STM32F103C8T6" : null\);/);
  assert.match(source, /if \(!icpn\) return blocked\("no-target", "NO TARGET", "Select a Target IC\."\);/);
  assert.doesNotMatch(source, /resolveProgrammingCapabilities|allowSyntheticMockImage/);
  assert.doesNotMatch(source, /catalog\?\.provider === "mock"/);
  assert.match(sharedJob, /<OperatorPanelToggle/);
  assert.match(sharedPanel, /aria-expanded=\{expanded\}/);

  assert.doesNotMatch(source, /createServerBatch|getServerBatch|cancelServerBatch/);
  assert.doesNotMatch(source, /Cancel PPU/);
  assert.match(catalog, /only whole-Batch ABORT is allowed/);
  assert.match(source, /batchSelectionLocked/);

  const abortFunction = source.slice(source.indexOf("async function abortBatch"), source.indexOf("function stateText"));
  assert.match(abortFunction, /await stopProgrammingBatch\(activeBatchId\)/);
  assert.doesNotMatch(abortFunction, /ppu_id|site_id/);

  const statistics = await fs.readFile(new URL("../app/programming/batch-statistics.ts", import.meta.url), "utf8");
  assert.match(source, /snapshotStatistics\(\{\s*mock: batchSnapshot\.mock,\s*sites: batchSnapshot\.sites,/);
  assert.match(statistics, /site\.pass_rounds \?\? site\.completed_rounds/);
  assert.match(statistics, /site\.final_failures/);
  assert.doesNotMatch(statistics.slice(statistics.indexOf("export function snapshotStatistics"), statistics.indexOf("export function passRate")), /cancelled/);
  for (const label of ["SITES", "TOTAL IC", "PROCESSED IC", "PASS IC", "FAIL IC", "YIELD", "BATCH TIME",
    "PHYSICAL IC", "TOTAL CYCLES", "SETTLED CYCLES", "PASS CYCLES", "FAIL CYCLES", "CYCLE PASS RATE"]) {
    assert.match(statistics, new RegExp(`label: "${label}"`));
  }
  assert.match(source, /programmingJobCollapsed/);
  assert.match(source, /collapsed=\{operationView \|\| programmingJobCollapsed\}/);

  assert.match(css, /--site-card-w/);
  assert.match(css, /density-dense/);
  assert.match(css, /\.factorySiteLedGrid\s*\{[^}]*flex-wrap:\s*wrap/s);
  assert.match(css, /factorySiteLed\[data-state="ready"\]/);
  assert.match(css, /factorySiteLed\[data-state="running"\]/);
  assert.match(css, /factorySiteLed\[data-state="success"\]/);
  assert.match(css, /factorySiteLed\[data-state="faulted"\]/);
  assert.match(css, /factorySiteLed\[data-state="disabled"\]/);
  assert.match(css, /background:\s*#38bdf8/); // READY is not PASS green.
  assert.match(css, /background:\s*#f59e0b/); // RUNNING amber.
  assert.match(css, /background:\s*#22c55e/); // PASS green.
  assert.match(css, /background:\s*#ef4444/); // FAIL red.

  // U10: Batch snapshots are Manager-owned; the PPU-local /api/batches client is retired.
  assert.match(batchSnapshotTypes, /export const terminalServerBatchStates/);
  assert.doesNotMatch(source + batchSnapshotTypes, /\/api\/batches/);

  const api = await handler(new Request("http://localhost/api/fleet", { headers: { accept: "application/json" } }));
  assert.equal(api.status, 404);
  const payload = await api.json();
  assert.equal(payload.error?.code, "fleet_ui_disabled");
});

test("fleet BFF source keeps Manager loopback-only and latest-job summaries browser-safe", async () => {
  const route = await fs.readFile(new URL("../app/api/fleet/route.ts", import.meta.url), "utf8");
  const contract = await fs.readFile(new URL("../app/fleet/fleet-contract.ts", import.meta.url), "utf8");
  const vite = await fs.readFile(new URL("../vite.config.ts", import.meta.url), "utf8");
  assert.match(route, /LOOPBACK_HOSTS/);
  assert.match(route, /must remain loopback-only/);
  assert.match(route, /export async function GET/);
  assert.doesNotMatch(route, /export async function (POST|PUT|PATCH|DELETE)/);
  assert.doesNotMatch(contract, /endpoint:\s*string/);
  assert.doesNotMatch(contract, /errors:\s*/);
  assert.match(contract, /last_known/);
  assert.match(contract, /current_capacity/);
  assert.match(contract, /latest_job/);
  assert.match(contract, /progress_percent/);
  assert.doesNotMatch(contract, /output_files/);
  assert.doesNotMatch(contract, /firmware/);
  // U10: the Gateway dev proxy is gone; Fleet and Manager stay Vinext BFF routes.
  assert.doesNotMatch(vite, /proxy:|PLASMA_GATEWAY_PROXY_URL|localGatewayProxyTarget/);
});

test("Fleet contract forwards the Manager's enrollment-proven PPU class (built-in Mock PPU)", async () => {
  const ts = (await import("typescript")).default;
  const source = await fs.readFile(new URL("../app/fleet/fleet-contract.ts", import.meta.url), "utf8");
  const contract = await import(`data:text/javascript;base64,${Buffer.from(ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 },
  }).outputText).toString("base64")}`);
  const ppu = (alias, ppuClass) => ({ alias, ppu_class: ppuClass, transport_state: "reachable",
    execution_state: "ready", observation: { state: "current" }, errors: [], execution_ready: true });
  const payload = contract.sanitizeManagerFleet({ ok: true, summary: {}, ppus: [
    ppu("mock-ppu-01", "mock"), ppu("z2", "physical"), ppu("legacy", undefined), ppu("forged", "MOCK"),
  ] });
  assert.deepEqual(payload.ppus.map(item => item.ppu_class), ["mock", "physical", "unknown", "unknown"]);
  assert.equal(payload.summary.mock_ppus, 1);
  assert.equal(payload.summary.physical_ppus, 1);
});

test("the storage state is told as reported, never guessed, and never blocks", async () => {
  const { readFile } = await import("node:fs/promises");
  const { default: ts } = await import("typescript");
  const load = async name => import(`data:text/javascript;base64,${Buffer.from(ts.transpileModule(
    await readFile(new URL(name, import.meta.url), "utf8"), {
      compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 } }).outputText).toString("base64")}`);
  const { sanitizeManagerFleet } = await load("../app/fleet/fleet-contract.ts");
  const { healthState, storageWarning } = await load("../app/engineering/ppu-ui-state.ts");
  const row = (storage, state = "current") => ({ alias: "z2", transport_state: "reachable", execution_state: "ready",
    observation: { state }, errors: [], execution_ready: true, ppu: { ppu_id: "z2", ...storage } });
  const view = (...args) => sanitizeManagerFleet({ ok: true, ppus: [row(...args)] }).ppus[0];
  const shown = [[{ storage_state: "OK" }, null], [{ storage_state: "LOW" }, "warning"], [{ storage_state: "FULL" }, "danger"],
    [{ storage_state: "UNKNOWN" }, "muted"], [{ storage_state: "SOMETHING NEW" }, "muted"], [{ storage_state: 5 }, "muted"], [{}, null]];
  for (const [storage, tone] of shown) {
    const ppu = view(storage);
    assert.equal(storageWarning(ppu)?.tone ?? null, tone, JSON.stringify(storage));
    // Neither hides the other, and no other rule changes with it.
    assert.equal(healthState(ppu).label, "Healthy");
    assert.equal(ppu.degraded, false);
  }
  assert.equal(view({}).storage_state, null);
  assert.equal(view({ storage_state: "FULL" }, "stale").storage_state, null);
  assert.equal(storageWarning(null), null);
});
