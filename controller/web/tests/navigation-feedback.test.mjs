import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

const source = path => readFile(new URL(path, import.meta.url), "utf8");

test("a Batch locks every way out of its Product Mode, also the manual reload", async () => {
  const { outputText } = ts.transpileModule(await source("../app/product-mode.ts"), {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  });
  const { modeSwitchLocked } = await import(
    `data:text/javascript;base64,${Buffer.from(outputText).toString("base64")}`);
  for (const [from, to, count, locked] of [
    ["/fleet", "/engineering", 1, true], ["/fleet", "/demo", 1, true],
    ["/engineering", "/fleet?x=1", 2, true], ["/fleet", "/fleet/mock?x=1#y", 1, false],
    ["/fleet", "/engineering", 0, false], ["/devices", "/fleet", 1, false],
  ]) assert.equal(modeSwitchLocked(from, to, count), locked, `${from} -> ${to}`);
});

test("the feedback only watches: no request, no abort and no automatic reload", async () => {
  const feedback = await source("../app/navigation-feedback.tsx");
  assert.doesNotMatch(feedback, /fetch\(|AbortController|\.abort\(|location\.reload/);
  assert.equal(feedback.match(/location\.assign\(/g)?.length, 1);
  assert.match(feedback, /onClick=\{openAgain\}/);
  assert.match(feedback, /SHOW_AFTER_MS = 150;/);
  assert.match(feedback, /STILL_WAITING_AFTER_MS = 10_000;/);
});
