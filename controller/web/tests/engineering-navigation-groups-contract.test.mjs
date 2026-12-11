import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const pagePath = new URL("../app/engineering/page.tsx", import.meta.url);
const stylePath = new URL("../app/engineering/engineering-nav-groups.css", import.meta.url);
const mockStylePath = new URL("../app/engineering/mock-runtime-settings.css", import.meta.url);

async function source(url) {
  return readFile(url, "utf8");
}

test("Engineering navigation groups workflow, troubleshooting, advanced, and System Configuration responsibilities without changing section identity", async () => {
  const [page, css, mockCss] = await Promise.all([source(pagePath), source(stylePath), source(mockStylePath)]);

  assert.doesNotMatch(page, /MockRuntimeSettingsPanel|settingsSection|mockLabel|data-settings-group="simulation"/);
  assert.match(page, /<GatewaySettingsPanel \/>/);
  assert.match(page, /overview: \{ "zh-TW": "主要工作", "en-US": "WORKFLOW" \}/);
  assert.match(page, /diagnostics: \{ "zh-TW": "疑難排解", "en-US": "TROUBLESHOOTING" \}/);
  assert.match(page, /tools: \{ "zh-TW": "進階設定", "en-US": "ADVANCED" \}/);
  assert.match(page, /communication: \{ "zh-TW": "通訊政策", "en-US": "COMMUNICATION POLICY" \}/);
  assert.match(page, /\["overview", "engineering\.overview", "⌂"\][\s\S]*\["ppu-sites", "engineering\.ppuSites", "▤"\][\s\S]*\["programming", "engineering\.programming", "▶"\][\s\S]*\["diagnostics", "engineering\.diagnostics", "∿"\][\s\S]*\["logs", "engineering\.logs", "▧"\][\s\S]*\["tools", "engineering\.tools", "⌘"\][\s\S]*\["settings", "engineering\.settings", "⚙"\]/);
  assert.match(page, /System Configuration/);
  assert.match(page, /className="engineeringNavGroupLabel"/);
  assert.match(page, /className="engineeringNavSubgroupLabel"/);
  assert.match(css, /\.engineeringPage\.sidebarCollapsed \.engineeringNavGroupLabel,[\s\S]*\.engineeringPage\.sidebarCollapsed \.engineeringNavSubgroupLabel[\s\S]*display:\s*none/);
  assert.match(mockCss, /\.mockOperationTable tbody th,[\s\S]*\.mockAppliedTable tbody th[\s\S]*font-size:\s*16px/);

  for (const forbidden of [
    "createServerBatch",
    "cancelServerBatch",
    "fetch(",
    "sessionStorage",
    "localStorage",
  ]) {
    assert.equal(css.includes(forbidden), false, `navigation grouping stylesheet must remain presentation-only: ${forbidden}`);
  }
});
