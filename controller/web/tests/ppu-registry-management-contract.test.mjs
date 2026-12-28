import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const engineering = await readFile(new URL("../app/engineering/page.tsx", import.meta.url), "utf8");
const ppuPage = await readFile(new URL("../app/engineering/ppu-page.tsx", import.meta.url), "utf8");
const deployment = await readFile(new URL("../app/engineering/ppu-runtime-deployment.tsx", import.meta.url), "utf8");
const ppuSiteDesired = await readFile(new URL("../app/engineering/ppu-site-desired-configuration.tsx", import.meta.url), "utf8");
const ppuSiteDesiredCore = await readFile(new URL("../app/engineering/ppu-site-desired-configuration-core.tsx", import.meta.url), "utf8");
const ppuRuntimeActivation = await readFile(new URL("../app/engineering/ppu-runtime-activation.tsx", import.meta.url), "utf8");
const ppuUiState = await readFile(new URL("../app/engineering/ppu-ui-state.ts", import.meta.url), "utf8");
const registryApi = await readFile(new URL("../app/engineering/ppu-registry-api.ts", import.meta.url), "utf8");
const managerBff = await readFile(new URL("../../../controller/bff/src/manager-bff.ts", import.meta.url), "utf8");
const managedSelectionRoute = await readFile(new URL("../app/api/manager/ppu/route.ts", import.meta.url), "utf8");
const registryRoute = await readFile(new URL("../app/api/manager/registry/route.ts", import.meta.url), "utf8");
const registryEntryRoute = await readFile(new URL("../app/api/manager/registry/[...path]/route.ts", import.meta.url), "utf8");
const managerServer = await readFile(new URL("../../../controller/manager/src/plasma_manager/server.py", import.meta.url), "utf8");

test("PPU is one EMode page without subpages", () => {
  assert.match(engineering, /\["ppu-sites", "engineering\.ppuSites", "▤"\]/);
  assert.match(engineering, /<PpuPage \/>/);
  assert.doesNotMatch(engineering, /PpuSection|ppuExpanded|engineeringNavChildren/);
  for (const part of [/<PpuRuntimeDeployment/, /<PpuSiteDesiredConfiguration/, /aria-label="Known PPUs"/]) assert.match(ppuPage, part);
});

test("the PPU page shows identity, class, health and Site counts of the chosen PPU", () => {
  for (const text of ["PPU ID", "Connectivity", "Health", "MOCK PPU"]) assert.ok(ppuPage.includes(text), text);
  for (const text of ["PPU ID", "Display Name", "Facility", "Class"]) assert.ok(deployment.includes(text), text);
  assert.match(ppuPage, /\{total\} reported · \{ready\} ready · \{busy\} busy · \{fault\} fault/);
  // One status card: the state names are in the table, the Platform data in this card.
  assert.equal((ppuPage + deployment).match(/aria-label="Selected PPU"/g).length, 1);
  assert.doesNotMatch(deployment, /Platform Summary/);
  assert.match(ppuUiState, /A canonical PPU identity conflict was detected/);
  assert.match(ppuUiState, /explicit Force Deployment under Update/);
});

test("a PPU without the Bootstrap route is Not Supported, not a fault, and can still be registered", () => {
  assert.match(deployment, /isMissingBootstrapCapabilityRoute/);
  assert.match(deployment, /platformCapability === "unsupported" && registerSection/);
  assert.match(deployment, /platformCapability === "unsupported" \? fleetRegisterPlan\(entry\.lifecycle, fleet, t\)/);
});

test("Sites are read from the PPU only after the operator opens them", () => {
  assert.match(ppuPage, /onToggle=\{event => \{ if \(event\.currentTarget\.open\) setSitesOpened\(alias\); \}\}/);
  assert.match(ppuPage, /sitesOpened === alias && \(\s*<div className="ppuSitesWorkflow"><PpuSiteDesiredConfiguration/);
});

test("the page owns the connection and Registration; pairing and deployment stay in the Platform component", () => {
  for (const call of [/addManagerPpu/, /setManagerPpuLifecycle\(alias, "disabled"\)/, /removeManagerPpu/]) assert.match(ppuPage, call);
  assert.match(ppuPage, /It does not register the PPU for programming/);
  assert.doesNotMatch(ppuPage, /"commissioned"\)|enrollManagerPpuBootstrap|pairManagerPpuBootstrap|startManagerPpuBootstrapDeployment/);
  assert.match(deployment, /setManagerPpuLifecycle\(alias, "commissioned"\)/);
  // Disable and Remove stay blocked while a Job runs; the choice of PPU is fixed while an operation runs.
  assert.equal((ppuPage.match(/disabled=\{!registryMutable \|\| activeExecution \|\| busy\}/g) ?? []).length, 2);
  assert.match(ppuPage, /disabled=\{busy\} onClick=\{\(\) => setSelectedAlias/);
  // Both are in the collapsed connection area, away from Register and Update.
  const connection = ppuPage.slice(ppuPage.indexOf('aria-label="Connection Management"'));
  for (const text of ["Disable Registration", "Remove Connection", "Confirm Remove"]) assert.ok(connection.includes(text), text);
});

test("Registration keeps Lifecycle, Connectivity, and Health as orthogonal observations", () => {
  assert.match(ppuPage, /"Registration", "Connectivity", "Health"/);
  assert.match(ppuPage, /\[lifecycleState\(item\), connectivityState\(itemView\), healthState\(itemView\)\]/);
  assert.match(ppuUiState, /entry\.lifecycle === "commissioned"/);
  assert.match(ppuUiState, /fleetView\.transport_state === "unreachable"/);
  assert.match(ppuUiState, /fleetView\.identity_conflict/);
  assert.match(ppuUiState, /fleetView\.degraded/);
});

test("programming Registration remains fail-closed on validation prerequisites", () => {
  for (const prerequisite of [
    "Observation current",
    "Transport reachable",
    "Execution ready",
    "No identity conflict",
    "Not degraded",
  ]) {
    assert.match(ppuUiState, new RegExp(prerequisite));
  }
  assert.match(ppuUiState, /Failing prerequisites:/);
  assert.match(deployment, /plan\.steps\.map/);
  assert.match(deployment, /plan\.next === "register" && !registryMutable/);
  assert.match(deployment, /plan\.next === "blocked" \|\| plan\.next === "registered"/);
});

test("the Console has no hidden target switch; the selection API still admits only a registered PPU", () => {
  assert.doesNotMatch(ppuPage + registryApi, /Use for Managed Operations|selectManagerPpuForManagedOperations|"\/api\/manager\/ppu"/);
  assert.match(managedSelectionRoute, /managerPpuAliasIsCommissioned\(alias\)/);
  assert.match(managedSelectionRoute, /managerPpuSelectionCookie\(alias\)/);
  assert.match(managerBff, /resolveManagerPpuAlias\(request\)/);
});

test("Sites are PPU child resources and operational configuration is Registration-gated", () => {
  assert.match(ppuPage, /entry\.lifecycle !== "commissioned" \? \([\s\S]*Registration required\.[\s\S]*<PpuSiteDesiredConfiguration/);
  assert.match(managerServer, /if self\.command == "POST" and self\._registry_lifecycle\(alias\) != REGISTRY_LIFECYCLE_COMMISSIONED/);
  assert.match(managerServer, /PPU must complete Validate & Enable before Manager write operations/);
});

test("PPU topology remains observed while Site desired configuration is PPU-owned and writable after Registration", () => {
  assert.match(ppuPage, /view\?\.topology\.site_count/);
  assert.match(ppuSiteDesired, /PpuSiteDesiredConfigurationCore/);
  assert.match(ppuSiteDesired, /PpuRuntimeActivation/);
  assert.match(ppuSiteDesiredCore, /getManagerPpuSites/);
  assert.match(ppuSiteDesiredCore, /saveManagerPpuSite/);
  assert.match(ppuSiteDesiredCore, /Desired Enabled/);
  assert.match(ppuSiteDesiredCore, /Desired Interface/);
  assert.doesNotMatch(ppuSiteDesiredCore, /Desired Target/); // ICPN is selected per Job
  assert.match(ppuSiteDesiredCore, /<th>\{t\("Runtime"\)\}<\/th>/);
  assert.match(ppuSiteDesiredCore, /<th>\{t\("Reconciliation"\)\}<\/th>/);
  assert.match(ppuSiteDesiredCore, /Stop or cancel active Jobs before changing Site desired configuration/);
});

test("Site UI separates browser Draft, persisted Desired, and observed Runtime without hard-coding topology", () => {
  assert.match(ppuSiteDesiredCore, /<small>\{t\("Draft"\)\}</);
  assert.match(ppuSiteDesiredCore, /<small>\{t\("Desired"\)\}</);
  assert.match(ppuSiteDesiredCore, /<small>\{t\("Runtime"\)\}</);
  assert.match(ppuSiteDesiredCore, /Unsaved Draft/);
  assert.match(ppuSiteDesiredCore, /Saving updates Desired configuration only; Runtime remains separately reconciled/);
  assert.match(ppuSiteDesiredCore, /Topology is discovered from the PPU/);
  assert.doesNotMatch(ppuSiteDesiredCore, /Array\(8\)|SITE8|site_count\s*===\s*8/);
  assert.doesNotMatch(ppuSiteDesiredCore, /Programming Channel|Channel Configuration|CH[1-8]/);
});

test("controlled PPU-level runtime activation remains explicit", () => {
  assert.match(ppuRuntimeActivation, /Activate Desired Configuration/);
  assert.match(ppuRuntimeActivation, /All-Site impact/);
  assert.match(ppuRuntimeActivation, /runtime_apply_supported/);
  assert.match(ppuRuntimeActivation, /Runtime In Sync/);
  assert.match(ppuRuntimeActivation, /Server-authoritative admission gate/);
});

test("the Console has no PPU network page; the Manager still owns commissioning and its admission", () => {
  for (const source of [ppuPage, registryApi]) {
    assert.doesNotMatch(source, /PpuNetwork|network-commissioning|\/api\/settings\/ppu-network/);
  }
  assert.match(managerServer, /PPU must complete Validate & Enable before network commissioning/);
});

test("browser registry client exposes bounded inventory, Site and activation APIs", () => {
  assert.match(registryApi, /\/api\/manager\/registry/);
  assert.match(registryApi, /getManagerPpuSites/);
  assert.match(registryApi, /saveManagerPpuSite/);
  assert.match(registryApi, /activateManagerPpuSiteDesired/);
  assert.match(registryApi, /method: "POST"/);
  assert.match(registryApi, /method: "PATCH"/);
  assert.match(registryApi, /method: "DELETE"/);
  assert.doesNotMatch(registryApi, /127\.0\.0\.1:18180/);
});

test("Manager registry BFF remains loopback-only and commissioning remains a Manager resource", () => {
  assert.match(managerBff, /LOOPBACK_HOSTS/);
  assert.match(managerBff, /relayManagerRegistryRequest/);
  assert.match(managerBff, /relayManagerPpuAliasRequest/);
  assert.match(managerBff, /relayManagerNetworkCommissioningRequest/);
  assert.match(managerBff, /requireManagedMode = false/);
  assert.match(managerBff, /PLASMA_CONTROL_STATION_MODE/);
  assert.match(managerBff, /PLASMA_MANAGER_API_URL/);
});

test("registry BFF keeps desired-state relay, runtime activation, commissioning, and Bootstrap explicit", () => {
  assert.match(registryRoute, /export async function GET/);
  assert.match(registryRoute, /export async function POST/);
  assert.match(registryEntryRoute, /"entry" \| "network" \| "network-commissioning" \| "sites" \| "site" \| "site-activation" \| "diagnostics" \| "bootstrap"/);
  assert.match(registryEntryRoute, /relayManagerPpuAliasRequest\(request, parsed\.alias, "\/api\/settings\/ppu-network"\)/);
  assert.match(registryEntryRoute, /relayManagerPpuAliasRequest\(request, parsed\.alias, "\/api\/settings\/sites"\)/);
  assert.match(registryEntryRoute, /\/api\/settings\/sites\/activation/);
  assert.match(registryEntryRoute, /relayManagerNetworkCommissioningRequest\(request, parsed\.alias\)/);
  assert.match(registryEntryRoute, /relayManagerBootstrapRequest/);
});
