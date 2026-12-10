import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

const source = await readFile(new URL("../../../controller/bff/src/manager-bff.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
}).outputText;
const bff = await import("data:text/javascript;base64," + Buffer.from(compiled).toString("base64"));

test("public demo fixes PPU selection and denies registry, physical alias and hardware writes", async () => {
  const before = process.env.PLASMA_PUBLIC_MOCK_DEMO;
  const fetchBefore = globalThis.fetch;
  const forwarded = [];
  try {
    process.env.PLASMA_PUBLIC_MOCK_DEMO = "1";
    globalThis.fetch = async (url) => {
      forwarded.push(String(url));
      return Response.json({ ok: true });
    };
    const url = "http://127.0.0.1:10000/api/manager/ppu/api/status";
    assert.equal(await bff.resolveManagerPpuAlias(new Request(url, {
      headers: { Cookie: "plasma-manager-ppu-alias=physical-ppu" },
    })), "render-demo-ppu");
    assert.equal((await bff.relayManagerRegistryRequest(new Request(
      "http://127.0.0.1:10000/api/manager/registry", { method: "POST", body: "{}" },
    ))).status, 403);
    assert.equal((await bff.relayManagerPpuAliasRequest(new Request(url), "physical-ppu", "/api/status")).status, 403);
    for (const alias of ["render-demo-ppu", ...Array.from({ length: 7 }, (_, i) => `render-demo-ppu-0${i + 2}`)]) assert.equal(bff.publicMockAliasAllowed(alias), true);
    for (const alias of ["render-demo-ppu-01", "render-demo-ppu-09", "render-demo-ppu-08-extra"]) assert.equal(bff.publicMockAliasAllowed(alias), false);
    assert.equal((await bff.relayManagerPpuAliasRequest(new Request(url, {
      method: "POST", body: "{}",
    }), "render-demo-ppu", "/api/settings/sites/1")).status, 403);
    assert.equal((await bff.relayManagerCatalogManagementRequest(new Request(
      "http://127.0.0.1:10000/api/manager/catalog/management/publish", { method: "POST", body: "{}" },
    ), "publish")).status, 403);
    assert.deepEqual(forwarded, []);
  } finally {
    globalThis.fetch = fetchBefore;
    if (before === undefined) delete process.env.PLASMA_PUBLIC_MOCK_DEMO;
    else process.env.PLASMA_PUBLIC_MOCK_DEMO = before;
  }
});

test("Mock fleet settings scope ignores a selected physical PPU", async () => {
  const before = process.env.PLASMA_MANAGER_MOCK_SETTINGS_ALIAS;
  const fetchBefore = globalThis.fetch;
  const forwarded = [];
  try {
    process.env.PLASMA_MANAGER_MOCK_SETTINGS_ALIAS = "mock-ppu-01";
    globalThis.fetch = async url => {
      forwarded.push(String(url));
      return String(url).endsWith("/api/fleet")
        ? Response.json({ ppus: [{ alias: "physical-ppu", ppu_class: "physical" },
          { alias: "mock-ppu-01", ppu_class: "mock" }] })
        : Response.json({ ok: true, mock_runtime: {} });
    };
    const response = await bff.relayManagerPpuRequest(new Request(
      "http://127.0.0.1:10000/api/manager/ppu/api/mock/runtime?scope=mock-fleet", {
        headers: { Cookie: "plasma-manager-ppu-alias=physical-ppu" },
      }), "/api/mock/runtime");
    assert.equal(response.status, 200);
    assert.ok(forwarded.at(-1).endsWith("/api/ppus/mock-ppu-01/gateway/api/mock/runtime"));
    process.env.PLASMA_MANAGER_MOCK_SETTINGS_ALIAS = "physical-ppu";
    assert.equal((await bff.relayManagerPpuRequest(new Request(
      "http://127.0.0.1:10000/api/manager/ppu/api/mock/runtime?scope=mock-fleet"), "/api/mock/runtime")).status, 503);
  } finally {
    globalThis.fetch = fetchBefore;
    if (before === undefined) delete process.env.PLASMA_MANAGER_MOCK_SETTINGS_ALIAS;
    else process.env.PLASMA_MANAGER_MOCK_SETTINGS_ALIAS = before;
  }
});

test("standalone Mock PMode entry reuses Factory Console and advertises simulated evidence", async () => {
  const page = await readFile(new URL("../app/fleet/mock/page.tsx", import.meta.url), "utf8");
  const consoleSource = await readFile(new URL("../app/fleet/factory-console-v2.tsx", import.meta.url), "utf8");
  assert.match(page, /<FactoryConsoleV2 mockOnly/);
  assert.match(consoleSource, /const requiredPpuClass = mockOnly \? "mock" : "physical"/);
  assert.match(consoleSource, /factoryTopologyForClass\(topology, requiredPpuClass\)/);
  assert.match(consoleSource, /MOCK RESULT · Simulation only/);
});

test("public visitor session is exclusive and its cookie is server-issued", async (t) => {
  t.after(() => {
    clearTimeout(globalThis.__plasmaPublicDemoSession?.timer);
    delete globalThis.__plasmaPublicDemoSession;
  });
  const sessionSource = await readFile(new URL("../../../controller/bff/src/public-demo-session.ts", import.meta.url), "utf8");
  const sessionCode = ts.transpileModule(sessionSource, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
  }).outputText;
  const sessions = await import("data:text/javascript;base64," + Buffer.from(sessionCode).toString("base64"));
  const first = sessions.admitPublicDemoVisitor(undefined);
  assert.equal(first.allowed, true);
  assert.ok(first.id);
  assert.equal(sessions.admitPublicDemoVisitor(undefined).status, 423);
  assert.equal(sessions.admitPublicDemoVisitor("forged").status, 423);
  assert.equal(sessions.admitPublicDemoVisitor(first.id).allowed, true);
  assert.match(sessions.publicDemoSessionCookie(first.id, true), /HttpOnly; SameSite=Strict; Max-Age=1800; Secure$/);
});

test("idle reset excludes late and in-flight mutations and preserves unknown outcomes", async (t) => {
  const savedIdle = process.env.PLASMA_PUBLIC_DEMO_IDLE_MS;
  const savedManager = process.env.PLASMA_MANAGER_API_URL;
  process.env.PLASMA_PUBLIC_DEMO_IDLE_MS = "5000";
  process.env.PLASMA_MANAGER_API_URL = "http://127.0.0.1:18180";
  t.mock.timers.enable({ apis: ["Date", "setTimeout"], now: 0 });
  t.after(() => {
    clearTimeout(globalThis.__plasmaPublicDemoSession?.timer);
    delete globalThis.__plasmaPublicDemoSession;
    if (savedIdle === undefined) delete process.env.PLASMA_PUBLIC_DEMO_IDLE_MS;
    else process.env.PLASMA_PUBLIC_DEMO_IDLE_MS = savedIdle;
    if (savedManager === undefined) delete process.env.PLASMA_MANAGER_API_URL;
    else process.env.PLASMA_MANAGER_API_URL = savedManager;
  });
  const sessionSource = await readFile(new URL("../../../controller/bff/src/public-demo-session.ts", import.meta.url), "utf8");
  const sessionCode = ts.transpileModule(sessionSource, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
  }).outputText;
  const sessions = await import("data:text/javascript;base64," + Buffer.from(sessionCode).toString("base64") + "#idle-race");
  const exit = t.mock.method(process, "exit", () => {});
  const flush = () => new Promise(setImmediate);
  const first = sessions.admitPublicDemoVisitor(undefined);
  const request = new Request("http://127.0.0.1:10000/api/manager/programming/batches", {
    method: "POST", headers: { Cookie: `plasma-demo-session=${first.id}` },
  });
  const forged = new Request(request.url, { method: "POST", headers: { Cookie: "plasma-demo-session=forged" } });
  assert.equal(sessions.beginPublicDemoMutation(forged), null);
  const lease = sessions.beginPublicDemoMutation(request);
  assert.equal(typeof lease, "function");
  assert.equal(sessions.recordPublicDemoBatch("a".repeat(32)), true);
  let resolveLookup;
  const fetchMock = t.mock.method(globalThis, "fetch", () => new Promise(resolve => { resolveLookup = resolve; }));

  // An already forwarded mutation prevents even starting the idle lookup.
  t.mock.timers.tick(5000);
  assert.equal(fetchMock.mock.callCount(), 0);
  assert.equal(exit.mock.callCount(), 0);
  lease();
  lease(); // idempotent release
  sessions.setPublicDemoSubmissionUncertain(true);
  t.mock.timers.tick(5000);
  assert.equal(fetchMock.mock.callCount(), 0);
  sessions.setPublicDemoSubmissionUncertain(false);

  // The manager lookup is deliberately paused across the admission attempt.
  t.mock.timers.tick(5000);
  assert.equal(fetchMock.mock.callCount(), 1);
  assert.equal(sessions.admitPublicDemoVisitor(first.id).status, 503);
  assert.equal(sessions.admitPublicDemoVisitor(undefined, true).status, 503);
  assert.equal(sessions.admitPublicDemoVisitor("forged", true).status, 503);
  assert.equal(sessions.admitPublicDemoVisitor(first.id, true).allowed, true);
  assert.equal(sessions.beginPublicDemoMutation(request), null);
  resolveLookup(Response.json({ batch: { state: "finished", outcome: "OUTCOME_UNKNOWN" } }));
  await flush();
  assert.equal(exit.mock.callCount(), 0);
  assert.equal(sessions.admitPublicDemoVisitor(first.id).allowed, true);

  t.mock.timers.tick(5000);
  resolveLookup(Response.json({ batch: { state: "finished" } }));
  await flush();
  assert.equal(exit.mock.callCount(), 0);
  t.mock.timers.tick(5000);
  resolveLookup(new Response(null, { status: 503 }));
  await flush();
  assert.equal(exit.mock.callCount(), 0);
  t.mock.timers.tick(5000);
  assert.equal(sessions.admitPublicDemoVisitor(first.id, true).allowed, true);
  resolveLookup(Response.json({ batch: { state: "finished", outcome: "PASS" } }));
  await flush();
  assert.equal(exit.mock.callCount(), 0, "owner read cancels idle rotation");
  t.mock.timers.tick(5000);
  resolveLookup(Response.json({ batch: { state: "finished", outcome: "PASS" } }));
  await flush();
  assert.equal(exit.mock.callCount(), 1);
  assert.deepEqual(exit.mock.calls[0].arguments, [75]);
});

test("Factory PPU scope uses the enrolled class, removes empty Facilities and rejects unknown", async () => {
  const source = await readFile(new URL("../app/fleet/managed-factory-backend.ts", import.meta.url), "utf8");
  const body = source.slice(source.indexOf("export function factoryTopologyForClass("), source.indexOf("/** Factory catalog keyed"));
  const js = ts.transpileModule(body, { compilerOptions: { module: ts.ModuleKind.ES2022 } }).outputText;
  const { factoryTopologyForClass } = await import("data:text/javascript;base64," + Buffer.from(js).toString("base64"));
  const physical = { alias: "mock-looking-name", ppuClass: "physical" };
  const mock = { alias: "physical-looking-name", ppuClass: "mock" };
  const unknown = { alias: "unknown", ppuClass: "unknown" };
  const topology = { ppus: [physical, mock, unknown], facilities: [
    { facilityId: "mixed", ppus: [physical, mock] },
    { facilityId: "unclassified", ppus: [unknown] },
  ], observedAt: "now" };
  for (const [kind, expected] of [["physical", physical], ["mock", mock]]) {
    const selected = factoryTopologyForClass(topology, kind);
    assert.deepEqual(selected.ppus, [expected]);
    assert.deepEqual(selected.facilities, [{ facilityId: "mixed", ppus: [expected] }]);
    assert.equal(selected.observedAt, "now");
  }
  assert.equal(topology.ppus.length, 3);
  assert.equal(topology.facilities.length, 2);
});
