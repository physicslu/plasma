import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

const root = new URL("../app/", import.meta.url);
const files = {
  page: new URL("engineering/page.tsx", root),
  deploymentPage: new URL("engineering/ppu-page.tsx", root),
  deployment: new URL("engineering/ppu-runtime-deployment.tsx", root),
  api: new URL("engineering/ppu-bootstrap-api.ts", root),
  bff: new URL("../../../controller/bff/src/bootstrap-bff.ts", import.meta.url),
  route: new URL("api/manager/registry/[...path]/route.ts", root),
  managerServer: new URL("../../../controller/manager/src/plasma_manager/server.py", import.meta.url),
  bootstrapServer: new URL("../../../controller/manager/src/plasma_manager/bootstrap_server.py", import.meta.url),
  ppuCss: new URL("engineering/ppu-site-configuration.css", root),
};

async function source(url) {
  return readFile(url, "utf8");
}

test("identity inputs a first install requires are in Update, not in the collapsed area", async () => {
  const deployment = await source(files.deployment);
  const update = deployment.slice(deployment.indexOf('id="platform-runtime-deployment-heading"'), deployment.indexOf('aria-label="Platform deployment status"'));
  const advanced = deployment.slice(deployment.indexOf('<summary>{t("Advanced Engineering Diagnostics")}'));
  for (const field of ["<span>PPU ID</span>", '<span>{t("Facility ID")}</span>', '<span>{t("Display Name")}</span>']) {
    assert.ok(update.includes(field), field);
    assert.ok(!advanced.includes(field), field);
  }
  assert.match(update, /\{firstInstall && <>/);
  assert.match(update, /Update needs a paired PPU\. Start with Register\./);
});

test("Platform maintenance does not need Registration", async () => {
  const [page, deployment] = await Promise.all([source(files.deploymentPage), source(files.deployment)]);
  assert.match(page, /\{entry && \([\s\S]*<PpuRuntimeDeployment/);
  const canDeploy = deployment.slice(deployment.indexOf("const canDeploy"), deployment.indexOf("const canAdmitBundle"));
  assert.doesNotMatch(canDeploy, /lifecycle/);
});

test("Platform missing Bootstrap route is classified narrowly as unsupported capability", async () => {
  const [deployment, api] = await Promise.all([source(files.deployment), source(files.api)]);
  assert.match(api, /export class BootstrapApiError extends Error/);
  assert.match(api, /error instanceof BootstrapApiError/);
  assert.match(api, /error\.status === 404/);
  assert.match(api, /error\.code === null/);
  assert.match(api, /error\.detail === "not found"/);
  assert.match(deployment, /isMissingBootstrapCapabilityRoute/);
  assert.match(deployment, /setPlatformCapability\("unsupported"\)/);
  assert.match(deployment, /Platform Maintenance/);
  assert.match(deployment, /Not Supported/);
  assert.match(deployment, /does not expose the Bootstrap \/ Platform maintenance route/);
  assert.doesNotMatch(deployment, /setError\([^\n]*Not Supported/);
});

test("Platform Release update follows the PPU Operation State, with Force Deployment only from RECOVERY", async () => {
  const [deployment, api] = await Promise.all([source(files.deployment), source(files.api)]);
  // DPS-01: the PPU Bootstrap owns admission; the Console mirrors operation_state.
  assert.match(deployment, /bootstrap\?\.operation\?\.operation_state/);
  assert.match(deployment, /const operationIdle = operationState === "IDLE"/);
  assert.match(deployment, /const forceDeployment = operationState === "RECOVERY"/);
  assert.match(deployment, /\(operationIdle \|\| forceDeployment\)/);
  assert.match(deployment, /createManagerPpuBootstrapUpload\(alias, kit\.size, expected, force\)/);
  assert.match(deployment, /force: true as const/);
  assert.match(deployment, /"Force Deployment" : "Update"\)}/);
  assert.match(api, /force \? \{ size, sha256, force: true \} : \{ size, sha256 \}/);
  // No Console-side fleet idle proxy or Manager ownership remains.
  assert.doesNotMatch(deployment, /hasTrustedIdleObservation|hasActiveExecution/);
  assert.match(deployment, /runtime\?\.state === "runtime_absent"/);
  assert.doesNotMatch(deployment, /entry\.lifecycle === "pending"/);
  assert.doesNotMatch(deployment, /entry\.lifecycle === "disabled"/);
  assert.doesNotMatch(deployment, /entry\.lifecycle === "commissioned"/);
  assert.match(deployment, /Seals, unresolved outcomes and hardware safety are never cleared by it/);
  assert.match(deployment, /recovery_required/);
  assert.match(deployment, /parseSha256Sidecar/);
  assert.match(deployment, /sha256Hex/);
  assert.match(deployment, /including its release-owned control plane/);
  assert.match(deployment, /Programming Logic, including FPGA bitstreams and ICPN-selected Python logic, is a separate lifecycle/);
  assert.doesNotMatch(deployment, /gateway_host/);
});

test("Local PPU enrollment replaces the pairing token and is separate from programming Registration", async () => {
  const deployment = await source(files.deployment);
  assert.match(deployment, /Register — Start PPU Button Enrollment/);
  assert.match(deployment, /Register — Complete Enrollment/);
  assert.doesNotMatch(deployment, /Enroll with PPU Button/); // one button path: Register
  assert.match(deployment, /enrollManagerPpuBootstrap/);
  assert.match(deployment, /does not register the PPU for managed programming operations/);
  assert.doesNotMatch(deployment, /Pairing Token|pairManagerPpuBootstrap/);
});

test("PS Loop Test of an unregistered PPU moved to Diagnostics and keeps its maintenance admission", async () => {
  const [deployment, api, bff, bootstrapServer, managerServer] = await Promise.all([
    source(files.deployment),
    source(files.api),
    source(files.bff),
    source(files.bootstrapServer),
    source(files.managerServer),
  ]);
  const [diagnosticsPage, loopTest] = await Promise.all([
    source(new URL("engineering/diagnostics-page.tsx", root)), source(new URL("engineering/platform-ps-loop-test.tsx", root)),
  ]);
  assert.doesNotMatch(deployment, /PS Loop Test|runManagerPpuPlatformPsLoopback/);
  assert.match(diagnosticsPage, /target\.lifecycle === "commissioned" \? \([\s\S]*\) : \(\s*<PlatformPsLoopTest/);
  assert.match(loopTest, /Run PS Loop Test/);
  assert.match(loopTest, /runManagerPpuPlatformPsLoopback\(alias\)/);
  // Pairing is enforced by the Manager, not by the Browser.
  assert.match(bootstrapServer, /pairing\.get\("paired"\) is not True or pairing\.get\("device_match"\) is not True/);
  assert.match(api, /\/ps-loopback/);
  assert.match(api, /endpoint: "ps"/);
  assert.match(bff, /\^ps-loopback\$/);
  assert.match(bootstrapServer, /action == "ps-loopback"/);
  assert.match(bootstrapServer, /context": "platform"/);
  assert.match(bootstrapServer, /client\.ps_loopback\(body/);
  assert.match(managerServer, /self\.command == "POST" and self\._registry_lifecycle\(alias\) != REGISTRY_LIFECYCLE_COMMISSIONED/);
});

test("Platform UI groups status, maintenance, and deployment without changing API ownership", async () => {
  const [deployment, ppuCss] = await Promise.all([source(files.deployment), source(files.ppuCss)]);
  assert.match(deployment, /ppuPlatformSummaryGrid/);
  assert.match(deployment, /ppuPlatformActionGrid/);
  assert.match(deployment, /ppuPlatformDeploymentForm/);
  assert.match(deployment, /ppuPlatformDeploymentStatus/);
  assert.match(deployment, /className="operatorField/);
  assert.match(deployment, /className="operatorButton/);
  assert.match(ppuCss, /Platform workspace composition/);
  assert.match(ppuCss, /\.ppuPlatformSummaryGrid/);
  assert.match(ppuCss, /\.ppuPlatformDeploymentForm/);
});

test("Browser Platform path remains bounded, maintenance-authorized, and Manager-only", async () => {
  const [api, bff, route] = await Promise.all([source(files.api), source(files.bff), source(files.route)]);
  assert.match(api, /appendManagerPpuBootstrapChunk|uploads\/\$\{encodeURIComponent\(uploadId\)\}\/chunks/);
  assert.match(bff, /MAX_BOOTSTRAP_BROWSER_REQUEST_BYTES = 2 \* 1024 \* 1024/);
  assert.match(bff, /managerApiBase\(\)/);
  assert.match(bff, /bootstrapActionAllowed/);
  assert.match(bff, /hasMaintenanceCapability/);
  assert.doesNotMatch(bff, /Authorization/);
  assert.match(route, /relayManagerBootstrapRequest/);
  assert.match(route, /resource: "bootstrap"/);
});


test("Platform observation keeps operation errors and last transaction separate from current write authority", async () => {
  const deployment = await source(files.deployment);
  assert.match(deployment, /const statusRead = useRef<Promise<void> \| null>\(null\)/);
  assert.match(deployment, /if \(statusRead\.current\) return statusRead\.current/);
  assert.match(deployment, /setLastDeployment\(next\.bootstrap\.deployment\)/);
  assert.match(deployment, /const observedDeployment = status \? deployment : lastDeployment/);
  assert.match(deployment, /const deployment = bootstrap\?\.deployment \?\? null/);
  assert.match(deployment, /setStatus\(null\);\s*if \(isMissingBootstrapCapabilityRoute/);
  assert.match(deployment, /setStatusError\(null\)/);
  const refresh = deployment.slice(deployment.indexOf("const refresh = useCallback"), deployment.indexOf("useEffect(() =>"));
  assert.doesNotMatch(refresh, /setError\(null\)/);
  assert.match(deployment, /Reconnecting — current Platform status unavailable/);
  assert.match(deployment, /Last observed:/);
  assert.match(deployment, /do not resubmit an unknown operation/);
  assert.match(deployment, /canEnroll = Boolean\(alias && status && !deploymentInFlight/);
});

test("Platform keeps observing the registry and never derives deployment admission from Fleet", async () => {
  const page = await source(files.deploymentPage);
  assert.match(page, /observeManagerEvents\(\["fleet"\], 2500/);
  const deployment = await source(files.deployment);
  const canDeploy = deployment.slice(deployment.indexOf("const canDeploy"), deployment.indexOf("const canAdmitBundle"));
  assert.doesNotMatch(canDeploy, /fleet|registryMutable/i);
  assert.match(page, /controller\.abort\(\)/);
});


test("Platform inventory projects authenticated target declaration without inferring hardware readiness", async () => {
  const [deployment, api] = await Promise.all([source(files.deployment), source(files.api)]);
  assert.match(api, /device_authenticated: boolean/);
  assert.match(api, /target: \{ platform: string; board: string; fpga_part: string \} \| null/);
  assert.match(deployment, /pairing\?\.paired === true && pairing\.device_match === true && pairing\.device_authenticated === true/);
  assert.match(deployment, /const hardwareTarget = authenticatedIdentity \? bootstrap\?\.target \?\? null : null/);
  assert.match(deployment, /not a measurement of fitted Site hardware/);
  assert.match(deployment, /does not by itself prove running-service readiness or FPGA qualification/);
});

test("An unreadable authenticated status is shown as unavailable, never as a credential rejection", async () => {
  const [deployment, api] = await Promise.all([source(files.deployment), source(files.api)]);
  assert.match(api, /authentication\?: "NOT_PAIRED" \| "PROVEN" \| "REJECTED" \| "UNAVAILABLE"/);
  assert.match(deployment, /pairing\?\.authentication === "UNAVAILABLE" \? "Authenticated status unavailable"/);
});

// --- DEP-B: Register / Update primary operations (behavioural, not regex) ---

// Same transpile-and-import pattern as manager-events.test.mjs (Node 22.13 in CI
// does not load .ts). ppu-ui-state.ts has type-only imports.
const uiState = await import("data:text/javascript;base64," + Buffer.from(ts.transpileModule(
  await readFile(new URL("../app/engineering/ppu-ui-state.ts", import.meta.url), "utf8"),
  { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 } },
).outputText).toString("base64"));

function inventory({ installed = true, integrity = "VERIFIED", running = true, failed = [] } = {}) {
  return {
    schema: "plasma.ppu.platform-inventory.v1",
    components: [{ id: "runtime-release", installed, integrity, running }],
    compatibility: [{ check: "runtime_release_target", result: "PASS" },
      ...failed.map(check => ({ check, result: "FAIL" }))],
  };
}

const ready = { lifecycle: "pending", paired: true, deviceAuthenticated: true, inventory: inventory(),
  recoveryRequired: false, deploymentInFlight: false };

test("Register enrolls first, then registers a ready PPU without reinstalling", () => {
  assert.equal(uiState.registerPlan({ ...ready, paired: false, deviceAuthenticated: false }).next, "enroll");
  // Paired but status not MAC-proven: identity is not verified.
  assert.equal(uiState.registerPlan({ ...ready, deviceAuthenticated: false }).next, "enroll");
  const plan = uiState.registerPlan(ready);
  assert.equal(plan.next, "register");
  assert.match(plan.reason, /no reinstall/);
  assert.equal(uiState.registerPlan({ ...ready, lifecycle: "commissioned" }).next, "registered");
  assert.match(uiState.registerPlan({ ...ready, lifecycle: "commissioned" }).reason, /qualification is a separate state/);
});

test("Register opens by itself for an unregistered PPU or a proven loss of pairing only", () => {
  const plan = next => ({ steps: [], next, reason: "" });
  assert.equal(uiState.registerNeedsOperator("commissioned", plan("registered"), true), false);
  assert.equal(uiState.registerNeedsOperator("commissioned", plan("blocked"), true), false);
  assert.equal(uiState.registerNeedsOperator("commissioned", plan("enroll"), false), false); // status not read yet
  assert.equal(uiState.registerNeedsOperator("commissioned", plan("enroll"), true), true);
  for (const lifecycle of ["pending", "disabled"]) assert.equal(uiState.registerNeedsOperator(lifecycle, plan("register"), false), true);
});

test("Register pairs a PPU in recovery first: only a paired Console can repair it", () => {
  const unpaired = { ...ready, paired: false, deviceAuthenticated: false };
  assert.equal(uiState.registerPlan({ ...unpaired, recoveryRequired: true }).next, "enroll");
  assert.equal(uiState.registerPlan({ ...unpaired, deploymentInFlight: true }).next, "blocked");
});

test("a PPU without the Bootstrap route registers on every Fleet prerequisite, never on some", () => {
  const good = { observation: { state: "current", stale_age_s: 0 }, transport_state: "reachable", execution_state: "ready",
    identity_conflict: false, degraded: false };
  assert.equal(uiState.fleetRegisterPlan("pending", good).next, "register");
  assert.equal(uiState.fleetRegisterPlan("disabled", good).next, "register");
  assert.equal(uiState.fleetRegisterPlan("commissioned", good).next, "registered");
  assert.equal(uiState.fleetRegisterPlan("pending", null).next, "blocked");
  for (const [bad, name] of [[{ observation: { state: "stale", stale_age_s: 9 } }, /Observation current/], [{ transport_state: "unreachable" }, /Transport reachable/],
    [{ execution_state: "unknown" }, /Execution ready/], [{ identity_conflict: true }, /No identity conflict/], [{ degraded: true }, /Not degraded/]]) {
    const plan = uiState.fleetRegisterPlan("pending", { ...good, ...bad });
    assert.equal(plan.next, "blocked");
    assert.match(plan.reason, name);
  }
});

test("Register never reports Ready from installation alone and names the exact blocker", () => {
  const cases = [
    [{ inventory: null }, /Inventory unavailable/],
    [{ inventory: { schema: "plasma.ppu.platform-inventory.v1", state: "UNAVAILABLE" } }, /Inventory unavailable/],
    [{ inventory: inventory({ installed: false }) }, /not installed\. Use Update/],
    [{ inventory: inventory({ integrity: "FAILED" }) }, /integrity FAILED\. Update repairs/],
    [{ inventory: inventory({ running: false }) }, /not running/],
    [{ inventory: inventory({ running: "UNKNOWN" }) }, /not running \(UNKNOWN\)/],
    [{ inventory: inventory({ failed: ["site_adapter_driver_abi"] }) }, /Incompatible: site_adapter_driver_abi/],
    [{ recoveryRequired: true }, /Recovery required/],
    [{ deploymentInFlight: true }, /in progress/],
  ];
  for (const [override, reason] of cases) {
    const plan = uiState.registerPlan({ ...ready, ...override });
    assert.equal(plan.next, "blocked", JSON.stringify(override));
    assert.match(plan.reason, reason);
  }
});

test("a lost Update response stays UNKNOWN until the PPU's own record resolves it", () => {
  const pending = { uploadId: "a".repeat(32), failedAtMs: 1_000 };
  const ours = { upload_id: "a".repeat(32), state: "running", transaction_id: "t".repeat(32) };
  const previous = { upload_id: "b".repeat(32), state: "succeeded", transaction_id: "p".repeat(32) };
  assert.deepEqual(uiState.reconcileSubmission(pending, ours, 1_500),
    { outcome: "accepted", transactionId: "t".repeat(32) });
  // Too early, or another transaction still in flight: never resolve to resend.
  assert.equal(uiState.reconcileSubmission(pending, previous, 5_000).outcome, "unknown");
  assert.equal(uiState.reconcileSubmission(pending, { ...previous, state: "running" }, 60_000).outcome, "unknown");
  assert.equal(uiState.reconcileSubmission(pending, previous, 1_000 + uiState.SUBMISSION_SETTLE_MS).outcome,
    "not_accepted");
  assert.equal(uiState.reconcileSubmission(pending, null, 1_000 + uiState.SUBMISSION_SETTLE_MS).outcome,
    "not_accepted");
});

test("Update is the primary operation; Register opens only when it is needed; diagnostics are collapsed", async () => {
  const deployment = await source(files.deployment);
  assert.equal((deployment.match(/PRIMARY OPERATION/g) ?? []).length, 1);
  assert.match(deployment, /<details [^>]*open=\{registerOpen\}>\s*<summary>\s*\{t\("Register"\)\}/);
  assert.match(deployment, /id="platform-runtime-deployment-heading">\{t\("Update"\)\}</);
  assert.match(deployment, /<details [^>]*>\s*<summary>\{t\("Advanced Engineering Diagnostics"\)\}<\/summary>/);
  const advanced = deployment.slice(deployment.indexOf('<summary>{t("Advanced Engineering Diagnostics")}'));
  for (const tool of ["SHA-256 Sidecar", "Claim Ticket", "Verify & Admit Bundle"]) {
    assert.ok(advanced.includes(tool), tool);
  }
  // One package for normal use; a producer sidecar, if supplied, is still checked.
  assert.match(deployment, /const expected = sidecar \? parseSha256Sidecar\(await sidecar\.text\(\), kit\.name\) : wholeDigest;/);
  assert.match(deployment, /&& !pendingSubmission/);
  assert.match(deployment, /Accepted is not Successful/);
  // Register re-uses the Manager lifecycle gate; the browser grants nothing.
  assert.match(deployment, /setManagerPpuLifecycle\(alias, "commissioned"\)/);
  assert.doesNotMatch(deployment, /localStorage|sessionStorage/);
});
