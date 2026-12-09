import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const root = new URL("../app/", import.meta.url);
const files = {
  page: new URL("engineering/page.tsx", root),
  deploymentPage: new URL("engineering/ppu-runtime-deployment-page.tsx", root),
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

test("EMode exposes PPU Overview, Platform, Registration, and Sites as separate functional surfaces", async () => {
  const page = await source(files.page);
  assert.match(page, /type PpuSection = "overview" \| "platform" \| "registration" \| "sites"/);
  assert.match(page, /<PpuOverviewPage onNavigate=\{selectPpuSection\} \/>/);
  assert.match(page, /<PpuRuntimeDeploymentPage \/>/);
  assert.match(page, /<PpuRegistrationPage \/>/);
  assert.match(page, /<PpuSitesPage \/>/);
  for (const label of ["Overview", "Platform", "Registration", "Sites"]) {
    assert.match(page, new RegExp(`engineeringNavLabel">${label}<`));
  }
  assert.match(page, /settingsSubgroupLabels/);
  assert.match(page, /navGroupLabels/);
});

test("Platform surface is explicitly independent from programming Registration", async () => {
  const platform = await source(files.deploymentPage);
  assert.match(platform, /PPU Platform Release Workspace/);
  assert.match(platform, /independently of programming Registration/);
  assert.match(platform, /Operational Registration is a separate programming-management admission state/);
  assert.doesNotMatch(platform, /PPU \/ Site Configuration/);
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

test("Platform Release update is registration-independent while preserving idle, recovery, and artifact-integrity gates", async () => {
  const deployment = await source(files.deployment);
  assert.match(deployment, /runtime\?\.state === "runtime_absent"/);
  assert.match(deployment, /runtime\?\.state === "runtime_active" && hasTrustedIdleObservation/);
  assert.doesNotMatch(deployment, /entry\.lifecycle === "pending"/);
  assert.doesNotMatch(deployment, /entry\.lifecycle === "disabled"/);
  assert.doesNotMatch(deployment, /entry\.lifecycle === "commissioned"/);
  assert.match(deployment, /Programming Registration does not control this Platform gate/);
  assert.match(deployment, /recovery_required/);
  assert.match(deployment, /hasActiveExecution/);
  assert.match(deployment, /parseSha256Sidecar/);
  assert.match(deployment, /sha256Hex/);
  assert.match(deployment, /Update PPU Platform Release/);
  assert.match(deployment, /including its release-owned control plane/);
  assert.match(deployment, /Programming Logic, including FPGA bitstreams and ICPN-selected Python logic, is a separate lifecycle/);
  assert.doesNotMatch(deployment, /gateway_host/);
});

test("Local PPU enrollment replaces the pairing token and is separate from programming Registration", async () => {
  const deployment = await source(files.deployment);
  assert.match(deployment, /Enroll with PPU Button/);
  assert.match(deployment, /Complete Enrollment/);
  assert.match(deployment, /enrollManagerPpuBootstrap/);
  assert.match(deployment, /does not register the PPU for managed programming operations/);
  assert.doesNotMatch(deployment, /Pairing Token|pairManagerPpuBootstrap/);
});

test("Platform PS Loop Test reuses Runtime loopback without requiring programming Registration", async () => {
  const [deployment, api, bff, bootstrapServer, managerServer] = await Promise.all([
    source(files.deployment),
    source(files.api),
    source(files.bff),
    source(files.bootstrapServer),
    source(files.managerServer),
  ]);
  assert.match(deployment, /Run PS Loop Test/);
  assert.match(deployment, /runManagerPpuPlatformPsLoopback/);
  assert.match(deployment, /runtime\?\.state === "runtime_active"/);
  assert.match(deployment, /Programming Registration is not required/);
  assert.match(api, /\/ps-loopback/);
  assert.match(api, /endpoint: "ps"/);
  assert.match(bff, /\^ps-loopback\$/);
  assert.match(bootstrapServer, /action == "ps-loopback"/);
  assert.match(bootstrapServer, /context": "platform"/);
  assert.match(bootstrapServer, /client\.ps_loopback\(body/);
  assert.match(managerServer, /self\.command == "POST" and self\._registry_lifecycle\(alias\) != REGISTRY_LIFECYCLE_COMMISSIONED/);
});

test("Platform UI groups status, maintenance, loopback evidence, and deployment without changing API ownership", async () => {
  const [deployment, ppuCss] = await Promise.all([source(files.deployment), source(files.ppuCss)]);
  assert.match(deployment, /ppuPlatformSummaryGrid/);
  assert.match(deployment, /ppuPlatformActionGrid/);
  assert.match(deployment, /ppuPlatformLoopbackResult/);
  assert.match(deployment, /No test result yet/);
  assert.match(deployment, /ppuPlatformDeploymentForm/);
  assert.match(deployment, /ppuPlatformDeploymentStatus/);
  assert.match(deployment, /className="operatorField/);
  assert.match(deployment, /className="operatorButton/);
  assert.doesNotMatch(deployment, /className="ppuRegistryAddForm" aria-label="Platform PS Loop Test"/);
  assert.match(ppuCss, /Platform workspace composition/);
  assert.match(ppuCss, /\.ppuPlatformSummaryGrid/);
  assert.match(ppuCss, /\.ppuPlatformLoopbackResult/);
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

test("Platform continuously observes Fleet and invalidates stale idle on failed reads", async () => {
  const page = await source(files.deploymentPage);
  assert.match(page, /observeManagerEvents\(\["fleet"\], 2500/);
  assert.match(page, /if \(readInFlight\.current\) return readInFlight\.current/);
  assert.match(page, /setFleet\(fleetResult\.status === "fulfilled" && registryResult\.status === "fulfilled" \? fleetResult\.value : null\)/);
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
