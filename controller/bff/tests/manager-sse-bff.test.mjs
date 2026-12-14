import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import test from "node:test";
import { createRequire } from "node:module";

const ts = createRequire(new URL("../../web/package.json", import.meta.url))("typescript");

async function loadBff() {
  const source = await readFile(new URL("../src/manager-bff.ts", import.meta.url), "utf8");
  const compiled = ts.transpileModule(source, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
  }).outputText;
  return import("data:text/javascript;base64," + Buffer.from(compiled).toString("base64"));
}

test("SSE session is read-only; real TCP relay streams and cancels", { timeout: 15000 }, async () => {
  const { issueManagerEventsSession, relayManagerEvents } = await loadBff();
  const env = ["PLASMA_CONTROL_STATION_MODE", "PLASMA_MANAGER_API_URL",
    "PLASMA_MANAGER_SSE_SERVICE_TOKEN", "PLASMA_CONTROLLER_SSE_READ_TOKEN",
    "PLASMA_CONTROL_STATION_PUBLIC_ORIGIN"];
  const saved = Object.fromEntries(env.map(key => [key, process.env[key]]));
  const origin = "http://127.0.0.1:18190";
  const url = origin + "/api/manager/events";
  let closeObserved;
  const closed = new Promise(resolve => { closeObserved = resolve; });
  let upstreamAuth, upstreamPath, redirect = false;
  const server = createServer((req, res) => {
    upstreamAuth = req.headers.authorization;
    upstreamPath = req.url;
    if (redirect) {
      res.writeHead(302, { Location: "/api/events/redirected" });
      res.end();
      return;
    }
    res.on("close", closeObserved);
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.write("event: invalidate\ndata: {\"v\":1,\"topics\":[\"resync\"]}\n\n");
    // Intentionally never finish: buffering the response would hang.
  });
  try {
    await new Promise((resolve, reject) => {
      server.once("error", reject);
      server.listen(0, "127.0.0.1", resolve);
    });
    process.env.PLASMA_CONTROL_STATION_MODE = "managed";
    process.env.PLASMA_MANAGER_API_URL = "http://127.0.0.1:" + server.address().port;
    delete process.env.PLASMA_CONTROL_STATION_PUBLIC_ORIGIN;
    delete process.env.PLASMA_CONTROLLER_SSE_READ_TOKEN;
    delete process.env.PLASMA_MANAGER_SSE_SERVICE_TOKEN;
    assert.equal((await relayManagerEvents(new Request(url))).status, 503);
    process.env.PLASMA_CONTROLLER_SSE_READ_TOKEN = "r".repeat(40);
    process.env.PLASMA_MANAGER_SSE_SERVICE_TOKEN = "s".repeat(40);
    assert.equal((await relayManagerEvents(new Request(url))).status, 401);
    assert.equal(issueManagerEventsSession(new Request(url, {
      method: "POST", headers: { Origin: "https://foreign.invalid", Authorization: "Bearer " + "r".repeat(40) },
    })).status, 403);
    assert.equal(issueManagerEventsSession(new Request(url, {
      method: "POST", headers: { Origin: origin, Authorization: "Bearer wrong" },
    })).status, 401);
    assert.equal(issueManagerEventsSession(new Request(url, {
      method: "POST", headers: { Origin: origin },
    })).status, 401);
    const session = issueManagerEventsSession(new Request(url, {
      method: "POST", headers: { Origin: origin, Authorization: "Bearer " + "r".repeat(40) },
    }));
    assert.equal(session.status, 204);
    const setCookie = session.headers.get("Set-Cookie");
    assert.match(setCookie, /Path=\/api\/manager\/events;.*HttpOnly; SameSite=Strict/);
    assert.doesNotMatch(setCookie, /plasma-manager-maintenance/);
    const cookie = setCookie.split(";")[0];
    assert.equal((await relayManagerEvents(new Request(url, {
      headers: { Cookie: cookie, "Sec-Fetch-Site": "cross-site" },
    }))).status, 403);
    assert.equal((await relayManagerEvents(new Request(url, {
      headers: { Cookie: cookie + "tamper" },
    }))).status, 401);
    const response = await relayManagerEvents(new Request(url, { headers: { Cookie: cookie } }));
    assert.equal(response.status, 200);
    assert.match(response.headers.get("Content-Type"), /^text\/event-stream/);
    assert.equal(upstreamAuth, "Bearer " + "s".repeat(40));
    assert.equal(upstreamPath, "/api/events");
    const reader = response.body.getReader();
    const chunk = await reader.read();
    assert.match(new TextDecoder().decode(chunk.value), /event: invalidate/);
    await reader.cancel();
    let timeout;
    try {
      await Promise.race([closed, new Promise((_, reject) => {
        timeout = setTimeout(() => reject(new Error("upstream not closed")), 5000);
      })]);
    } finally { clearTimeout(timeout); }
    redirect = true;
    assert.equal((await relayManagerEvents(new Request(url, { headers: { Cookie: cookie } }))).status, 502);
    assert.equal(upstreamPath, "/api/events");
  } finally {
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
    for (const key of env) {
      if (saved[key] === undefined) delete process.env[key];
      else process.env[key] = saved[key];
    }
  }
});
