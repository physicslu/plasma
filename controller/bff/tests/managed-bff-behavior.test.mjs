import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { createRequire } from "node:module";

const ts = createRequire(new URL("../../web/package.json", import.meta.url))("typescript");

async function loadManagerBff() {
  const source = await readFile(new URL("../src/manager-bff.ts", import.meta.url), "utf8");
  const compiled = ts.transpileModule(source, {
    compilerOptions: {
      target: ts.ScriptTarget.ES2022,
      module: ts.ModuleKind.ES2022,
    },
  }).outputText;
  return await import(`data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`);
}

function withManagedEnvironment() {
  const snapshot = {
    mode: process.env.PLASMA_CONTROL_STATION_MODE,
    manager: process.env.PLASMA_MANAGER_API_URL,
    alias: process.env.PLASMA_MANAGER_PPU_ALIAS,
  };
  process.env.PLASMA_CONTROL_STATION_MODE = "managed";
  process.env.PLASMA_MANAGER_API_URL = "http://127.0.0.1:18180";
  process.env.PLASMA_MANAGER_PPU_ALIAS = "swpc-ppu";
  return () => {
    for (const [name, value] of [
      ["PLASMA_CONTROL_STATION_MODE", snapshot.mode],
      ["PLASMA_MANAGER_API_URL", snapshot.manager],
      ["PLASMA_MANAGER_PPU_ALIAS", snapshot.alias],
    ]) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
  };
}

test("managed Engineering session keeps Manager routing authoritative and sanitizes upstream HTML 404", async () => {
  const { relayManagerPpuRequest } = await loadManagerBff();
  const restoreEnvironment = withManagedEnvironment();
  const originalFetch = globalThis.fetch;
  let observedUrl = "";
  let observedInit;

  globalThis.fetch = async (input, init) => {
    observedUrl = String(input);
    observedInit = init;
    return new Response("<html><h1>404 Not Found</h1></html>", {
      status: 404,
      headers: { "Content-Type": "text/html" },
    });
  };

  try {
    const request = new Request(
      "https://control-station.example.test/api/manager/ppu/api/engineering/session",
      {
        method: "POST",
        headers: {
          Accept: "application/json",
          Authorization: "Bearer browser-token",
          "Content-Type": "application/json",
          "Idempotency-Key": "engineering-session-1",
        },
        body: "{}",
      },
    );

    const response = await relayManagerPpuRequest(request, "/api/engineering/session");
    const payload = await response.json();

    assert.equal(response.status, 404);
    assert.match(response.headers.get("Content-Type") ?? "", /^application\/json\b/);
    assert.equal(payload.ok, false);
    assert.equal(payload.error.code, "managed_upstream_non_json");
    assert.equal(payload.error.upstream_status, 404);
    assert.equal(
      observedUrl,
      "http://127.0.0.1:18180/api/ppus/swpc-ppu/gateway/api/engineering/session",
    );
    assert.equal(observedInit.method, "POST");
    assert.equal(observedInit.headers.get("Authorization"), "Bearer browser-token");
    assert.equal(observedInit.headers.get("Idempotency-Key"), "engineering-session-1");
    assert.doesNotMatch(observedUrl, /ppu-lab\.open4th\.com/);
  } finally {
    globalThis.fetch = originalFetch;
    restoreEnvironment();
  }
});

test("managed PPU binary readback remains byte-for-byte pass-through", async () => {
  const { relayManagerPpuRequest } = await loadManagerBff();
  const restoreEnvironment = withManagedEnvironment();
  const originalFetch = globalThis.fetch;
  const bytes = Uint8Array.from([0, 1, 2, 3, 254, 255]);

  globalThis.fetch = async () =>
    new Response(bytes, {
      status: 200,
      headers: {
        "Content-Type": "application/octet-stream",
        "Content-Disposition": 'attachment; filename="readback.bin"',
      },
    });

  try {
    const request = new Request(
      "https://control-station.example.test/api/manager/ppu/api/engineering/targets/fac-a/ppu-a/api/jobs/job-1/files/readback.bin",
    );
    const response = await relayManagerPpuRequest(
      request,
      "/api/engineering/targets/fac-a/ppu-a/api/jobs/job-1/files/readback.bin",
    );

    assert.equal(response.status, 200);
    assert.equal(response.headers.get("Content-Type"), "application/octet-stream");
    assert.equal(response.headers.get("Content-Disposition"), 'attachment; filename="readback.bin"');
    assert.deepEqual(new Uint8Array(await response.arrayBuffer()), bytes);
  } finally {
    globalThis.fetch = originalFetch;
    restoreEnvironment();
  }
});

test("managed PPU non-JSON success is promoted to a deterministic gateway-contract failure", async () => {
  const { relayManagerPpuRequest } = await loadManagerBff();
  const restoreEnvironment = withManagedEnvironment();
  const originalFetch = globalThis.fetch;

  globalThis.fetch = async () =>
    new Response("proxy landing page", {
      status: 200,
      headers: { "Content-Type": "text/plain" },
    });

  try {
    const response = await relayManagerPpuRequest(
      new Request("https://control-station.example.test/api/manager/ppu/api/status"),
      "/api/status",
    );
    const payload = await response.json();

    assert.equal(response.status, 502);
    assert.equal(payload.error.code, "managed_upstream_non_json");
    assert.equal(payload.error.upstream_status, 200);
  } finally {
    globalThis.fetch = originalFetch;
    restoreEnvironment();
  }
});

test("Mock fleet settings scope ignores a selected physical PPU", async () => {
  const bff = await loadManagerBff();
  const before = process.env.PLASMA_MANAGER_MOCK_SETTINGS_ALIAS;
  const fetchBefore = globalThis.fetch;
  const forwarded = [];
  try {
    process.env.PLASMA_MANAGER_MOCK_SETTINGS_ALIAS = "mock-ppu-01";
    globalThis.fetch = async url => {
      forwarded.push(String(url));
      return String(url).endsWith("/api/fleet")
        ? Response.json({ ppus: [{ alias: "physical-ppu", ppu_class: "physical" },
          { alias: "mock-ppu-01", ppu_class: "mock" }] })
        : Response.json({ ok: true, mock_runtime: {} });
    };
    const response = await bff.relayManagerPpuRequest(new Request(
      "http://127.0.0.1:10000/api/manager/ppu/api/mock/runtime?scope=mock-fleet", {
        headers: { Cookie: "plasma-manager-ppu-alias=physical-ppu" },
      }), "/api/mock/runtime");
    assert.equal(response.status, 200);
    assert.ok(forwarded.at(-1).endsWith("/api/ppus/mock-ppu-01/gateway/api/mock/runtime"));
    process.env.PLASMA_MANAGER_MOCK_SETTINGS_ALIAS = "physical-ppu";
    assert.equal((await bff.relayManagerPpuRequest(new Request(
      "http://127.0.0.1:10000/api/manager/ppu/api/mock/runtime?scope=mock-fleet"), "/api/mock/runtime")).status, 503);
  } finally {
    globalThis.fetch = fetchBefore;
    if (before === undefined) delete process.env.PLASMA_MANAGER_MOCK_SETTINGS_ALIAS;
    else process.env.PLASMA_MANAGER_MOCK_SETTINGS_ALIAS = before;
  }
});

test("Mock fleet control relays only start, stop and status from the same origin", async () => {
  const bff = await loadManagerBff();
  const fetchBefore = globalThis.fetch;
  const forwarded = [];
  const call = (action, method, headers = {}) => bff.relayManagerMockFleetRequest(new Request(
    `http://127.0.0.1:10000/api/manager/mock-fleet/${action}`,
    { method, headers, ...(method === "POST" ? { body: "{}" } : {}) }), action);
  try {
    globalThis.fetch = async (url, init) => {
      forwarded.push(`${init.method} ${new URL(url).pathname}`);
      return Response.json({ ok: true, mock_fleet: { state: "stopped" } });
    };
    assert.equal((await call("", "GET")).status, 200);
    assert.equal((await call("start", "POST", { Origin: "http://127.0.0.1:10000" })).status, 200);
    assert.equal((await call("stop", "POST")).status, 200);
    assert.equal((await call("start", "POST", { Origin: "http://evil.example" })).status, 403);
    assert.equal((await call("stop", "POST", { "Sec-Fetch-Site": "cross-site" })).status, 403);
    assert.equal((await call("start", "GET")).status, 405);
    assert.equal((await call("restart", "POST")).status, 404);
    assert.deepEqual(forwarded, ["GET /api/mock-fleet", "POST /api/mock-fleet/start", "POST /api/mock-fleet/stop"]);
  } finally {
    globalThis.fetch = fetchBefore;
  }
});

test("a named PPU is the diagnostic target even when the managed selection cookie names another", async (t) => {
  const { relayManagerPpuAliasRequest } = await loadManagerBff();
  const restoreEnvironment = withManagedEnvironment();
  const urls = [];
  t.mock.method(globalThis, "fetch", async url => {
    urls.push(String(url));
    return Response.json({ ok: true });
  });
  try {
    for (const name of ["loopback", "openocd-control-plane"]) {
      const request = new Request(`http://localhost/api/manager/registry/ppu-b/diagnostics/${name}`, {
        method: "POST", headers: { Cookie: "plasma-manager-ppu-alias=swpc-ppu" }, body: "{}",
      });
      assert.equal((await relayManagerPpuAliasRequest(request, "ppu-b", `/api/engineering/diagnostics/${name}`)).status, 200);
      assert.match(urls.pop(), new RegExp(`/api/ppus/ppu-b/gateway/api/engineering/diagnostics/${name}$`));
      assert.equal(urls.length, 0);
    }
  } finally {
    restoreEnvironment();
  }
});

test("managed relay forwards bounded request bytes and stops over-limit streams", async (t) => {
  const { relayManagerPpuAliasRequest } = await loadManagerBff();
  const restoreEnvironment = withManagedEnvironment();
  const limit = 29 * 1024 * 1024;
  const chunk = new Uint8Array(1024 * 1024).fill(0x61);
  const forwarded = [];
  t.mock.method(globalThis, "fetch", async (_url, init) => {
    forwarded.push(init.body);
    return Response.json({ ok: true });
  });
  const send = (size, announced) => {
    let remaining = size;
    let cancelled = false;
    const body = new ReadableStream({
      pull(controller) {
        if (remaining === 0) {
          controller.close();
          return;
        }
        const next = chunk.subarray(0, Math.min(remaining, chunk.byteLength));
        remaining -= next.byteLength;
        controller.enqueue(next);
      },
      cancel() { cancelled = true; },
    });
    const headers = { "Content-Type": "application/json" };
    if (announced !== undefined) headers["Content-Length"] = String(announced);
    const request = new Request("http://localhost/relay", { method: "POST", headers, body, duplex: "half" });
    return {
      result: relayManagerPpuAliasRequest(request, "swpc-ppu", "/api/jobs"),
      cancelled: () => cancelled,
    };
  };
  try {
    const payload = '{"bundle_base64":"UEsDBA=="}';
    const normal = new Request("http://localhost/relay", { method: "POST", body: payload });
    assert.equal((await relayManagerPpuAliasRequest(normal, "swpc-ppu", "/api/jobs")).status, 200);
    assert.equal(new TextDecoder().decode(forwarded.shift()), payload);

    assert.equal((await send(limit).result).status, 200);
    assert.equal(forwarded.shift().byteLength, limit);
    for (const [size, announced] of [[limit + 2, undefined], [1, limit + 1]]) {
      const { result, cancelled } = send(size, announced);
      const response = await result;
      assert.equal(response.status, 413);
      assert.equal((await response.json()).error.code, "managed_request_too_large");
      assert.equal(cancelled(), true);
      assert.deepEqual(forwarded, []);
    }
  } finally {
    restoreEnvironment();
  }
});
