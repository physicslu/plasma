import assert from "node:assert/strict";
import fs from "node:fs/promises";
import test from "node:test";

async function source(path) {
  return fs.readFile(new URL(path, import.meta.url), "utf8");
}

test("PMode and EMode adapt domain logs into one OperatorLogPanel primitive", async () => {
  const [shared, production, engineering] = await Promise.all([
    source("../app/operator-ui/operator-log-panel.tsx"),
    source("../app/fleet/production-log-panel.tsx"),
    source("../app/engineering/engineering-log-panel.tsx"),
  ]);

  assert.match(shared, /export function OperatorLogPanel/);
  assert.match(shared, /import \{ OperatorPanelHeader \} from "\.\/operator-panel"/);
  assert.match(shared, /<OperatorPanelHeader number=\{number\} title=\{title\} actions=\{actions\} \/>/);
  assert.match(shared, /className={`logCard operatorLogCard/);
  assert.match(shared, /className="operatorLogFilters"/);
  assert.match(shared, /import "\.\/operator-log-panel\.css"/);
  assert.match(shared, /filterItemAriaLabelPrefix/);
  assert.match(shared, /aria-label={`\$\{filterItemAriaLabelPrefix\} \$\{category\}`}/);
  assert.doesNotMatch(shared, /operatorLogHead|operatorLogTitle/);

  for (const adapter of [production, engineering]) {
    assert.match(adapter, /OperatorLogPanel/);
    assert.match(adapter, /OperatorLogEntry/);
    assert.doesNotMatch(adapter, /engineeringLogHead|engineeringLogFilters|engineeringLogTitle|engineeringLogActions/);
  }
  assert.match(production, /filterItemAriaLabelPrefix="Production log filter"/);
  assert.match(engineering, /filterItemAriaLabelPrefix="Engineering log filter"/);
  assert.doesNotMatch(production, /\.\.\/engineering\/engineering-log-panel/);
});

test("OperatorPanelHeader owns log title presentation while OperatorLogPanel owns log body presentation", async () => {
  const [sharedCss, panelCss] = await Promise.all([
    source("../app/operator-ui/operator-log-panel.css"),
    source("../app/operator-ui/operator-panel.css"),
  ]);

  for (const contract of [
    ".operatorLogCard {",
    "font-family: var(--font-sans), Arial, sans-serif;",
    ".operatorLogActions {",
    ".operatorLogFilters {",
    ".operatorLogCard pre {",
    'span[data-category="USR"]',
    'span[data-level="warn"]',
    'span[data-level="error"]',
    "@media (max-width: 760px)",
  ]) {
    assert.ok(sharedCss.includes(contract), `missing shared Operator Log contract: ${contract}`);
  }

  assert.doesNotMatch(sharedCss, /\.operatorLogHead|\.operatorLogTitle/);
  assert.match(panelCss, /\.operatorPanelHeader/);
  assert.match(panelCss, /\.operatorPanelTitle > span,[\s\S]*\.operatorPanelTitle > strong/);
});

test("mode-local Operator Log styles are placement-only and legacy style sheets are retired", async () => {
  const [productionPlacement, engineeringPlacement, engineeringPage] = await Promise.all([
    source("../app/fleet/production-log-placement.css"),
    source("../app/engineering/engineering-log-placement.css"),
    source("../app/engineering/page.tsx"),
  ]);

  for (const css of [productionPlacement, engineeringPlacement]) {
    assert.match(css, /margin-top:/);
    assert.doesNotMatch(css, /operatorPanelHeader|operatorPanelTitle|operatorLog(?:Head|Title|Actions|Filters)|operatorLogCard\s+pre|data-level|data-category/);
  }

  assert.doesNotMatch(engineeringPage, /engineering-log\.css/);
  await assert.rejects(fs.access(new URL("../app/engineering/engineering-log.css", import.meta.url)));
  await assert.rejects(fs.access(new URL("../app/fleet/production-log.css", import.meta.url)));
});

test("EMode and PMode share the Controller production log; the user cannot delete a log file", async () => {
  const [shared, production, engineering, hook, api, files, factory, workspace] = await Promise.all([
    source("../app/operator-ui/operator-log-panel.tsx"),
    source("../app/fleet/production-log-panel.tsx"),
    source("../app/engineering/engineering-log-panel.tsx"),
    source("../app/operator-ui/use-production-log.ts"),
    source("../app/operator-ui/production-log-api.ts"),
    source("../app/operator-ui/production-log-files.tsx"),
    source("../app/fleet/factory-console-v2.tsx"),
    source("../app/engineering/managed-programming-workspace.tsx"),
  ]);
  for (const adapter of [production, engineering]) {
    assert.match(adapter, /const controller = useProductionLogEvents\(\);/);
    assert.doesNotMatch(adapter, /historyEntries/);
    assert.match(adapter, /\[\.\.\.localLogs, \.\.\.controller\.entries\]/);
    assert.match(adapter, /onClear=\{\(\) => \{ controller\.clear\(\); onClear\(\); \}\}/);
    assert.match(adapter, /<ProductionLogFiles alias=\{alias\} \/>/);
  }
  assert.match(shared, /\{children\}/);
  // Clear only drops what this view shows; it never calls the Manager.
  assert.match(hook, /const clear = useCallback\(\(\) => setEntries\(\[\]\), \[\]\);/);
  assert.doesNotMatch(hook, /deleteProductionLogFile|method: "DELETE"/);
  // D10a: the user manages log files on the Control Station; no delete path exists.
  for (const surface of [files, api]) {
    assert.doesNotMatch(surface, /method: "DELETE"|deleteProductionLogFile|deletable|window\.confirm/);
  }
  // A download never joins parts of two different files.
  assert.match(api, /if \(source !== null && chunk\.file_id !== source\) \{\s*throw new Error/);
  assert.match(factory, /alias=\{batchTargets\[0\]\?\.target\.ppu_id \?\? null\}/);
  assert.match(workspace, /<EngineeringLogPanel logs=\{logs\}/);
  for (const screen of [factory, workspace]) {
    assert.doesNotMatch(screen, /getProductionLogHistory|historyEntries|historyDate/);
  }
});

test("Live begins at the Manager high-water mark; History is explicit and shared", async () => {
  const [hook, shared, factory] = await Promise.all([
    source("../app/operator-ui/use-production-log.ts"),
    source("../app/operator-ui/operator-log-panel.tsx"),
    source("../app/fleet/factory-console-v2.tsx"),
  ]);
  assert.match(hook, /const initializing = after.current === null/);
  assert.match(hook, /if \(initializing\) \{[\s\S]*?after.current = page.last_seq;[\s\S]*?return;/);
  // A line is (epoch, seq); a Manager restart is a new epoch, never a gap or a duplicate.
  assert.match(hook, /const restarted = page\.epoch !== undefined && page\.epoch !== epoch\.current;/);
  assert.match(hook, /entry\.seq > recovered \? \{ \.\.\.entry, durability: "LOST" as const \}/);
  assert.match(hook, /after.current = page.next_after/);
  assert.match(shared, /const displayed = history \? historyEntries : entries/);
  assert.match(shared, /getProductionLogHistory\(date, cursor\)/);
  assert.match(shared, /version !== requestVersion.current/);
  assert.match(shared, /history \? setHistoryEntries\(\[\]\) : onClear\(\)/);
  // D1: the Manager is the only formatter of production lines.
  assert.doesNotMatch(factory, /logManagedBatch|programmingRunLogLines|cycleHistoryLogLines|statisticsLogLine/);
});

test("merged Console and Controller lines sort on the instant they were made, not on text", async () => {
  const [production, engineering, api] = await Promise.all([
    source("../app/fleet/production-log-panel.tsx"),
    source("../app/engineering/engineering-log-panel.tsx"),
    source("../app/operator-ui/production-log-api.ts"),
  ]);
  // Manager lines begin with a UTC ISO date, local lines with local HH:MM:SS.
  assert.match(api, /at: Date\.parse\(event\.at\)/);
  for (const panel of [production, engineering]) {
    assert.doesNotMatch(panel, /text\.slice\(0, 8\)/);
    assert.match(panel, /\(right\.at \?\? 0\) - \(left\.at \?\? 0\)/);
  }
});
