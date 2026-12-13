import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

test("Render build uses the canonical standalone Control Station runtime", async () => {
  const build = await readFile(new URL("../tools/render-build.sh", import.meta.url), "utf8");

  assert.match(build, /npm run build:product/);
  assert.match(build, /dist\/standalone\/server\.js/);
  assert.doesNotMatch(build, /npm run build:render/);
  assert.doesNotMatch(build, /dist-render/);
});

test("public Render demo composes Console BFF -> Manager -> loopback Mock PPU Gateway", async () => {
  const start = await readFile(new URL("../tools/render-start.sh", import.meta.url), "utf8");

  assert.match(start, /python -m plasma_server\.mock_ppu serve/);
  assert.match(start, /PLASMA_RENDER_MOCK_HOST:-127\.0\.80\.1/);
  assert.match(start, /"ppus": \[\]/);
  assert.match(start, /PLASMA_PUBLIC_MOCK_DEMO="1"/);
  assert.match(start, /python -m plasma_manager\.asgi/);
  assert.match(start, /PLASMA_CONTROL_STATION_MODE="managed"/);
  assert.match(start, /PLASMA_MANAGER_API_URL="http:\/\/127\.0\.0\.1:/);
  assert.match(start, /PLASMA_MANAGER_PPU_ALIAS="\$\{ppu_alias\}"/);
  assert.match(start, /HOST="0\.0\.0\.0"/);
  assert.match(start, /node "\$\{console_root\}\/server\.js"/);
  assert.doesNotMatch(start, /--static-root/);
  assert.doesNotMatch(start, /dist-render/);
});

test("Render PR checks candidate sources without probing the deployed service", async () => {
  const workflow = await readFile(new URL("../../.github/workflows/render-public-smoke.yml", import.meta.url), "utf8");
  const [source, service] = workflow.split("\n  public-smoke:\n");
  assert.match(source, /\n  pull_request:\n/);
  assert.match(source, /\n  workflow_dispatch:\n/);
  assert.match(source, /\n  source-contract:\n/);
  assert.match(source, /bash -n demo\/tools\/render-start\.sh/);
  assert.match(source, /python -m py_compile scripts\/tests\/test-render-public-smoke\.py/);
  assert.doesNotMatch(source, /onrender\.com|--origin|--expected-commit/);
  assert.match(service, /^    if: github\.event_name == 'workflow_dispatch'\n/);
  assert.match(service, /needs: source-contract/);
  assert.match(service, /EXPECTED_COMMIT: \$\{\{ inputs\.expected_commit \|\| github\.sha \}\}/);
  assert.match(service, /--expected-commit "\$\{EXPECTED_COMMIT\}"/);
  assert.match(service, /upload-artifact@v4/);
  assert.doesNotMatch(service, /continue-on-error|\|\| true/);
});
