import assert from "node:assert/strict";
import { copyFile, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test, { after, before } from "node:test";
import { pathToFileURL } from "node:url";

// #2016: the Web UI submits the same Bundle the CLI and the Machine API do.
const ts = createRequire(new URL("../../web/package.json", import.meta.url))("typescript");
const src = new URL("../src/", import.meta.url);
const ORIGIN = "https://control-station.example.test";
const MIB = 1024 * 1024;
const LIMIT = 29 * MIB;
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
let workDir;
let relay;
let bootstrapRelay;
let cookie;

before(async () => {
  for (const [name, value] of Object.entries(environment)) {
    saved[name] = process.env[name];
    process.env[name] = value;
  }
  workDir = await mkdtemp(join(tmpdir(), "plasma-body-limit-"));
  for (const name of ["bootstrap-bff", "manager-bff"]) {
    const { outputText } = ts.transpileModule(await readFile(new URL(`${name}.ts`, src), "utf8"), {
      compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
    });
    await writeFile(join(workDir, `${name}.mjs`), outputText.replace('"./manager-bff"', '"./manager-bff.mjs"'));
  }
  await copyFile(new URL("maintenance-capability.mjs", src), join(workDir, "maintenance-capability.mjs"));
  ({ relayManagerProgrammingRequest: relay, relayManagerBootstrapRequest: bootstrapRelay } =
    await import(pathToFileURL(join(workDir, "bootstrap-bff.mjs")).href));
  const capability = await import(pathToFileURL(join(workDir, "maintenance-capability.mjs")).href);
  cookie = capability.issueMaintenanceCapabilityCookie("z2").split(";", 1)[0];
  globalThis.fetch = async (_url, init) => {
    forwarded.push(Buffer.from(init.body));
    return Response.json({ ok: true });
  };
});

after(async () => {
  globalThis.fetch = realFetch;
  for (const [name, value] of Object.entries(saved)) {
    if (value === undefined) delete process.env[name];
    else process.env[name] = value;
  }
  await rm(workDir, { recursive: true, force: true });
});

const batch = bundle => Buffer.from(JSON.stringify({
  targets: [{ ppu_alias: "z2", site_ids: [1, 2] }], bundle_base64: bundle.toString("base64"),
}));

/** A streamed body without Content-Length; `sent` counts what the relay pulled. */
function post(path, bytes, headers = {}) {
  const state = { sent: 0 };
  const body = new ReadableStream({
    pull(controller) {
      if (state.sent >= bytes.byteLength) return controller.close();
      controller.enqueue(bytes.subarray(state.sent, state.sent += MIB));
    },
  });
  state.request = new Request(`${ORIGIN}/api/manager/${path}`, {
    method: "POST", duplex: "half", body,
    headers: { Origin: ORIGIN, Cookie: cookie, "Content-Type": "application/json", ...headers },
  });
  return state;
}

async function refused(response, status, code) {
  assert.equal(response.status, status);
  assert.equal((await response.json()).error.code, code);
  assert.deepEqual(forwarded, []);
}

test("a Batch with a Bundle of up to 21 MiB reaches the Manager unchanged", async () => {
  for (const size of [Math.round(4.03 * MIB), 21 * MIB]) {
    const bytes = batch(Buffer.alloc(size, 0x5a));
    assert.equal((await relay(post("programming/batches", bytes).request, "batches")).status, 200);
    assert.ok(forwarded.pop().equals(bytes));
  }
});

test("a Project file of up to one Bundle reaches the Manager to be made, opened and started", async () => {
  const bytes = Buffer.from(JSON.stringify({ targets: [{ ppu_alias: "z2", site_ids: [1] }],
    project_base64: Buffer.alloc(21 * MIB + 256 * 1024, 0x5a).toString("base64") }));
  for (const resource of ["projects", "projects/open", "projects/export", "projects/import", "batches"]) {
    assert.equal((await relay(post(`programming/${resource}?ppu_alias=z2`, bytes).request, resource)).status, 200);
    assert.ok(forwarded.pop().equals(bytes));
  }
});

test("a Batch over the Manager's own request limit stops early and is not sent", async () => {
  const sent = post("programming/batches", Buffer.alloc(LIMIT + 8 * MIB, 0x61));
  await refused(await relay(sent.request, "batches"), 413, "bootstrap_request_too_large");
  assert.ok(sent.sent <= LIMIT + 3 * MIB);
});

test("every other browser request keeps the 2 MiB limit", async () => {
  const large = Buffer.alloc(2 * MIB + 1, 0x61);
  await refused(await relay(post("programming/starts?ppu_alias=z2", large).request, "starts"),
    413, "bootstrap_request_too_large");
  await refused(await bootstrapRelay(post("registry/z2/bootstrap/uploads", large).request, "z2", "uploads"),
    413, "bootstrap_request_too_large");
});

test("a large Batch still needs the origin and the capability of its PPU", async () => {
  const bytes = batch(Buffer.alloc(4 * MIB));
  const foreign = post("programming/batches", bytes, { Origin: "https://evil.example" });
  assert.equal((await relay(foreign.request, "batches")).status, 403);
  assert.ok(foreign.sent <= MIB, "a foreign origin is refused before its body is read");
  assert.equal((await relay(post("programming/batches", bytes, { Cookie: "" }).request, "batches")).status, 403);
  assert.deepEqual(forwarded, []);
});

test("page, CLI and Manager name the same Bundle limit", async () => {
  const read = path => readFile(new URL(`../../../${path}`, import.meta.url), "utf8");
  const manager = await read("software/python/plasma_opf/bundle_v3.py");
  assert.equal(/^MAX_BUNDLE_ARCHIVE_BYTES = (.+)$/m.exec(manager)[1], "21 * 1024 * 1024");
  assert.match(await read("utilities/plasmactl/src/plasma_cli/programming.py"), /^MAX_SOURCE_BYTES = 21 \* 1024 \* 1024$/m);
  assert.match(await read("controller/web/app/programming/managed-programming.ts"), /source === "bundle" \? 21 \* 1024 \* 1024/);
  assert.equal((await read("controller/web/app/i18n.tsx")).match(/Bundle.{0,6}\.zip.{0,12} 21 MiB/g).length, 2);
});
