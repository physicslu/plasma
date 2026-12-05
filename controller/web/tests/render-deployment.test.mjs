import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

test("deployment identity is explicit opt-in metadata on the product BFF", async () => {
  const route = await readFile(new URL("../app/deployment.json/route.ts", import.meta.url), "utf8");

  assert.match(route, /PLASMA_DEPLOYMENT_IDENTITY_ENABLED/);
  assert.match(route, /PLASMA_DEPLOYMENT_IDENTITY_SERVICE/);
  assert.match(route, /RENDER_GIT_COMMIT/);
  assert.match(route, /RENDER_GIT_BRANCH/);
  assert.match(route, /Cache-Control.*no-store/s);
  assert.match(route, /status: 404/);
});
