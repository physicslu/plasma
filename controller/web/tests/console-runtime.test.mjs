import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { connect } from "node:net";
import test from "node:test";
import { fileURLToPath } from "node:url";

const cwd = fileURLToPath(new URL("..", import.meta.url));
const listen = server => new Promise(done => server.listen(0, "127.0.0.1", () => done(server.address().port)));

/** Send exact bytes; fetch() would tidy the header variants. */
function raw(port, head, host = `127.0.0.1:${port}`, body = "") {
  return new Promise(done => {
    let answer = "";
    const socket = connect(port, "127.0.0.1", () => socket.write(`${head}\r\nHost: ${host}\r\nConnection: close\r\n\r\n${body}`));
    socket.on("data", data => { answer += data; });
    socket.on("error", () => {});
    socket.on("close", () => done(answer));
  });
}

/** One Console in front of a Manager that records what reaches it. */
async function start(t, args, extra = {}) {
  const seen = [];
  const manager = createServer((request, response) => {
    seen.push(request.url);
    response.setHeader("Content-Type", "application/json").end("{}");
  });
  const managerPort = await listen(manager);
  const probe = createServer();
  const port = await listen(probe);
  await new Promise(done => probe.close(done));
  const server = spawn(process.execPath, args(port), {
    cwd, stdio: "ignore",
    env: { ...process.env, HOST: "127.0.0.1", PORT: String(port), PLASMA_FLEET_UI_ENABLED: "1", PLASMA_CONTROL_STATION_MODE: "managed", PLASMA_MANAGER_API_URL: `http://127.0.0.1:${managerPort}`, ...extra },
  });
  t.after(() => { server.kill("SIGKILL"); manager.closeAllConnections(); manager.close(); });
  let answer = "";
  while (!answer) {
    assert.equal(server.exitCode, null, "server ended");
    answer = await raw(port, "GET /api/fleet HTTP/1.1");
    if (!answer) await new Promise(done => setTimeout(done, 200));
  }
  assert.deepEqual(seen, ["/api/fleet"]);
  seen.length = 0;
  return { seen, port, managerPort };
}

for (const [name, command] of [
  ["development", port => ["node_modules/vite/bin/vite.js", "--host", "127.0.0.1", "--port", String(port), "--strictPort"]],
  ["product", () => ["dist/standalone/server.js"]],
]) {
  test(`${name} server: settings reach the BFF, a client cannot rewrite a request to the Manager`, { timeout: 120_000 }, async t => {
    const { seen, port, managerPort } = await start(t, command);

    // With a proxy.ts, the development server of vinext obeys this header.
    const context = JSON.stringify({ r: `http://127.0.0.1:${managerPort}/api/registry` });
    for (const path of ["/nothing", "/demo", "/api/machine/fleet"]) {
      for (const method of ["GET", "POST"]) {
        for (const header of [`x-vinext-mw-ctx: ${context}`, `X-VINEXT-MW-CTX:\t${context}`, `x-vinext-mw-ctx: {}\r\nx-vinext-mw-ctx: ${context}`, `rsc: 1\r\nx-vinext-mw-ctx: ${context}`]) {
          assert.match(await raw(port, `${method} ${path} HTTP/1.1\r\n${header}\r\nContent-Length: 0`), /^HTTP\/1\.1 \d{3}/);
        }
      }
    }
    assert.deepEqual(seen, []);
  });
}

test("product server: no encoded path leads from the machine API to an Owner route, whatever the TLS front passes on", { timeout: 120_000 }, async t => {
  const token = `Authorization: Bearer plasma_mc_cell-1.${"A".repeat(43)}`;
  const { seen, port } = await start(t, () => ["dist/standalone/server.js"], { PLASMA_MACHINE_API_ORIGIN: "https://machine.example.test" });
  const status = async (head, host, body) => Number(/^HTTP\/1\.1 (\d{3})/.exec(await raw(port, head, host, body))?.[1]);
  const up = ["..", "%2e%2e", "%252e%252e", "%25252e%25252e", ".%252e", "%252E."];
  const owner = ["manager/registry", "manager/programming/work-orders", "manager/programming/history"];
  const paths = ["", "programming/work-orders/", "programming/work-orders/WO-1/"].flatMap(at => up.flatMap(dots => ["/", "%2f", "%252f", "%5c", "%255c"].flatMap(slash =>
    owner.map(route => `/api/machine/${at}${(dots + slash).repeat(1 + at.split("/").length - 1)}${route}`))));
  // The host name is kept, or replaced as some fronts do by default.
  for (const host of ["machine.example.test", `127.0.0.1:${port}`, "console"]) {
    const bad = [];
    for (let at = 0; at < paths.length; at += 30) {
      await Promise.all(paths.slice(at, at + 30).flatMap(path => ["", `\r\n${token}`].map(async credential => {
        const code = await status(`GET ${path} HTTP/1.1\r\nX-Forwarded-Proto: https${credential}`, host);
        if (![400, 401, 403, 404].includes(code)) bad.push([path, code]);
      })));
    }
    assert.deepEqual([bad, seen], [[], []], host);
  }
  // The exact routes work, also for an ID that looks like a file; the local Console is unchanged.
  const front = `X-Forwarded-Proto: https\r\n${token}`;
  for (const id of ["WO-1", "WO-1.rsc", "WO.css", "WO-1.json", "close"]) {
    assert.equal(await status(`GET /api/machine/programming/work-orders/${id} HTTP/1.1\r\n${front}`, "machine.example.test"), 200);
    assert.equal(await status(`GET /api/machine/programming/work-orders/${id} HTTP/1.1\r\nX-Forwarded-Proto: https`, "machine.example.test"), 401);
    assert.equal(await status(`PUT /api/machine/programming/work-orders/${id} HTTP/1.1\r\n${front}\r\nContent-Length: 0`, "machine.example.test"), 405);
  }
  // A Handler reports its events here; only the Owner states that a held Site is empty.
  for (const [action, code] of [["handler-events", 200], ["site-cleared", 404]]) {
    assert.equal(await status(`POST /api/machine/programming/work-orders/WO-1/${action} HTTP/1.1\r\n${front}\r\nContent-Length: 2`, "machine.example.test", "{}"), code);
  }
  assert.equal(await status("GET /api/manager/programming/profiles HTTP/1.1"), 200);
  assert.deepEqual(seen, [...["WO-1", "WO-1.rsc", "WO.css", "WO-1.json", "close", "WO-1/handler-events"].map(id => `/api/programming/work-orders/${id}`), "/api/programming/profiles"]);
});
