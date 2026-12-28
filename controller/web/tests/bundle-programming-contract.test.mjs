import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const root = new URL("../", import.meta.url);
const read = path => readFile(new URL(path, root), "utf8");

test("BFF allowlists only the PPU-scoped run status / acknowledge routes; no single plan or run", async () => {
  const bff = await read("../../controller/bff/src/bootstrap-bff.ts");
  // U2: the single plan + run retired; every Job is a Manager Batch attempt.
  assert.doesNotMatch(bff, /\/\^programming\\\/plans\$\//);
  assert.doesNotMatch(bff, /\/\^programming\\\/runs\$\//);
  assert.match(bff, /`\^programming\/runs\/\$\{RUN_ID\}\/acknowledge\$`/);
  assert.match(bff, /`\^programming\/runs\/\$\{RUN_ID\}\$`/);
  assert.match(bff, /\/\^programming\\\/routes\$\//);
  assert.match(bff, /const RUN_ID = "\[0-9a-f\]\{32\}"/);
  // Programming POSTs ride the existing maintenance capability boundary.
  assert.match(bff, /normalizedAction !== "enrollment" && !hasMaintenanceCapability\(request, normalizedAlias\)/);
  assert.doesNotMatch(bff, /programming\/(retry|resubmit)/);
});

test("Browser never builds/signs a Bundle or talks to the PPU directly", async () => {
  const api = await read("app/engineering/bundle-programming-api.ts");
  const ui = await read("app/engineering/managed-programming-workspace.tsx");
  for (const source of [api, ui]) {
    // The workspace names the accepted ".zip" file type; it must not build one.
    assert.doesNotMatch(source, /manifest\.json|jszip|zipSync|owner_authorization|authorization:/i);
    assert.doesNotMatch(source, /\/api\/manager\/ppu\/api\/jobs|:18080|:18081|\/v1\//);
  }
  assert.doesNotMatch(api, /zip/i);
  assert.match(api, /\/api\/manager\/registry\/\$\{encodeURIComponent\(alias\)\}\/bootstrap\/programming/);
  assert.doesNotMatch(api, /\/plans`|PROGRAMMING_CONFIRM_TOKEN|function (planProgramming|startProgramming)\(/);
});

test("Programming has one EMode entry; it starts at most one Manager Batch and never auto-resubmits", async () => {
  const ui = await read("app/engineering/managed-programming-workspace.tsx");
  assert.match(ui, /if \(startLock\.current \|\| /);
  assert.equal((ui.match(/runManagedBatch\(/g) ?? []).length, 1);
  assert.equal((ui.match(/runManagedRead\(/g) ?? []).length, 1);
  assert.doesNotMatch(ui, /planProgramming|startProgramming\(/);
  const view = await read("app/operator-ui/programming-run-view.tsx");
  assert.match(view, /Nothing was resubmitted/);
  assert.match(ui, /Nothing was resubmitted/);
  assert.match(ui, /Acknowledge reconciliation/);
  // Catalog Level is a display filter only for programming.
  assert.match(ui, /const PICKER_LEVELS: Array<1 \| 2 \| 3> = \[1, 2, 3\]/);
  // PPU -> Platform manages the device; it has no programming entry of its own.
  for (const path of ["app/engineering/ppu-runtime-deployment-page.tsx", "app/engineering/ppu-runtime-deployment.tsx"]) {
    assert.doesNotMatch(await read(path), /BundleProgramming|runManagedBatch|runManagedRead/);
  }
});
