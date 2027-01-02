import assert from "node:assert/strict";
import { copyFile, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test, { after, before, beforeEach } from "node:test";
import { pathToFileURL } from "node:url";

// #2119: the Console may ask a PPU to end one interrupted Bundle installation,
// and nothing else of the reconciliation route.
const ts = createRequire(new URL("../../web/package.json", import.meta.url))("typescript");
const src = new URL("../src/", import.meta.url);
const ORIGIN = "https://control-station.example.test";
const environment = {
  PLASMA_CONTROL_STATION_MODE: "managed",
  PLASMA_MANAGER_API_URL: "http://127.0.0.1:18081",
  PLASMA_MANAGER_MAINTENANCE_CAPABILITY_SECRET: "test-maintenance-capability-secret-0123456789abcdef",
  PLASMA_CONTROL_STATION_PUBLIC_ORIGIN: ORIGIN,
  PLASMA_MANAGER_REGISTRY_POLICY: "fixed-lifecycle",
};
const saved = {};
const realFetch = globalThis.fetch;
const forwarded = [];
const BODY = { action: "bundle.install.reconcile", transaction_id: "a".repeat(32), explicit_request: true };
let workDir;
let relay;
let cookieFor;
let answer;

before(async () => {
  for (const [name, value] of Object.entries(environment)) {
    saved[name] = process.env[name];
    process.env[name] = value;
  }
  workDir = await mkdtemp(join(tmpdir(), "plasma-bundle-reconcile-"));
  for (const name of ["bootstrap-bff", "manager-bff"]) {
    const { outputText } = ts.transpileModule(await readFile(new URL(`${name}.ts`, src), "utf8"), {
      compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
    });
    await writeFile(join(workDir, `${name}.mjs`), outputText.replace('"./manager-bff"', '"./manager-bff.mjs"'));
  }
  await copyFile(new URL("maintenance-capability.mjs", src), join(workDir, "maintenance-capability.mjs"));
  ({ relayManagerBootstrapRequest: relay } = await import(pathToFileURL(join(workDir, "bootstrap-bff.mjs")).href));
  const capability = await import(pathToFileURL(join(workDir, "maintenance-capability.mjs")).href);
  cookieFor = alias => capability.issueMaintenanceCapabilityCookie(alias).split(";", 1)[0];
  globalThis.fetch = async (url, init) => {
    forwarded.push([String(url), init.method, JSON.parse(Buffer.from(init.body).toString("utf8"))]);
    return answer();
  };
});

beforeEach(() => {
  forwarded.length = 0;
  answer = () => Response.json({ ok: true });
});

after(async () => {
  globalThis.fetch = realFetch;
  for (const [name, value] of Object.entries(saved)) {
    if (value === undefined) delete process.env[name];
    else process.env[name] = value;
  }
  await rm(workDir, { recursive: true, force: true });
});

const send = (body, { method = "POST", headers = {} } = {}) => relay(
  new Request(`${ORIGIN}/api/manager/registry/z2/bootstrap/deployment/reconcile`, {
    method, ...(method === "GET" ? {} : { body: typeof body === "string" ? body : JSON.stringify(body) }),
    headers: { Origin: ORIGIN, Cookie: cookieFor("z2"), "Content-Type": "application/json", ...headers },
  }), "z2", "deployment/reconcile");

test("the one action reaches the Manager once and unchanged", async () => {
  assert.equal((await send(BODY)).status, 200);
  assert.deepEqual(forwarded, [["http://127.0.0.1:18081/api/registry/z2/bootstrap/deployment/reconcile", "POST", BODY]]);
});

test("the reason of a refusal comes back unchanged", async () => {
  const refusal = { ok: false, error: "deployment_reconciliation_denied", code: "RECONCILE_COORDINATOR_PAST_VERIFICATION", detail: { kind: "bundle", state: "staging" } };
  answer = () => Response.json(refusal, { status: 409 });
  const response = await send(BODY);
  assert.equal(response.status, 409);
  assert.deepEqual(await response.json(), refusal);
  assert.equal(forwarded.length, 1);
});

test("a lost answer is reported and never sent again", async () => {
  answer = () => { throw new TypeError("fetch failed"); };
  assert.ok((await send(BODY)).status >= 500);
  assert.equal(forwarded.length, 1);
});

test("every other request of this route is refused and not sent", async () => {
  const { action, ...withoutAction } = BODY;
  for (const body of [
    { ...BODY, action: "runtime.activation.reconcile" },
    { transaction_id: BODY.transaction_id, expected: {}, explicit_request: true }, // the Runtime action
    withoutAction,
    { ...BODY, force: true },
    { ...BODY, explicit_request: "true" },
    { ...BODY, explicit_request: false },
    { ...BODY, transaction_id: "../x" },
    { ...BODY, transaction_id: [BODY.transaction_id] },
    [action], "null", "{", "1",
  ]) {
    const response = await send(body);
    assert.equal(response.status, 400, JSON.stringify(body));
    assert.equal((await response.json()).error.code, "reconciliation_not_allowed");
  }
  assert.equal((await send(undefined, { method: "GET" })).status, 404);
  assert.deepEqual(forwarded, []);
});

test("it needs the maintenance capability of this PPU and the Console's own origin", async () => {
  for (const headers of [{ Cookie: "" }, { Cookie: cookieFor("z3") }, { Origin: "https://elsewhere.example.test" }]) {
    const response = await send(BODY, { headers });
    assert.ok([401, 403].includes(response.status), String(response.status));
  }
  assert.deepEqual(forwarded, []);
});
