import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

const source = await readFile(new URL("../app/api/manager/manager-bff.ts", import.meta.url), "utf8");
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

test("standalone Mock PMode entry reuses Factory Console and advertises simulated evidence", async () => {
  const page = await readFile(new URL("../app/fleet/mock/page.tsx", import.meta.url), "utf8");
  const consoleSource = await readFile(new URL("../app/fleet/factory-console-v2.tsx", import.meta.url), "utf8");
  assert.match(page, /<FactoryConsoleV2 mockOnly/);
  assert.match(consoleSource, /ppuClass === "mock"/);
  assert.match(consoleSource, /MOCK RESULT · Simulation only/);
});

test("public visitor session is exclusive and its cookie is server-issued", async () => {
  const sessionSource = await readFile(new URL("../app/public-demo-session.ts", import.meta.url), "utf8");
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
