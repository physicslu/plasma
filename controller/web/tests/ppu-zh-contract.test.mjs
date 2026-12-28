import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

// The PPU page is written in English and `t()` looks the text up. A text without
// a Chinese entry would silently stay English, so every one of them is checked.

const app = new URL("../app/", import.meta.url);
const read = name => readFile(new URL(name, app), "utf8");
const FILES = ["ppu-page.tsx", "ppu-runtime-deployment.tsx", "ppu-site-desired-configuration.tsx",
  "ppu-site-desired-configuration-core.tsx", "ppu-runtime-activation.tsx", "ppu-ui-state.ts"];
const SHOWN_LATER = new Set(["label", "reason", "detail"]); // properties of the state rules
const RENDERED_LATER = new Set(["setNotice", "setError", "setStatusError", "setRegistryError", "setFleetError"]);
// Identities and codes that are the same in both languages.
const SAME = new Set(["PPU ID", "Runtime", "Plasma Gateway", ""]);

function texts(name, source) {
  const found = new Set();
  const collect = node => {
    if (ts.isStringLiteral(node)) found.add(node.text);
    // `a === "x" ? "Text" : "Other"`: only the results are shown.
    else if (ts.isConditionalExpression(node)) { collect(node.whenTrue); collect(node.whenFalse); }
    else if (ts.isBinaryExpression(node)) { collect(node.left); collect(node.right); }
    else if (ts.isParenthesizedExpression(node)) collect(node.expression);
  };
  const visit = node => {
    if (ts.isCallExpression(node) && ts.isIdentifier(node.expression)
      && (node.expression.text === "t" || RENDERED_LATER.has(node.expression.text)) && node.arguments.length) collect(node.arguments[0]);
    // Table headings: `["A", "B"].map(name => … t(name))`.
    if (ts.isPropertyAccessExpression(node) && node.name.text === "map" && ts.isArrayLiteralExpression(node.expression)) node.expression.elements.forEach(collect);
    if (ts.isPropertyAssignment(node) && SHOWN_LATER.has(node.name.getText())) collect(node.initializer);
    if (ts.isVariableDeclaration(node) && node.name.getText() === "badgeLabel") collect(node.initializer);
    if (ts.isReturnStatement(node) && node.expression && ["overallLabel", "reconciliationLabel", "platformReleaseIdentity", "observationDetail", "blockReason", "writeBlockReason"]
      .some(owner => { for (let up = node.parent; up; up = up.parent) if (up.name?.getText() === owner) return true; return false; })) collect(node.expression);
    ts.forEachChild(node, visit);
  };
  visit(ts.createSourceFile(name, source, ts.ScriptTarget.ES2022, true, name.endsWith("x") ? ts.ScriptKind.TSX : ts.ScriptKind.TS));
  return found;
}

const { ppuZh } = await import("data:text/javascript;base64," + Buffer.from(ts.transpileModule(await read("engineering/ppu-zh.ts"),
  { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 } }).outputText).toString("base64"));

test("every text of the PPU page has a Chinese entry with the same placeholders", async () => {
  const used = new Set();
  for (const file of FILES) for (const text of texts(file, await read(`engineering/${file}`))) used.add(text);
  // States that the PPU reports; stateLabel() only replaces the underscores.
  for (const state of ["runtime active", "runtime absent", "bootstrap ready", "queued", "running", "admitted", "succeeded", "failed", "recovery required"]) used.add(state);
  assert.ok(used.size > 150, `only ${used.size} texts found`);
  assert.deepEqual([...used].filter(text => !SAME.has(text) && !(text in ppuZh)), []);
  assert.deepEqual(Object.keys(ppuZh).filter(text => !used.has(text)), [], "entries without a text");
  const placeholders = text => (text.match(/\{\w+\}/g) ?? []).sort();
  for (const [text, chinese] of Object.entries(ppuZh)) assert.deepEqual(placeholders(chinese), placeholders(text), text);
});

test("the PPU page shows no text outside the catalog", async () => {
  const allowed = /^(EMODE|PPU|MOCK PPU|PPU ID|Site|Sites|SITE|Runtime|Bootstrap|\(plasma-z2-ps-kit-\*\.tar\.gz\))$/;
  for (const file of FILES.filter(name => name.endsWith("x"))) {
    const source = ts.createSourceFile(file, await read(`engineering/${file}`), ts.ScriptTarget.ES2022, true, ts.ScriptKind.TSX);
    const visit = node => {
      const text = ts.isJsxText(node) ? node.text.trim() : "";
      if (/[A-Za-z]{2}/.test(text)) assert.match(text, allowed, `${file}: ${text}`);
      ts.forEachChild(node, visit);
    };
    visit(source);
  }
});
