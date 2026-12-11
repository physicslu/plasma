import assert from "node:assert/strict";
import fs from "node:fs/promises";
import test from "node:test";

async function source(path) {
  return await fs.readFile(new URL(path, import.meta.url), "utf8");
}

test("IC Selector is a reusable lookup capability entered from the portal, not a product mode", async () => {
  const productMode = await source("../app/product-mode.ts");
  const globalNav = await source("../app/global-nav.tsx");
  const demo = await source("../app/demo/page.tsx");
  const page = await source("../app/devices/page.tsx");
  const selector = await source("../app/devices/ic-selector.tsx");

  assert.doesNotMatch(productMode, /devices/);
  assert.doesNotMatch(globalNav, /className="globalUtilityNav"/);
  assert.doesNotMatch(globalNav, /href="\/devices"/);
  assert.match(demo, /<span>03<\/span>/);
  assert.match(demo, /href="\/devices"/);
  assert.match(demo, /<h2>IC Selector<\/h2>/);
  assert.match(page, /<ICSelector usage="lookup"/);
  assert.match(selector, /ICSelectorUsage\s*=\s*"lookup"\s*\|\s*"picker"/);
  assert.match(selector, /onSelect\?:\s*\(device:\s*DeviceSearchResult\)\s*=>\s*void/);
});

test("IC lookup remains outside the canonical Product Mode navigation", async () => {
  const globalNav = await source("../app/global-nav.tsx");
  const demo = await source("../app/demo/page.tsx");

  const productNav = globalNav.match(/<nav className="globalProductNav"[\s\S]*?<\/nav>/)?.[0];
  assert.ok(productNav, "canonical Product Mode navigation must exist");
  assert.doesNotMatch(productNav, /\/devices/);
  assert.match(demo, /className="demoCard utility"[\s\S]*?href="\/devices"/);
  assert.doesNotMatch(demo, /blockLockedNavigation/);
});

test("IC Selector separates hardware-test status from OpenOCD and manufacturer-part evidence", async () => {
  const selector = await source("../app/devices/ic-selector.tsx");
  const styles = await source("../app/devices/devices.css");
  const api = await source("../app/device-catalog-api.ts");

  assert.match(api, /\/api\/manager\/devices\/search/);
  assert.match(api, /catalog_verification/);
  assert.match(api, /physical_validation/);
  assert.match(api, /revision_sha256/);
  assert.match(selector, /ICPN CATALOG · CUSTOMER VISIBLE · L1–L3/);
  assert.match(selector, /exact ICPN/i);
  assert.match(selector, /Catalog Revision/);
  assert.match(selector, /Authority/);
  assert.match(selector, /icSelectorStatusStack/);
  assert.match(selector, /data-ic-badge="ppu"[\s\S]*physicalValidationLabel\("PPU"[\s\S]*data-ic-badge="socket"[\s\S]*physicalValidationLabel\("Socket"/);
  const resultCard = selector.split("{results.map(device => {")[1].split("{totalCount > SEARCH_PAGE_SIZE")[0];
  assert.match(resultCard, /icSelectorStatusStack icSelectorStatusRow/);
  assert.deepEqual([...resultCard.matchAll(/data-ic-badge="([^"]+)"/g)].map(match => match[1]), ["origin", "level", "ppu", "socket"]);
  assert.match(resultCard, /"官方 IC" : "Official IC"/);
  assert.doesNotMatch(resultCard, /Exact ICPN/);
  assert.match(selector, /"PPU Ready · HIL"/);
  assert.match(selector, /Ready · Family Ready/);
  assert.doesNotMatch(resultCard, /softwareQualificationLabel|openOcdConfigLabel|manufacturerPartLabel/);
  assert.match(selector, /PLASMA CFG · 已綁定/);
  assert.match(selector, /原廠料號 · 已確認/);
  assert.match(selector, /未實機測試/);
  assert.match(selector, /實機測試通過/);
  assert.match(selector, /Family Ready/);
  assert.match(selector, /此 exact ICPN 未實機驗證/);
  assert.match(api, /ppu_readiness_source:\s*"DIRECT_HIL"\s*\|\s*"FAMILY_DERIVED"/);
  assert.match(api, /family_ready:\s*FamilyReadyEvidence\s*\|\s*null/);
  assert.doesNotMatch(selector, /Site 電氣相容|Site electrical/);
  assert.doesNotMatch(selector, /<dt>Hardware Ready<\/dt>/);
  assert.doesNotMatch(selector, /實體燒錄資格|Physical programming/);
  assert.match(selector, /device\.physical_validation\.ppu_status/);
  assert.match(selector, /device\.physical_validation\.socket_status/);
  assert.match(selector, /原廠料號已確認且 OpenOCD 設定已存在/);
  assert.doesNotMatch(selector, /無實體證據/);
  assert.match(styles, /\.icSelectorStatusStack\s*\{[^}]*display:\s*flex[^}]*flex-wrap:\s*wrap/);
  assert.match(styles, /\.icSelectorStatusStack\s*\{[^}]*gap:\s*5px/);
  assert.match(selector, /L0 Research Inventory 僅供內部研究/);
  assert.doesNotMatch(selector, /OCD Candidate/);
  assert.doesNotMatch(selector, /LPC845/);
  assert.doesNotMatch(selector, /nRF52840/);
});

test("Programming qualification derives Catalog Level 2 independently from CFG mapping and physical readiness", async () => {
  const selector = await source("../app/devices/ic-selector.tsx");
  const api = await source("../app/device-catalog-api.ts");

  assert.match(api, /ProgrammingQualification/);
  assert.match(api, /programming_qualification\?:\s*ProgrammingQualification\s*\|\s*null/);
  assert.match(api, /state:\s*"UNKNOWN"\s*\|\s*"CANDIDATE"\s*\|\s*"BLOCKED"\s*\|\s*"SUPPORTED"\s*\|\s*"UNSUPPORTED"/);
  assert.match(api, /identity_state:\s*"IDENTIFIED"\s*\|\s*"NOT_IDENTIFIED"/);
  assert.match(api, /catalog_level:\s*0\s*\|\s*1\s*\|\s*2\s*\|\s*3\s*\|\s*null/);
  assert.match(api, /catalog_level_state:\s*"DISCOVERED"\s*\|\s*"PROGRAMMING_CANDIDATE"\s*\|\s*"PROGRAMMABLE"\s*\|\s*"PLASMA_VERIFIED"\s*\|\s*null/);
  assert.match(api, /ppu_ready:\s*boolean/);
  assert.match(api, /socket_ready:\s*boolean/);
  assert.match(api, /verified_configurations:\s*VerifiedPhysicalConfiguration\[\]/);
  assert.match(api, /selector_visible:\s*boolean/);
  assert.match(api, /job_selectable:\s*boolean/);
  assert.match(api, /execution_authorized:\s*false/);
  assert.match(api, /hardware_runtime_ready:\s*false/);
  assert.match(api, /physical_programming_qualified:\s*false/);
  assert.doesNotMatch(api, /openocd_software_qualification/);
  assert.doesNotMatch(api, /phase1_/);
  assert.doesNotMatch(api, /phase2_/);
  assert.doesNotMatch(api, /phase3_/);

  assert.match(selector, /cardLevelLabel\(device\.catalog_level\)/);
  assert.match(selector, /softwareQualificationLabel\(selected\.programming_qualification\.state, zh\)/);
  assert.match(selector, /state === "CANDIDATE" \|\| state === "BLOCKED"/);
  assert.match(selector, /燒錄資格/);
  assert.match(selector, /Qualification/);
  assert.match(selector, /Qualified Operations/);
  assert.match(selector, /Flash Driver/);
  assert.match(selector, /Programming Profile/);
  assert.match(selector, /PLASMA Production CFG Binding/);
  assert.match(selector, /CFG mapping 不能視為燒錄支援/);
  assert.match(selector, /L2 Programmable：此 exact ICPN 已完成軟體 Programming Qualification/);
  assert.match(selector, /尚未等同 L3 PLASMA Verified/);
});

test("shared PMode and EMode picker requests only Level 2 and Level 3 ICPNs", async () => {
  const picker = await source("../app/devices/ic-picker-field.tsx");

  assert.match(picker, /Search admitted ICPN/);
  // Default stays L2/L3 for PMode/EMode; Bundle programming opts into L1-L3
  // explicitly because Catalog Level is not an execution gate.
  assert.match(picker, /levels = \[2, 3\]/);
  assert.match(picker, /levels,\n/);
  assert.match(picker, /L\{device\.catalog_level\}/);
  assert.match(picker, /Exact ICPN ·/);
  assert.match(picker, /OCD Mapped/);
  assert.doesNotMatch(picker, /IC identifier/);
});

test("general IC Selector exposes L1-L3 filters while Level 0 stays outside the public contract", async () => {
  const selector = await source("../app/devices/ic-selector.tsx");
  const api = await source("../app/device-catalog-api.ts");
  const styles = await source("../app/devices/devices.css");

  assert.match(api, /levels\?:\s*Array<1 \| 2 \| 3>/);
  assert.match(api, /levels:\s*levels\.join\(","\)/);
  assert.match(api, /scope:\s*"customer_ic_selector"/);
  assert.match(api, /catalog_level:\s*1\s*\|\s*2\s*\|\s*3/);
  // Qualification has a private L0 representation; the public DeviceSearchResult cannot.
  const publicResultType = api.split("export type DeviceSearchResult = {")[1];
  assert.doesNotMatch(publicResultType, /catalog_level:\s*0\s*\|\s*1\s*\|\s*2\s*\|\s*3/);
  assert.match(selector, /全部 L1–L3/);
  assert.match(selector, /L1 Candidate/);
  assert.match(selector, /L2 Programmable/);
  assert.match(selector, /L3 Verified/);
  assert.match(selector, /levelFilter === "all" \? \[1, 2, 3\] : \[levelFilter\]/);
  assert.match(selector, /usage === "picker"[\s\S]*?\[2, 3\]/);
  assert.match(selector, /L1 Programming Candidate：已有具體、可追溯的 programming route/);
  assert.match(styles, /\.icSelectorLevelFilters\s*\{/);
});

test("IC Selector reports total filtered matches and uses a balanced desktop detail layout", async () => {
  const selector = await source("../app/devices/ic-selector.tsx");
  const styles = await source("../app/devices/devices.css");
  const api = await source("../app/device-catalog-api.ts");

  assert.match(api, /total_count:\s*number/);
  assert.match(await source("../app/devices/use-ic-selection.ts"), /setSearchResult\(payload\)/);
  assert.match(selector, /total_count: totalCount/);
  assert.match(selector, /顯示/);
  assert.match(selector, /共/);
  assert.match(styles, /\.icSelector\s*\{[\s\S]*?grid-template-columns:\s*minmax\(0, 1fr\) minmax\(0, 1fr\)/);
  assert.match(styles, /\.icSelectorResult\s*\{[\s\S]*?grid-template-columns:\s*minmax\(150px, \.85fr\) minmax\(0, 1\.15fr\)/);
  assert.match(styles, /\.icSelectorStatusStack\s*\{[\s\S]*?grid-column:\s*1 \/ -1/);
  assert.match(styles, /@media \(max-width: 1050px\)[\s\S]*?\.icSelector\s*\{\s*grid-template-columns:\s*1fr/);
});

test("IC Selector paginates server-side and resets selection across result pages", async () => {
  const selector = await source("../app/devices/ic-selector.tsx");
  const styles = await source("../app/devices/devices.css");
  const api = await source("../app/device-catalog-api.ts");

  assert.match(api, /offset:\s*number/);
  assert.match(api, /offset\?:\s*number/);
  assert.match(api, /offset:\s*String\(offset\)/);
  assert.match(api, /levels:\s*levels\.join\(","\)/);
  assert.match(selector, /SEARCH_PAGE_SIZE\s*=\s*30/);
  const core = await source("../app/devices/use-ic-selection.ts");
  assert.match(core, /offset:\s*pageOffset/);
  assert.match(core, /setPageOffset\(0\)/);
  assert.match(core, /setSelected\(null\)/);
  assert.match(selector, /上一頁/);
  assert.match(selector, /下一頁/);
  assert.match(selector, /Math\.ceil\(totalCount \/ SEARCH_PAGE_SIZE\)/);
  assert.match(styles, /\.icSelectorPagination\s*\{/);
});

test("heterogeneous manufacturer interfaces cannot crash selected-profile rendering", async () => {
  const selector = await source("../app/devices/ic-selector.tsx");
  const api = await source("../app/device-catalog-api.ts");

  assert.match(api, /clock_hz\?:/);
  assert.match(api, /status\?:\s*string/);
  assert.match(selector, /iface\.clock_hz \? formatClock\(iface\.clock_hz, zh\) : humanizeStatus\(iface\.status \?\? null\)/);
  assert.match(selector, /No debug clock defined for this interface/);
});

test("IC Information uses the independent Manufacturer Device Basic Profile", async () => {
  const selector = await source("../app/devices/ic-selector.tsx");
  const api = await source("../app/device-catalog-api.ts");

  assert.match(api, /ManufacturerDeviceBasicProfile/);
  assert.match(api, /manufacturer_device_basic_profile\?:\s*ManufacturerDeviceBasicProfile\s*\|\s*null/);
  assert.match(api, /source_surface:\s*"st_product_selector"\s*\|\s*"st_estore"/);
  assert.match(api, /evidence_strength:\s*"official_product_selector_observation"\s*\|\s*"official_estore_observation"/);
  assert.match(selector, /selected\.manufacturer_device_basic_profile/);
  assert.match(selector, /<h2>\{selected\.icpn \?\? selected\.identifier\}<\/h2>/);
  assert.match(selector, /<dt>Base Device<\/dt>/);
  assert.match(selector, /<dt>Package<\/dt>/);
  assert.match(selector, /<dt>Pin Count<\/dt>/);
  assert.match(selector, /<dt>Flash<\/dt>/);
  assert.match(selector, /<dt>RAM<\/dt>/);
  assert.match(selector, /工作 VDD/);
  assert.match(api, /io_supply_v:\s*\{ min: number; max: number \}\s*\|\s*null/);
  assert.match(api, /vdda_v:\s*\{ min: number; max: number \}\s*\|\s*null/);
  assert.match(selector, /<dt>I\/O Supply<\/dt>/);
  assert.match(selector, /<dt>VDDA<\/dt>/);
  // NXP exact manufacturer evidence is distinct from ST Basic Profiles.
  assert.match(api, /NXPManufacturerDeviceProfile/);
  assert.match(api, /nxp_manufacturer_device_profile\?:\s*NXPManufacturerDeviceProfile\s*\|\s*null/);
  assert.match(api, /manufacturer_device_full_profile_complete:\s*false/);
  assert.match(api, /programming_profile_authority:\s*false/);
  assert.match(selector, /selected\.nxp_manufacturer_device_profile/);
  assert.match(selector, /Not independently sourced/);
  assert.match(selector, /工作溫度/);
  assert.doesNotMatch(selector, /<dt>Main Flash Map<\/dt>/);
  assert.doesNotMatch(selector, /<dt>Memory Map<\/dt>/);
});

test("selected IC profile presents device, programming, and Plasma compatibility as separate layers", async () => {
  const selector = await source("../app/devices/ic-selector.tsx");
  const styles = await source("../app/devices/devices.css");
  const api = await source("../app/device-catalog-api.ts");

  assert.match(api, /SelectedICProfile/);
  assert.match(api, /ManufacturerDeviceBasicProfile/);
  assert.match(api, /selected_profile\?:\s*SelectedICProfile\s*\|\s*null/);
  assert.match(api, /manufacturer_device_basic_profile\?:\s*ManufacturerDeviceBasicProfile\s*\|\s*null/);
  assert.match(selector, /data-profile-section="device"/);
  assert.match(selector, /data-profile-section="programming"/);
  assert.match(selector, /data-profile-section="compatibility"/);
  assert.match(selector, /IC Information/);
  assert.match(selector, /Programming VDD/);
  assert.match(selector, /PLASMA Compatibility/);
  assert.match(selector, /原廠文件未明確指定/);
  assert.match(selector, /manufacturer_baseline\.sha256/);
  assert.match(selector, /physicalValidationDetail\(selected\.physical_validation\.ppu_status/);
  assert.match(selector, /physicalValidationDetail\(selected\.physical_validation\.socket_status/);
  assert.doesNotMatch(selector, /selected\.selected_profile\?\.plasma_compatibility\.hardware_runtime_ready/);
  assert.doesNotMatch(selector, /selected\.selected_profile\?\.plasma_compatibility\.physical_programming_qualified/);
  assert.match(styles, /\.icSelectorProfileSection\s*\{/);
  assert.match(styles, /\.icSelectorEvidenceDetails\s*\{/);
});

test("both IC presentations share MRU, query lifecycle and Catalog selection", async () => {
  const selector = await source("../app/devices/ic-selector.tsx");
  const picker = await source("../app/devices/ic-picker-field.tsx");
  const core = await source("../app/devices/use-ic-selection.ts");
  const styles = await source("../app/devices/devices.css");
  for (const view of [selector, picker]) {
    assert.match(view, /useICSelection\(/);
    assert.match(view, /onFocus=\{focusSearch\}/);
    assert.match(view, /onKeyDown=\{onSearchKeyDown\}/);
    assert.doesNotMatch(view, /searchDevices\(|saveSearchHistory\(/);
  }
  assert.match(core, /historyOpen && !query\.trim\(\)/);
  assert.match(core, /confirmSearch\(device\.icpn \?\? device\.identifier\)/);
  assert.match(core, /if \(query\.trim\(\)\) confirmSearch\(query\)/);
  for (const key of ["ArrowDown", "ArrowUp", "Escape", "Enter"]) assert.ok(core.includes('event.key === "' + key + '"'));
  assert.match(core, /event\.nativeEvent\.isComposing/);
  assert.match(core, /persistHistory\(\[\]\)/);
  assert.match(core, /removeSearch\(readSearchHistory\(history\), item\)/);
  const update = core.split("function updateQuery")[1].split("function chooseHistory")[0];
  assert.doesNotMatch(update, /confirmSearch|saveSearchHistory/);
  assert.match(update, /resetSearch\(\)/);
  assert.match(core, /setSearchResult\(EMPTY_RESULTS\)/);
  assert.match(core, /searchResult\.results\.includes\(device\)/);
  assert.match(styles, /\.icSelectorHistory/);
});

test("search-history MRU helpers handle duplicate, malformed and unavailable storage", async () => {
  // Node 22.13+ is the repository's minimum version; no npm install is
  // required by the standalone Catalog contract workflows.
  const { stripTypeScriptTypes } = await import("node:module");
  const input = await source("../app/devices/search-history.ts");
  const output = stripTypeScriptTypes(input);
  const history = await import("data:text/javascript;base64," + Buffer.from(output).toString("base64"));
  const terms = Array.from({ length: 12 }, (_, i) => "IC" + i);
  assert.deepEqual(history.normalizeSearchHistory([null, 4, " ", " IC0 ", "ic0", ...terms]), terms.slice(0, 10));
  assert.deepEqual(history.rememberSearch(["IC0", "IC1"], " ic1 "), ["ic1", "IC0"]);
  assert.deepEqual(history.removeSearch(["IC0", "IC1"], "ic0"), ["IC1"]);
  assert.deepEqual(history.readSearchHistory(["IC0"]), ["IC0"]);
  assert.doesNotThrow(() => history.saveSearchHistory(["IC0"]));
  const storage = new Map();
  const original = Object.getOwnPropertyDescriptor(globalThis, "window");
  try {
    Object.defineProperty(globalThis, "window", { configurable: true, value: { localStorage: {
      getItem: key => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
    } } });
    history.saveSearchHistory(terms);
    assert.deepEqual(history.readSearchHistory(), terms.slice(0, 10));
    storage.set(history.SEARCH_HISTORY_KEY, "{broken json");
    assert.deepEqual(history.readSearchHistory(), []);
    history.saveSearchHistory([]);
    assert.deepEqual(history.readSearchHistory(), []);
  } finally {
    if (original) Object.defineProperty(globalThis, "window", original);
    else delete globalThis.window;
  }
});


test("right detail keeps technical and evidence layers collapsed without losing authority boundaries", async () => {
  const selector = await source("../app/devices/ic-selector.tsx");
  const technical = selector.split('data-detail-group="programming-technical"')[1].split('data-detail-group="advanced"')[0];
  const advanced = selector.split('data-detail-group="advanced"')[1].split('icSelectorCandidateBoundary')[0];
  for (const field of ["Target CFG", "Flash Driver", "Erase unit", "Program unit", "Page count", "Qualified Operations", "Programming flow"]) assert.ok(technical.includes(field), field);
  for (const group of ["device", "qualification", "physical", "research"]) assert.ok(advanced.includes('data-evidence-group="' + group + '"'), group);
  for (const field of ["Base Device", "I/O Supply", "VDDA", "Baseline SHA-256", "Qualified Runtime ID", "Upstream OpenOCD CFG", "configuration.limitations.join"]) assert.ok(advanced.includes(field), field);
  assert.doesNotMatch(selector, /<details[^>]+\bopen[=\s>]/);
  assert.match(selector, /data-production-cfg-binding/);
  assert.match(selector, /CFG mapping 不能視為燒錄支援/);
});
