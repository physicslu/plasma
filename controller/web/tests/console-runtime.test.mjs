import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { connect } from "node:net";
import test from "node:test";
import { fileURLToPath } from "node:url";

const cwd = fileURLToPath(new URL("..", import.meta.url));
const listen = server => new Promise(done => server.listen(0, "127.0.0.1", () => done(server.address().port)));

/** Send exact bytes; fetch() would tidy the header variants. */
function raw(port, head) {
  return new Promise(done => {
    let answer = "";
    const socket = connect(port, "127.0.0.1", () => socket.write(`${head}\r\nHost: 127.0.0.1:${port}\r\nConnection: close\r\n\r\n`));
    socket.on("data", data => { answer += data; });
    socket.on("error", () => {});
    socket.on("close", () => done(answer));
  });
}

for (const [name, command] of [
  ["development", port => ["node_modules/vite/bin/vite.js", "--host", "127.0.0.1", "--port", String(port), "--strictPort"]],
  ["product", () => ["dist/standalone/server.js"]],
]) {
  test(`${name} server: settings reach the BFF, a client cannot rewrite a request to the Manager`, { timeout: 120_000 }, async t => {
    const seen = [];
    const manager = createServer((request, response) => { seen.push(request.url); response.end("{}"); });
    const managerPort = await listen(manager);
    const probe = createServer();
    const port = await listen(probe);
    await new Promise(done => probe.close(done));
    const server = spawn(process.execPath, command(port), {
      cwd, stdio: "ignore",
      env: { ...process.env, HOST: "127.0.0.1", PORT: String(port), PLASMA_FLEET_UI_ENABLED: "1", PLASMA_CONTROL_STATION_MODE: "managed", PLASMA_MANAGER_API_URL: `http://127.0.0.1:${managerPort}` },
    });
    t.after(() => { server.kill("SIGKILL"); manager.closeAllConnections(); manager.close(); });
    let answer = "";
    while (!answer) {
      assert.equal(server.exitCode, null, "server ended");
      answer = await raw(port, "GET /api/fleet HTTP/1.1");
      if (!answer) await new Promise(done => setTimeout(done, 200));
    }
    assert.deepEqual(seen, ["/api/fleet"]);

    // With a proxy.ts, the development server of vinext obeys this header.
    const context = JSON.stringify({ r: `http://127.0.0.1:${managerPort}/api/registry` });
    seen.length = 0;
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
