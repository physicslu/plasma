// AF-01 PR 2: the machine API of the BFF, against a recording Manager.
import assert from "node:assert/strict";
import { copyFile, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test, { after, before, beforeEach } from "node:test";
import { pathToFileURL } from "node:url";

const ts = createRequire(new URL("../../web/package.json", import.meta.url))("typescript");
const src = new URL("../src/", import.meta.url);
const HOST = "machine.example.test";
const TOKEN = "plasma_mc_cell-1." + "A".repeat(43);
const HEX = "a".repeat(32);
const GOOD = { Authorization: `Bearer ${TOKEN}`, "X-Forwarded-Proto": "https" };
const realFetch = globalThis.fetch;
const savedEnv = { ...process.env };
let bff, workDir, sent;

before(async () => {
  workDir = await mkdtemp(join(tmpdir(), "plasma-machine-bff-"));
  for (const name of ["machine-bff", "manager-bff"]) {
    const { outputText } = ts.transpileModule(await readFile(new URL(`${name}.ts`, src), "utf8"), {
      compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
    });
    await writeFile(join(workDir, `${name}.mjs`), outputText.replace('"./manager-bff"', '"./manager-bff.mjs"'));
  }
  await copyFile(new URL("maintenance-capability.mjs", src), join(workDir, "maintenance-capability.mjs"));
  bff = await import(pathToFileURL(join(workDir, "machine-bff.mjs")).href);
});
beforeEach(() => {
  Object.assign(process.env, {
    PLASMA_MACHINE_API_ORIGIN: `https://${HOST}`, HOST: "127.0.0.1",
    PLASMA_CONTROL_STATION_MODE: "managed", PLASMA_MANAGER_API_URL: "http://127.0.0.1:18180",
  });
  sent = [];
  globalThis.fetch = async (url, init) => {
    sent.push({ url: String(url), ...init });
    return Response.json({ ok: true });
  };
});
after(async () => {
  globalThis.fetch = realFetch;
  process.env = savedEnv;
  await rm(workDir, { recursive: true, force: true });
});

const call = (method, resource, headers = GOOD, host = HOST) => bff.relayMachineRequest(new Request(
  `http://${host}/api/machine/${resource}`, { method, headers, ...(method === "GET" ? {} : { body: "{}" }) }));
async function refused(response, status, code) {
  assert.equal(response.status, status);
  assert.equal((await response.json()).error.code, code);
  assert.deepEqual(sent, [], "nothing may reach the Manager");
}

test("only the listed routes and methods are relayed, and they are the Manager's own machine routes", async () => {
  const manager = await readFile(new URL("../../manager/src/plasma_manager/machine_auth.py", import.meta.url), "utf8");
  const order = /^_ORDER = "([^"]+)"$/m.exec(manager)[1];
  const rules = [...manager.matchAll(/\("(GET|POST)", rf?"([^"]+)", \(/g)]
    .map(([, method, path]) => [method, new RegExp(`^${path.replaceAll("{_HEX}", "[0-9a-f]{32}").replaceAll("{_ORDER}", order)}$`)]);
  assert.equal(rules.length, 11);
  const allowed = [];
  for (const method of ["GET", "POST", "PUT", "PATCH", "DELETE"]) {
    for (const resource of ["", "fleet", "devices/search", "registry", "mock-fleet", "mock-fleet/stop", "events",
      "health/live", "catalog/management", "ppus/p/gateway/api/status", `registry/p/bootstrap/programming/runs/${HEX}/acknowledge`,
      "programming/history", "programming/unknown-runs", "programming/removed-ppu-acks", "programming/profiles", "programming/production-log/files", "programming/starts",
      `programming/starts/${HEX}`, `programming/starts/${HEX}/void`, "programming/batches", `programming/batches/${HEX}`,
      `programming/batches/${HEX}/cycles`, `programming/batches/${HEX}/stop`, `programming/batches/${HEX}/continue`,
      `programming/batches/${HEX.slice(1)}`, `programming/batches/${HEX}/`, `programming/batches/${HEX}%2fcontinue`,
      "programming/work-orders", "programming/work-orders/WO-1", "programming/work-orders/WO.1_a-b/close", "programming/work-orders/close",
      "programming/work-orders/", "programming/work-orders/WO-1/", "programming/work-orders/WO-1/close/", "programming/work-orders/WO-1/acknowledge",
      "programming/work-orders/WO-1/handler-events", "programming/work-orders/WO-1/handler-events/", "programming/work-orders/WO-1%2fhandler-events",
      "programming/work-orders/WO-1/site-cleared", "programming/work-orders/handler-events",
      "programming/work-orders/.WO", "programming/work-orders/WO%2D1", "programming/work-orders/WO-1%2fclose", "programming/work-orders/WO-1%0a",
      "programming/work-orders/%252e%252e/starts", "programming/work-orders/WO 1", `programming/work-orders/${"A".repeat(64)}`, `programming/work-orders/${"A".repeat(65)}`]) {
      sent = [];
      const response = await call(method, resource);
      const relayed = rules.some(([m, path]) => m === method && path.test(`/api/${resource}`));
      if (relayed) {
        assert.equal(response.status, 200, `${method} ${resource}`);
        assert.equal(sent[0].url, `http://127.0.0.1:18180/api/${resource}`);
        allowed.push(`${method} ${resource}`);
      } else await refused(response, 404, "machine_route_not_allowed");
    }
  }
  assert.equal(allowed.length, 18);
  assert.deepEqual(allowed.filter(route => /handler-events|site-cleared/.test(route)),
    ["GET programming/work-orders/handler-events", "POST programming/work-orders/WO-1/handler-events"]);
});

test("the Manager gets the credential, the query and the body, and no other claim", async () => {
  const spoofed = { "X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1", Forwarded: "for=127.0.0.1",
    "X-Forwarded-Host": "127.0.0.1", "X-HTTP-Method-Override": "DELETE", "X-Remote-User": "owner",
    "X-Plasma-Actor": "owner", "X-Plasma-Catalog-Publisher": "x", Cookie: "plasma-manager-maintenance=x" };
  assert.equal((await call("POST", "programming/starts?a=1", { ...GOOD, ...spoofed, "Content-Type": "application/json" })).status, 200);
  assert.equal(sent[0].url, "http://127.0.0.1:18180/api/programming/starts?a=1");
  assert.deepEqual([...sent[0].headers.keys()].sort(), ["authorization", "content-type"]);
  assert.equal(sent[0].headers.get("Authorization"), `Bearer ${TOKEN}`);
  assert.equal(new TextDecoder().decode(sent[0].body), "{}");
});

test("a request without a well-formed machine credential never reaches the Manager", async () => {
  for (const value of [undefined, "", "Basic dTpw", "Bearer x", TOKEN, `bearer ${TOKEN}`, `Bearer ${TOKEN}x`,
    `Bearer ${TOKEN}, Bearer ${TOKEN}`, `Bearer plasma_mc_.${"A".repeat(43)}`]) {
    const headers = { "X-Forwarded-Proto": "https", ...(value === undefined ? {} : { Authorization: value }) };
    for (const [method, resource] of [["GET", "fleet"], ["POST", "programming/starts"]]) {
      await refused(await call(method, resource, headers), 401, "machine_credential_refused");
    }
  }
});

test("a refusal by the Manager is passed on and never retried as someone else", async () => {
  globalThis.fetch = async (url, init) => {
    sent.push({ url, init });
    return Response.json({ ok: false, error: { code: "machine_credential_refused" } }, { status: 401 });
  };
  assert.equal((await call("POST", "programming/starts")).status, 401);
  assert.equal(sent.length, 1);
});

test("HTTPS on the machine host name is required", async () => {
  for (const proto of [undefined, "http", "https, http", "http, https", "HTTPS"]) {
    const headers = { Authorization: GOOD.Authorization, ...(proto ? { "X-Forwarded-Proto": proto } : {}) };
    await refused(await call("POST", "programming/starts", headers), 403, "machine_https_required");
  }
  for (const host of ["127.0.0.1:18190", "localhost", "other.example.test"]) {
    await refused(await call("GET", "fleet", GOOD, host), 403, "machine_https_required");
  }
  assert.equal((await call("GET", "fleet", GOOD, `${HOST}:8443`)).status, 200);
});

test("the machine API is off unless its HTTPS origin is set and the Console listens on loopback", async () => {
  for (const [name, values] of [
    ["PLASMA_MACHINE_API_ORIGIN", [undefined, "", `http://${HOST}`, `https://${HOST}/`, `https://u:p@${HOST}`, "x"]],
    ["HOST", [undefined, "0.0.0.0", "::", "192.0.2.1"]],
  ]) {
    const valid = process.env[name];
    for (const value of values) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
      await refused(await call("POST", "programming/starts"), 503, "machine_api_unavailable");
    }
    process.env[name] = valid;
  }
});

test("a browser cannot write through the machine API", async () => {
  await refused(await call("POST", "programming/starts", { ...GOOD, Origin: `https://${HOST}` }), 403, "browser_write_refused");
});

test("the machine host name never serves the Console or an Owner route", async () => {
  const guard = url => bff.machineHostGuard(new Request(url));
  const owner = ["/", "/engineering", "/api/fleet", "/api/manager/programming/starts", "/api/machine", "/api/machine/../manager/registry"];
  for (const host of [HOST, `${HOST}:8443`, HOST.toUpperCase(), `${HOST}.`]) {
    for (const path of owner) assert.equal(guard(`http://${host}${path}`)?.status, 404, host + path);
    assert.equal(guard(`http://${host}/api/machine/fleet`), undefined);
  }
  for (const path of owner) assert.equal(guard(`http://127.0.0.1:18190${path}`), undefined);
  // A TLS front that replaces Host is not a local Owner; the Console's own public origin is.
  const fronted = (host, path) => bff.machineHostGuard(new Request(`http://${host}${path}`, { headers: { "X-Forwarded-Proto": "https" } }));
  for (const host of ["127.0.0.1:18190", "localhost", "[::1]:18190", "console:18190"]) {
    for (const path of owner) assert.equal(fronted(host, path)?.status, 404, host + path);
    assert.equal(fronted(host, "/api/machine/fleet"), undefined);
  }
  process.env.PLASMA_CONTROL_STATION_PUBLIC_ORIGIN = "https://console.example.test";
  for (const path of owner) assert.equal(fronted("console.example.test", path), undefined);
  assert.equal(fronted("127.0.0.1", "/")?.status, 404);
  delete process.env.PLASMA_CONTROL_STATION_PUBLIC_ORIGIN;
  process.env.PLASMA_MACHINE_API_ORIGIN = `http://${HOST}`; // invalid: no name is served
  assert.equal(guard("http://127.0.0.1:18190/")?.status, 404);
  delete process.env.PLASMA_MACHINE_API_ORIGIN; // default installation: nothing changes
  for (const path of owner) assert.equal(guard(`http://${HOST}${path}`) ?? fronted("127.0.0.1", path), undefined);
  const proxy = await readFile(new URL("../../web/proxy.ts", import.meta.url), "utf8");
  assert.match(proxy, /export function proxy\(request: Request\)[^{]*\{\s*return machineHostGuard\(request\);/);
  assert.doesNotMatch(proxy, /matcher/);
});
