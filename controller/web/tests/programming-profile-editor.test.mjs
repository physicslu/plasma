import assert from "node:assert/strict";
import { copyFile, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test, { after, before } from "node:test";
import { pathToFileURL } from "node:url";
import ts from "typescript";

// Programming Profile v2 Phase 3: the Profile Editor in EMode, Profile
// selection in PMode, and the BFF relay of the Manager Profile resources.
// The shipped BFF TypeScript is transpiled and run against a recording
// Manager fetch; the Manager itself is covered by the Python suite.

const root = new URL("../", import.meta.url);
const read = path => readFile(new URL(path, root), "utf8");
const bffDir = new URL("../../../controller/bff/src/", import.meta.url);
const ORIGIN = "https://control-station.example.example";
const ALIAS = "z2";
const PROFILE = "a".repeat(32);

let relay;
let capability;
let workDir;
const forwarded = [];
const realFetch = globalThis.fetch;

before(async () => {
  workDir = await mkdtemp(join(tmpdir(), "plasma-profile-bff-"));
  for (const name of ["bootstrap-bff", "manager-bff"]) {
    const source = await readFile(new URL(`${name}.ts`, bffDir), "utf8");
    const { outputText } = ts.transpileModule(source, {
      compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
    });
    await writeFile(join(workDir, `${name}.mjs`), outputText
      .replace('"./manager-bff"', '"./manager-bff.mjs"'));
  }
  await copyFile(new URL("maintenance-capability.mjs", bffDir), join(workDir, "maintenance-capability.mjs"));
  relay = (await import(pathToFileURL(join(workDir, "bootstrap-bff.mjs")).href)).relayManagerProgrammingRequest;
  capability = await import(pathToFileURL(join(workDir, "maintenance-capability.mjs")).href);
  process.env.PLASMA_CONTROL_STATION_MODE = "managed";
  process.env.PLASMA_MANAGER_API_URL = "http://127.0.0.1:18081";
  process.env.PLASMA_MANAGER_MAINTENANCE_CAPABILITY_SECRET = "test-maintenance-capability-secret-0123456789abcdef";
  process.env.PLASMA_CONTROL_STATION_PUBLIC_ORIGIN = ORIGIN;
  // The capability is enforced where the Registry lifecycle is fixed.
  process.env.PLASMA_MANAGER_REGISTRY_POLICY = "fixed-lifecycle";
  globalThis.fetch = async (url, init = {}) => {
    forwarded.push({ url: String(url), method: init.method, body: init.body ? Buffer.from(init.body).toString() : null });
    return Response.json({ ok: true }, { status: 200 });
  };
});

after(async () => {
  globalThis.fetch = realFetch;
  if (workDir) await rm(workDir, { recursive: true, force: true });
});

function call(method, path, { body, cookie, origin = ORIGIN } = {}) {
  const request = new Request(`${ORIGIN}/api/manager/programming/${path}`, {
    method,
    headers: { Origin: origin, ...(cookie ? { Cookie: cookie } : {}),
      ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  return relay(request, path.split("?")[0]);
}

const cookie = () => capability.issueMaintenanceCapabilityCookie(ALIAS).split(";", 1)[0];

test("Profile reads are relayed with only the ICPN filter or the revision", async () => {
  forwarded.length = 0;
  assert.equal((await call("GET", `profiles?icpn=STM32F103C8T6&ppu_alias=${ALIAS}&x=1`)).status, 200);
  assert.equal((await call("GET", `profiles/${PROFILE}?revision=2&debug=1`)).status, 200);
  assert.equal((await call("GET", "profiles?icpn=bad%20icpn")).status, 200);
  assert.deepEqual(forwarded.map(item => item.url), [
    `http://127.0.0.1:18081/api/programming/profiles?icpn=STM32F103C8T6&ppu_alias=${ALIAS}`,
    `http://127.0.0.1:18081/api/programming/profiles/${PROFILE}?revision=2`,
    "http://127.0.0.1:18081/api/programming/profiles",
  ]);
});

test("Profile mutations need the same-origin maintenance capability of the declared PPU", async () => {
  forwarded.length = 0;
  const body = { revision: 1, display_name: "x", base_route_id: "r", profile: {} };
  assert.equal((await call("PUT", `profiles/${PROFILE}?ppu_alias=${ALIAS}`, { body })).status, 403);
  assert.equal((await call("PUT", `profiles/${PROFILE}`, { body, cookie: cookie() })).status, 400);
  assert.equal((await call("PUT", `profiles/${PROFILE}?ppu_alias=${ALIAS}`,
    { body, cookie: cookie(), origin: "https://evil.example" })).status, 403);
  assert.equal(forwarded.length, 0);
  assert.equal((await call("POST", `profiles?ppu_alias=${ALIAS}`, { body, cookie: cookie() })).status, 200);
  assert.equal((await call("PUT", `profiles/${PROFILE}?ppu_alias=${ALIAS}`, { body, cookie: cookie() })).status, 200);
  assert.equal((await call("DELETE", `profiles/${PROFILE}?ppu_alias=${ALIAS}&revision=3`, { cookie: cookie() })).status, 200);
  assert.deepEqual(forwarded.map(item => [item.method, item.url]), [
    ["POST", "http://127.0.0.1:18081/api/programming/profiles"],
    ["PUT", `http://127.0.0.1:18081/api/programming/profiles/${PROFILE}`],
    ["DELETE", `http://127.0.0.1:18081/api/programming/profiles/${PROFILE}?revision=3`],
  ]);
  // The PPU claim is never forwarded; the body is relayed unchanged.
  assert.deepEqual(JSON.parse(forwarded[1].body), body);
});

test("a Project file is made or opened for a declared PPU with its capability; no other Project route exists", async () => {
  forwarded.length = 0;
  const body = { project_base64: "eA==" };
  for (const path of ["projects", "projects/open"]) {
    assert.equal((await call("POST", `${path}?ppu_alias=${ALIAS}`, { body })).status, 403);
    assert.equal((await call("POST", path, { body, cookie: cookie() })).status, 400);
    assert.equal((await call("POST", `${path}?ppu_alias=${ALIAS}`, { body, cookie: cookie(), origin: "https://evil.example" })).status, 403);
  }
  for (const [method, path] of [["GET", "projects"], ["DELETE", "projects/open"], ["PUT", "projects"],
    ["POST", "projects/save"], ["POST", "fpga-images"]]) {
    assert.equal((await call(method, `${path}?ppu_alias=${ALIAS}`, { cookie: cookie(),
      body: ["GET", "DELETE"].includes(method) ? undefined : body })).status, 404, `${method} ${path}`);
  }
  assert.equal(forwarded.length, 0);
  assert.equal((await call("POST", `projects?ppu_alias=${ALIAS}`, { body, cookie: cookie() })).status, 200);
  assert.equal((await call("POST", `projects/open?ppu_alias=${ALIAS}`, { body, cookie: cookie() })).status, 200);
  assert.equal((await call("GET", "fpga-images?x=1")).status, 200);
  assert.deepEqual(forwarded.map(item => item.url), ["projects", "projects/open", "fpga-images"]
    .map(path => `http://127.0.0.1:18081/api/programming/${path}`));
  assert.deepEqual(JSON.parse(forwarded[0].body), body);
});

test("only the capability of the same PPU closes the ACKs of a removed PPU, and the BFF names the actor (#1871)", async () => {
  forwarded.length = 0;
  const path = "removed-ppu-acks";
  const body = { ppu_alias: ALIAS, reason: "broken", close: "PPU_REMOVED_FOR_GOOD" };
  const own = `${path}?ppu_alias=${ALIAS}`;
  assert.equal((await call("POST", own, { body })).status, 403);
  assert.equal((await call("POST", path, { body, cookie: cookie() })).status, 400);
  assert.equal((await call("POST", own, { body: { ...body, ppu_alias: "z3" }, cookie: cookie() })).status, 400);
  assert.equal((await call("POST", own, { body: { ...body, actor: "me" }, cookie: cookie() })).status, 400);
  assert.equal((await call("DELETE", own, { cookie: cookie() })).status, 404);
  assert.equal(forwarded.length, 0);
  assert.equal((await call("GET", path)).status, 200);
  assert.equal((await call("POST", own, { body, cookie: cookie() })).status, 200);
  assert.deepEqual(forwarded.map(item => item.url), Array(2).fill(`http://127.0.0.1:18081/api/programming/${path}`));
  const { actor, ...rest } = JSON.parse(forwarded[1].body);
  assert.deepEqual(rest, body);
  assert.match(actor, /^maintenance-capability:/);
});

test("only the Profile resources accept PUT / DELETE", async () => {
  forwarded.length = 0;
  for (const [method, path] of [["PUT", "profiles"], ["DELETE", "profiles"], ["PUT", "batches/" + PROFILE],
    ["DELETE", "starts/" + PROFILE], ["PATCH", `profiles/${PROFILE}`], ["PUT", "profiles/not-an-id"]]) {
    const response = await call(method, `${path}?ppu_alias=${ALIAS}`, { cookie: cookie(),
      body: method === "DELETE" ? undefined : { revision: 1 } });
    assert.equal(response.status, 404, `${method} ${path}`);
  }
  assert.equal(forwarded.length, 0);
});

test("EMode edits Profiles; PMode only selects and views them", async () => {
  const emode = await read("app/engineering/managed-programming-workspace.tsx");
  const pmode = await read("app/fleet/factory-console-v2.tsx");
  const editor = await read("app/engineering/programming-profile-editor.tsx");
  const panel = await read("app/operator-ui/programming-job-panel.tsx");
  assert.match(emode, /<ProgrammingProfileSelector\s+mode="engineering"/);
  assert.match(pmode, /<ProgrammingProfileSelector\s+mode="production"/);
  // The Editor and every mutation exist only where mode is engineering.
  assert.match(editor, /const editable = mode === "engineering";/);
  assert.match(editor, /\{editable && draft && \(/);
  assert.match(editor, /\{editable && \(\s*<div className="programmingProfileActions">/);
  for (const section of ["general", "operations", "memory", "provider", "completion", "job", "electrical"]) {
    assert.match(editor, new RegExp(`"${section}"`));
  }
  // Between the selected IC and the rest of the Job, inside field 2-1.
  assert.match(panel, /levels=\{targetLevels\}\s*\/>\s*\{profile && <div className="programmingJobProfileSlot" data-programming-job-profile>\{profile\}<\/div>\}/);
});

test("a Batch names only a SAVED Profile revision and an explicit Completion Policy", async () => {
  const api = await read("app/engineering/bundle-programming-api.ts");
  const editor = await read("app/engineering/programming-profile-editor.tsx");
  const emode = await read("app/engineering/managed-programming-workspace.tsx");
  assert.match(api, /\.\.\.\(input\.profile \? \{ profile: \{ \.\.\.input\.profile \} \} : \{\}\)/);
  assert.match(api, /target_finalization: input\.targetFinalization/);
  assert.match(api, /export type ProgrammingProfileReference = \{ profile_id: string; revision: number; snapshot_sha256: string \};/);
  // The reference comes from the saved view, never from the editor draft.
  assert.match(editor, /reference: view\.kind === "user" && view\.profile_id && view\.revision != null/);
  assert.match(emode, /const profileFields = \{ profile: selectedProfile\?\.reference \?\? null, targetFinalization: runFinalization, route: setup\.route \};/);
  assert.match(editor, /Unsaved changes are never used by a Job/);
  // NO_RESET is fixed; READ never resets (Manager-enforced, shown here).
  assert.match(editor, /disabled=\{disabled \|\| policy === "NO_RESET" \|\| !routeAllows\}/);
  assert.match(editor, /READ is always NO_RESET/);
  // Capability-aware: unsupported hardware is shown as such, never offered.
  assert.match(editor, /<option key=\{name\} value=\{name\} disabled=\{state !== "SUPPORTED"\}>/);
  // Revision conflicts are surfaced and nothing is overwritten.
  assert.match(editor, /profile_revision_conflict/);
});
