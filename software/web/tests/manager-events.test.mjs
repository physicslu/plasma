import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

const source = await readFile(new URL("../app/manager-events.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
}).outputText;
const moduleUrl = "data:text/javascript;base64," + Buffer.from(compiled).toString("base64");

async function rig(t) {
  const saved = { window: globalThis.window, fetch: globalThis.fetch, EventSource: globalThis.EventSource };
  const storage = new Map();
  const streams = [];
  const posts = [];
  class Stream {
    constructor(url) { this.url = url; this.closed = false; streams.push(this); }
    addEventListener(name, listener) { assert.equal(name, "invalidate"); this.listener = listener; }
    emit(topics, v = 1) { this.listener({ data: JSON.stringify({ v, topics }) }); }
    close() { this.closed = true; }
    fail() { this.onerror(); }
  }
  globalThis.window = { sessionStorage: {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  } };
  globalThis.EventSource = Stream;
  globalThis.fetch = async (url, options) => {
    posts.push({ url, options });
    return new Response(null, { status: 204 });
  };
  const m = await import(moduleUrl + "#" + encodeURIComponent(t.name));
  t.after(() => { m.disableManagerEvents(); Object.assign(globalThis, saved); });
  return { m, storage, streams, posts };
}

test("one native-stream owner, authenticated admission, topic filtering, in-flight invalidation and cleanup", async t => {
  const { m, storage, streams, posts } = await rig(t);
  const token = "r".repeat(40);
  await m.enableManagerEvents(token);
  assert.equal(posts.length, 1);
  assert.equal(posts[0].url, "/api/manager/events");
  assert.equal(posts[0].options.headers.Authorization, "Bearer " + token);
  assert.equal(posts[0].options.credentials, "same-origin");
  assert.deepEqual([...storage.values()], ["1"]);
  assert.equal(streams.length, 1);
  assert.equal(streams[0].url, "/api/manager/events");
  assert.equal(m.getManagerEventsStatus(), "connecting");
  streams[0].emit(["fleet"]); // no initial resync yet
  assert.equal(m.getManagerEventsStatus(), "connecting");
  streams[0].emit(["resync"], 2);
  assert.equal(m.getManagerEventsStatus(), "connecting");
  streams[0].emit(["resync"]);
  assert.equal(m.getManagerEventsStatus(), "live");

  const before = m.managerEventRevision();
  streams[0].emit(["cycle"]); // arrives while an authoritative read is in flight
  const batch = new AbortController();
  let batchWoke = false;
  const pending = m.waitForManagerEvents(["batch", "cycle"], before, 10, batch.signal, 1000)
    .then(() => { batchWoke = true; });
  await pending;
  assert.equal(batchWoke, true);

  const since = m.managerEventRevision();
  const fleet = new AbortController();
  let fleetWoke = false;
  const waiting = m.waitForManagerEvents(["fleet"], since, 10, fleet.signal, 1000)
    .then(() => { fleetWoke = true; });
  streams[0].emit(["cycle"]);
  await new Promise(resolve => setTimeout(resolve, 25));
  assert.equal(fleetWoke, false);
  streams[0].emit(["fleet"]);
  await waiting;
  assert.equal(fleetWoke, true);
  assert.equal(streams.length, 1);
  m.disableManagerEvents();
  assert.equal(streams[0].closed, true);
  assert.equal(storage.size, 0);
  assert.equal(m.getManagerEventsStatus(), "polling");
});

test("public Mock page obtains read-only SSE admission without exposing a browser token", async t => {
  const { m, streams, posts } = await rig(t);
  await m.enablePublicMockEvents();
  assert.equal(posts.length, 1);
  assert.equal(posts[0].url, "/api/manager/events");
  assert.equal(posts[0].options.headers.Authorization, undefined);
  streams[0].emit(["resync"]);
  assert.equal(m.getManagerEventsStatus(), "live");
  await m.enablePublicMockEvents();
  assert.equal(streams.length, 1);
});

test("lost stream wakes REST observers, reconnect resyncs, expired or denied admission fails closed", async t => {
  const { m, streams, storage } = await rig(t);
  await m.enableManagerEvents("r".repeat(40));
  streams[0].emit(["resync"]);
  const since = m.managerEventRevision();
  const waiting = m.waitForManagerEvents(["batch"], since, 10, undefined, 30_000);
  streams[0].fail();
  await waiting;
  assert.equal(m.getManagerEventsStatus(), "polling");
  await new Promise(resolve => setTimeout(resolve, 1050));
  assert.equal(streams.length, 2);
  streams[1].emit(["resync"]);
  assert.equal(m.getManagerEventsStatus(), "live");
  assert.ok(m.managerTopicRevision("cycle") > since);
  globalThis.fetch = async () => new Response(null, { status: 401 });
  await assert.rejects(m.enableManagerEvents("x".repeat(40)), /SSE read session unavailable or denied/);
  assert.equal(m.getManagerEventsStatus(), "polling");
  assert.equal(storage.size, 0);
  assert.equal(streams[1].closed, true);
  assert.equal(streams.length, 2);
});

test("serial observer has no overlapping reads; abort releases its wait", async t => {
  const { m, streams } = await rig(t);
  await m.enableManagerEvents("r".repeat(40));
  streams[0].emit(["resync"]);
  let calls = 0, active = 0, peak = 0;
  let release;
  const first = new Promise(resolve => { release = resolve; });
  const controller = new AbortController();
  const observed = m.observeManagerEvents(["fleet"], 20, async () => {
    calls += 1; active += 1; peak = Math.max(peak, active);
    if (calls === 1) await first;
    active -= 1;
    if (calls === 2) controller.abort();
  }, controller.signal);
  for (let n = 0; n < 100; n++) streams[0].emit(["fleet"]);
  assert.equal(calls, 1);
  release();
  await observed;
  assert.equal(calls, 2);
  assert.equal(peak, 1);
  const cancel = new AbortController();
  const wait = m.waitForManagerEvents(["fleet"], m.managerEventRevision(), 10, cancel.signal);
  cancel.abort();
  await wait;
});

test("session renewal uses memory-only credential and reload reuses the cookie without a POST", async t => {
  const { m, streams, posts, storage } = await rig(t);
  t.mock.timers.enable({ apis: ["setTimeout"] });
  await m.enableManagerEvents("r".repeat(40));
  streams[0].emit(["resync"]);
  t.mock.timers.tick(12 * 60_000);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(posts.length, 2);
  assert.equal(streams.length, 2);
  assert.equal(streams[0].closed, true);
  assert.deepEqual([...storage.values()], ["1"]);
  streams[1].emit(["resync"]);
  const dispose = m.restoreManagerEvents();
  dispose();
  assert.equal(streams[1].closed, true);
  assert.deepEqual([...storage.values()], ["1"]);
  const disposeReload = m.restoreManagerEvents();
  assert.equal(streams.length, 3);
  assert.equal(posts.length, 2);
  streams[2].emit(["resync"]);
  assert.equal(m.getManagerEventsStatus(), "live");
  disposeReload();
});
