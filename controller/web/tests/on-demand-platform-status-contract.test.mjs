import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

const source = path => readFile(new URL(`../app/engineering/${path}`, import.meta.url), "utf8");

// POLL-01: a full Bootstrap status makes the PPU verify every installed Bundle.
test("an open page never re-reads a settled Platform status on a timer", async () => {
  const [platform, overview, workspace] = await Promise.all([
    source("ppu-runtime-deployment.tsx"), source("ppu-overview-page.tsx"), source("managed-programming-workspace.tsx"),
  ]);
  assert.equal(platform.match(/setInterval/g).length, 1);
  assert.match(platform, /if \(!unsettled \|\| busy === "deploy" \|\| busy === "bundle"\) return;\s*const timer = window\.setInterval/);
  assert.match(platform, /unsettled = statusError !== null \|\| pendingSubmission !== null \|\| deploymentInFlight/);
  assert.match(overview, /\[selectedAlias, platformRequest, connectivity\.label, health\.label\]/);
  assert.doesNotMatch(overview, /\[selectedAlias, registry, fleet\]/);
  assert.match(workspace, /\["platform-unknown", "maintenance"\]\.includes\(availability\.code\)\) timer = setTimeout\(refresh, PLATFORM_RETRY_MS\)/);
  assert.match(workspace, /\[programmingAlias, fleetState, platformRequest\]/);
});

test("a Platform status shows when it was read and can be read again", async () => {
  assert.match(await source("ppu-runtime-deployment.tsx"), /Last checked: \{checkedAt/);
  assert.match(await source("ppu-overview-page.tsx"), /last checked: \{platformCheckedAt/);
  const workspace = await source("managed-programming-workspace.tsx");
  assert.match(workspace, /last checked \{platform\?\.alias === selectedAlias/);
  assert.match(workspace, />Recheck<\/button>/);
});

test("simultaneous Site reads are one request and never answer a read after a write", async () => {
  const js = ts.transpileModule(await source("ppu-registry-api.ts"), {
    compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 } }).outputText;
  const api = await import(`data:text/javascript,${encodeURIComponent(js)}`);
  const reads = [];
  const original = globalThis.fetch;
  const answer = body => ({ ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) });
  globalThis.fetch = (url, init) => init?.method === "POST"
    ? Promise.resolve(answer({ saved: true }))
    : new Promise(resolve => reads.push(() => resolve(answer({ read: reads.length }))));
  try {
    const first = api.getManagerPpuSites("a");
    assert.equal(api.getManagerPpuSites("a"), first);
    void api.getManagerPpuSites("b");
    assert.equal(reads.length, 2);
    await api.saveManagerPpuSite("a", 1, {}, `sha256:${"0".repeat(64)}`);
    const after = api.getManagerPpuSites("a");
    assert.notEqual(after, first);
    assert.equal(reads.length, 3);
    reads[0]();
    await first;
    assert.equal(api.getManagerPpuSites("a"), after); // the old read must not evict the new one
    reads[2]();
    await after;
    void api.getManagerPpuSites("a");
    assert.equal(reads.length, 4);
  } finally {
    globalThis.fetch = original;
  }
});
