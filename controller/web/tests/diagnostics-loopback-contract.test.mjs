import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const engineering = await readFile(new URL("../app/engineering/page.tsx", import.meta.url), "utf8");
const loopback = await readFile(new URL("../app/engineering/loopback-test.tsx", import.meta.url), "utf8");
const diagnosticsPage = await readFile(new URL("../app/engineering/diagnostics-page.tsx", import.meta.url), "utf8");
const registryRoute = await readFile(new URL("../app/api/manager/registry/[...path]/route.ts", import.meta.url), "utf8");
const api = await readFile(new URL("../app/engineering/diagnostics-api.ts", import.meta.url), "utf8");
const managerBff = await readFile(new URL("../app/api/manager/diagnostics/loopback/route.ts", import.meta.url), "utf8");
const managedBff = await readFile(new URL("../../../controller/bff/src/manager-bff.ts", import.meta.url), "utf8");
const managedRoute = await readFile(new URL("../app/api/manager/ppu/[...path]/route.ts", import.meta.url), "utf8");
const vite = await readFile(new URL("../vite.config.ts", import.meta.url), "utf8");
const shell = await readFile(new URL("../app/engineering/diagnostics-test-page.tsx", import.meta.url), "utf8");
const css = await readFile(new URL("../app/engineering/loopback-test.css", import.meta.url), "utf8");
const evidenceCss = await readFile(new URL("../app/engineering/diagnostics-evidence.css", import.meta.url), "utf8");
const resultCss = await readFile(new URL("../app/engineering/loopback-test-results.css", import.meta.url), "utf8");

test("Diagnostics is one page with an explicit target PPU that is never preselected", () => {
  assert.match(engineering, /<DiagnosticsPage \/>/);
  assert.doesNotMatch(engineering, /DiagnosticsSection|<LoopbackTest|<OpenOcdControlPlaneTest/);
  assert.match(diagnosticsPage, /const \[alias, setAlias\] = useState\(""\)/);
  assert.equal((diagnosticsPage.match(/setAlias\(/g) ?? []).length, 1); // only the operator's choice
  assert.match(diagnosticsPage, /disabled=\{!ppus \|\| running\}/);
  assert.match(diagnosticsPage, /key=\{target\.alias\}/);
});

test("loopback path shows only the nodes this test crosses; PL and IC are not offered", () => {
  assert.match(loopback, /\{ label: "CONTROL CONSOLE", detail: "Operator UI" \}/);
  assert.match(loopback, /\{ label: "PLASMA MANAGER", detail: "Fleet control plane" \}/);
  assert.match(loopback, /\{ label: "PS", detail: "Processing System" \}/);
  assert.doesNotMatch(loopback, /label: "PL"|label: "IC"|setEndpoint|LoopbackEndpoint/);
  assert.match(loopback, /Control Console → Plasma Manager → PPU \{alias\} PS → Plasma Manager → Control Console/);
  assert.doesNotMatch(loopback, /endpoint: "manager"|endpoint: "control-console"/);
  assert.doesNotMatch(loopback, /Disable/);
  assert.doesNotMatch(loopback, /\bNC\b|\bNO\b/);
});

test("loopback keeps routing internals out of the visible controls", () => {
  assert.match(css, /\.loopbackNode\.active[\s\S]*background: var\(--cyan\)/);
  assert.match(css, /\.loopbackNode \{[\s\S]*background: var\(--panel\)/);
  assert.doesNotMatch(loopback, /relayState|routingState/);
});

test("browser generates deterministic reproducible test payloads", () => {
  for (const required of [
    "PRBS (Pseudo Random Binary Sequence)",
    "Incrementing byte",
    "Walking 1",
    "Walking 0",
    "0x12345678",
    "generatePayload",
    "crc32Hex",
    "window.crypto.randomUUID",
  ]) assert.match(loopback, new RegExp(required.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
});

test("payload length supports single, boundary and range modes", () => {
  assert.match(loopback, /type LengthMode = "single" \| "boundary" \| "range"/);
  assert.match(loopback, /Math\.max\(1, n - 1\), n, n \+ 1/);
  assert.match(loopback, /setBoundary\("1024"\)/);
  assert.match(loopback, /setRangeStart\("64"\)/);
  assert.match(loopback, /setRangeEnd\("4096"\)/);
});

test("Diagnostics Test Page shell is shared while loopback keeps domain controls", () => {
  assert.match(shell, /export function DiagnosticsTestPage/);
  assert.match(shell, /export function DiagnosticsTestCard/);
  assert.match(shell, /export function DiagnosticsTestNotice/);
  assert.doesNotMatch(shell, /LoopbackEndpoint|PRBS|Boundary/);
});

test("Manager BFF namespace stays in Vinext", () => {
  // U10: no dev proxy forwards /api/* to a PPU Gateway; every PPU call is a BFF relay.
  assert.doesNotMatch(vite, /proxy:|PLASMA_GATEWAY_PROXY_URL|localGatewayProxyTarget/);
});

test("PS loopback names its PPU and uses the shared Manager BFF relay, never the hidden managed selection", () => {
  assert.match(api, /fetch\(`\/api\/manager\/registry\/\$\{encodeURIComponent\(alias\)\}\/diagnostics\/loopback`/);
  assert.match(api, /success\.manager\.ppu_alias !== alias/);
  assert.match(api, /diagnostic_target_mismatch/);
  assert.doesNotMatch(loopback + api + diagnosticsPage, /apiBase|useWorkspaceSession/);
  assert.match(registryRoute, /relayManagerPpuAliasRequest\(request, parsed\.alias, `\/api\/engineering\/diagnostics\/\$\{parsed\.diagnostic\}`\)/);
  assert.match(registryRoute, /parts\[2\] === "loopback" \|\| parts\[2\] === "openocd-control-plane"/);
  assert.doesNotMatch(api, /fetch\("\/api\/manager\/diagnostics\/loopback"/);
  assert.match(api, /success\.manager\?\.relay !== "pass-through"/);
  assert.match(api, /manager_relay_unverified/);
  assert.match(managerBff, /relayManagerPpuRequest/);
  assert.match(managerBff, /\/api\/engineering\/diagnostics\/loopback/);
  assert.match(managedRoute, /relayManagerPpuRequest/);
  assert.match(managedBff, /PLASMA_MANAGER_API_URL/);
  assert.match(managedBff, /PLASMA_MANAGER_PPU_ALIAS/);
  assert.match(managedBff, /\/api\/ppus\/\$\{encodeURIComponent\(ppuAlias\)\}\/gateway\$\{targetPath\}/);
  assert.match(managedBff, /Authorization/);
  assert.match(managedBff, /Idempotency-Key/);
  assert.doesNotMatch(managedBff, /NEXT_PUBLIC_PLASMA_API_URL/);
  assert.match(loopback, /Control Console \(Browser\) → Web BFF → Plasma Manager → PPU REST Gateway → Plasma Server → PS/);
});

test("only the PS production real path is executed", () => {
  assert.match(api, /endpoint: "ps";/);
  assert.match(loopback, /endpoint: "ps",/);
  assert.match(loopback, /executePsLoopbackCase/);
  assert.match(loopback, /does not use MockInterface/);
  assert.match(loopback, /never falls back to Mock/);
  assert.doesNotMatch(loopback, /mock-runtime|MockRuntime|mockRuntime/);
  assert.doesNotMatch(api, /mock-runtime|MockRuntime|mockRuntime/);
  assert.match(loopback, /response\.loopback\.source === "ps"/);
  assert.match(loopback, /firstMismatch\(payload, returned\)/);
});

test("Loopback uses shared Diagnostics evidence hierarchy and keeps the detailed case table", () => {
  assert.match(loopback, /import "\.\/diagnostics-evidence\.css"/);
  assert.match(loopback, /diagnosticsEvidenceHeadline/);
  assert.match(loopback, /diagnosticsEvidenceSectionGrid/);
  assert.match(loopback, /diagnosticsEvidenceBoundary/);
  assert.match(loopback, /QUALIFICATION BOUNDARY/);
  assert.match(loopback, /managerRttMs: response\.manager\.manager_rtt_ms/);
  assert.match(loopback, /ppuRttMs: response\.loopback\.ppu_rtt_ms/);
  assert.match(loopback, /TX CRC32/);
  assert.match(loopback, /RX CRC32/);
  assert.match(loopback, /Manager RTT/);
  assert.match(loopback, /PPU RTT/);
  assert.match(loopback, /loopbackResultBadge/);
  assert.match(evidenceCss, /\.diagnosticsEvidenceHeadline/);
  assert.match(evidenceCss, /\.diagnosticsEvidenceSectionGrid/);
  assert.match(evidenceCss, /\.diagnosticsEvidenceBoundary/);
  assert.doesNotMatch(css, /\.diagnosticsEvidenceHeadline|\.diagnosticsEvidenceBoundary/);
  assert.match(resultCss, /\.loopbackResultBadge\.pass/);
  assert.match(resultCss, /\.loopbackResultBadge\.fail/);
});

test("Loopback presents data, payload and execution settings as one three-column diagnostics workspace", () => {
  assert.match(css, /\.loopbackConfigGrid\s*\{[\s\S]*grid-template-columns:\s*repeat\(3, minmax\(0, 1fr\)\)/);
  assert.match(loopback, /title=\{text\.dataTitle\}/);
  assert.match(loopback, /title=\{text\.payloadTitle\}/);
  assert.match(loopback, /title=\{text\.executionTitle\}/);
});
