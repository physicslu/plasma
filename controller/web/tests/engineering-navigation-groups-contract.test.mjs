import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const pagePath = new URL("../app/engineering/page.tsx", import.meta.url);
const stylePath = new URL("../app/engineering/engineering-nav-groups.css", import.meta.url);
const sessionPath = new URL("../app/workspace-session.tsx", import.meta.url);
const mockStylePath = new URL("../app/engineering/mock-runtime-settings.css", import.meta.url);

async function source(url) {
  return readFile(url, "utf8");
}

test("Engineering navigation offers Programming, History, PPU and Diagnostics only and opens on Programming", async () => {
  const [page, css, mockCss, session] = await Promise.all([source(pagePath), source(stylePath), source(mockStylePath), source(sessionPath)]);

  assert.doesNotMatch(page, /MockRuntimeSettingsPanel|settingsSection|mockLabel|data-settings-group="simulation"/);
  assert.match(page, /programming: \{ "zh-TW": "主要工作", "en-US": "WORKFLOW" \}/);
  assert.match(page, /diagnostics: \{ "zh-TW": "疑難排解", "en-US": "TROUBLESHOOTING" \}/);
  // Four areas with a working function; no placeholder page and no dead setting.
  assert.deepEqual([...page.matchAll(/^  \["([a-z-]+)", "engineering\./gm)].map(match => match[1]), ["programming", "history", "ppu-sites", "diagnostics"]);
  assert.doesNotMatch(page, /engineeringPlaceholder|comingSoon|GatewaySettingsPanel|System Configuration/);
  assert.match(session, /useState<EngineeringSection>\("programming"\)/);
  assert.match(page, /className="engineeringNavGroupLabel"/);
  assert.match(css, /\.engineeringPage\.sidebarCollapsed \.engineeringNavGroupLabel[\s\S]*display:\s*none/);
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
