import { createHash } from "node:crypto";
import type { Page, Route } from "@playwright/test";

// Host-only helpers for the unified managed Programming UI (EMode + PMode).
// The Manager BFF is mocked at the Browser boundary: Mock Manager, Mock PPU,
// Fake Provider. Results prove Console behaviour only. They are NOT physical
// PPU / FPGA / DUT evidence and never count as production qualification.

export const FIRMWARE = Buffer.from(Array.from({ length: 4096 }, (_, i) => i % 251));
export const BUNDLE = Buffer.from(Array.from({ length: 6000 }, (_, i) => (i * 7) % 253));
export const sha = (digit: string) => digit.repeat(64);
/** The FPGA Image the mock Official Config names. */
export const IMAGE_A = { fpga_package_sha256: sha("4"), image_id: "z2-swd-opp-v1-test", package_id: "fpga", version: "1.0.0", abi_major: 5,
  target: { platform: "linux-armv7", board: "pynq-z2", fpga_part: "xc7z020clg400-1" }, origin: "official", size: 1, status: "VALID" };
export const RESOURCE_SHA = sha("9");
export const ACTIVE_SET_SHA = sha("b");

export type MockPpu = {
  alias: string;
  ppuId: string | null;
  /** Browser-only fixtures report an explicit enrollment class; never HIL evidence. */
  ppuClass?: "physical" | "mock" | "unknown";
  facilityId?: string;
  lifecycle?: "commissioned" | "pending" | "disabled";
  transport?: "reachable" | "unreachable";
  observation?: "current" | "stale";
  execution?: "ready" | "unavailable";
  enabledSites?: number[];
  busySites?: number[];
  paired?: boolean;
  authentication?: "PROVEN" | "REJECTED" | "UNAVAILABLE";
  runtimeState?: string;
  deploymentState?: string | null;
  /** Absent: a PPU that reports none. */
  storageState?: "OK" | "LOW" | "FULL" | "UNKNOWN";
  /** PPU operation state in Fleet and Bootstrap; absent: a PPU that reports none. */
  operationState?: "IDLE" | "BUSY" | "RECOVERY" | "DEPLOYMENT" | "BOOTING";
  /** Site interface the PPU reports: "openocd" (hardware path) or "mock". */
  siteInterface?: string;
  /** One PPU can report different interface families on separate Sites. */
  siteInterfaces?: Record<number, string>;
  /** Physical Site count the PPU reports (default 8, a PYNQ-Z2 carrier). */
  siteCount?: number;
};

export const Z2: MockPpu = { alias: "z2", ppuId: "z2-hil", facilityId: "lab", enabledSites: [2] };

/**
 * A multi-Facility Mock Manager fleet for layout specs: `facilities` Facilities
 * (`mock-facility-01` …), each with one PPU per entry of `siteCounts`, aliased
 * `<facility>-ppu-NN`, every physical Site enabled.
 */
export function mockFleet(facilities = 3, siteCounts: number[] = [2, 4, 6, 8]): MockPpu[] {
  return Array.from({ length: facilities }, (_, facilityIndex) => {
    const facilityId = `mock-facility-${String(facilityIndex + 1).padStart(2, "0")}`;
    return siteCounts.map((siteCount, ppuIndex) => {
      const alias = `${facilityId}-ppu-${String(ppuIndex + 1).padStart(2, "0")}`;
      return { alias, ppuId: alias, facilityId, siteCount,
        enabledSites: Array.from({ length: siteCount }, (_, index) => index + 1) };
    });
  }).flat();
}

export function route(operations = ["erase", "program", "verify", "read"]) {
  return {
    route_id: "z2-site2-stm32f103c8t6-operations", target: { platform: "linux-armv7", board: "pynq-z2", fpga_part: "xc7z020clg400-1" },
    icpn: "STM32F103C8T6", site_interface: "openocd", provider: "openocd-platform-reference", profile: "stm32f103c8t6-site2",
    operations, driver_abi: "plasma_swd:5", transport: "fpga", max_image_bytes: 65536,
    target_config: "target/stm32f1x.cfg", flash_base: 134217728, flash_size: 65536,
  };
}

/** The Route of one programming Job (E / P / V list) and of the independent Read Job. */
export function operationsRoute(operations = ["erase", "program", "verify", "read"]) {
  return { ...route(operations), route_id: "z2-site2-stm32f103c8t6-operations",
    profile: "stm32f103c8t6-site2-operations" };
}

/** What the mock IC holds: Read Memory returns this pattern from its address. */
export function flashBytes(address: number, length: number): Buffer {
  return Buffer.from(Array.from({ length }, (_, i) => (address + i) % 247));
}

const device = {
  vendor: "STMicroelectronics", family: "STM32F1", subfamily: null, plasma_series: "STM32F1",
  identifier: "STM32F103C8T6", identifier_kind: "manufacturer_part_number", icpn: "STM32F103C8T6",
  identity: { state: "IDENTIFIED" }, package: "LQFP48", pin_count: "48", flash_size: "64K",
  temperature_grade: null, option_suffix: null, base_device: "STM32F103C8", cpu_architectures: ["cortex-m3"],
  backend: { type: "openocd", distribution: "upstream", target_config: "target/stm32f1x.cfg", mapping_status: "mapped", mapping_method: null },
  catalog_verification: { status: null, source_type: null, source_authority: null, source_reference: null },
  physical_validation: { engineering_status: "no_evidence", ppu_status: "no_evidence", socket_status: "no_evidence" },
  catalog: { scope: "production_admitted", version: null, revision_sha256: null }, catalog_origin: "test",
  catalog_level: 3, catalog_level_state: "FAMILY_READY", job_selectable: true,
};

function fleetView(ppu: MockPpu) {
  const enabled = ppu.enabledSites ?? [2];
  const reachable = (ppu.transport ?? "reachable") === "reachable";
  const siteCount = ppu.siteCount ?? 8;
  const sites = Array.from({ length: siteCount }, (_, index) => {
    const siteId = index + 1;
    const on = enabled.includes(siteId);
    const busy = (ppu.busySites ?? []).includes(siteId);
    return {
      site_id: siteId, enabled: on, state: !on ? "disabled" : busy ? "running" : "idle",
      current_job_id: busy ? "job-busy" : null, latest_job: null,
      interface: on ? (ppu.siteInterfaces?.[siteId] ?? ppu.siteInterface ?? "openocd") : null,
      target: null, // ICPN is selected per Job, never the idle Site default.
    };
  });
  return {
    alias: ppu.alias,
    ppu_class: ppu.ppuClass ?? "physical",
    operation_state: ppu.operationState ?? null,
    storage_state: ppu.storageState ?? null,
    identity: { ppu_id: ppu.ppuId, facility_id: ppu.facilityId ?? "lab", model: "PYNQ-Z2", display_name: ppu.ppuId ?? ppu.alias },
    transport_state: ppu.transport ?? "reachable",
    execution_state: reachable ? ppu.execution ?? "ready" : "unknown",
    observation: { state: ppu.observation ?? "current", last_success_at: "2026-11-11T00:00:00+00:00", stale_age_s: 0 },
    topology: { source: "current", site_count: siteCount, enabled_site_count: enabled.length, sites: reachable ? sites : [] },
    current_capacity: { site_count: siteCount, enabled_site_count: enabled.length },
    identity_conflict: false,
    degraded: !reachable || (ppu.execution ?? "ready") !== "ready",
  };
}

function bootstrapStatus(ppu: MockPpu) {
  const paired = ppu.paired ?? true;
  const authentication = paired ? (ppu.authentication ?? "PROVEN") : "NOT_PAIRED";
  const authenticated = authentication === "PROVEN";
  return {
    ok: true, ppu_alias: ppu.alias, bootstrap_endpoint_policy: "same-host:18081",
    pairing: { paired, device_id: paired ? `device-${ppu.alias}` : null, device_match: !paired || authenticated,
      device_authenticated: authenticated, authentication,
      credential_persistence: "file", updated_at: "2026-11-09T00:00:00+00:00", controller_generation: 2 },
    bootstrap: {
      schema_version: 1, bootstrap: { api_version: "1", version: "0.1.0", state: "bootstrap_ready" },
      identity: { device_id: `device-${ppu.alias}`, ppu_id: ppu.ppuId, facility_id: ppu.facilityId ?? "lab", hardware_revision: null },
      runtime: { state: ppu.runtimeState ?? "runtime_active", release_id: "r", product_version: "0.2.1", git_sha: "a".repeat(40), target: "linux-armv7l", reason: null },
      fpga: { pl_version: null, pl_compatibility: "not_managed", pl_qualification: "not_qualified" },
      capabilities: { runtime_deployment: true, identity_update: false, fpga_update: false },
      deployment: ppu.deploymentState ? { transaction_id: "t", state: ppu.deploymentState, upload_id: "u",
        started_at_epoch_s: 0, updated_at_epoch_s: 0, error: null, result: null } : null,
      ...(ppu.operationState ? { operation: { schema: "plasma.ppu.operation.v1", reason: null, deployment: null,
        operation_state: ppu.operationState === "BUSY" ? "PROGRAMMING" : ppu.operationState } } : {}),
    },
  };
}

export type RunOutcome = "PASS" | "FAIL" | "OUTCOME_UNKNOWN" | "BLOCKED";

export type RunScript = {
  /** Plan decision: Resource Reuse (default) or B1/B2/B3 activation. */
  activationRequired?: boolean;
  planStatus?: number;
  planError?: { code: string; message: string };
  startStatus?: number;
  startError?: { code: string; message: string };
  /** true: the Manager admits the run but the Start answer never arrives (HTTP 504). */
  startLost?: boolean;
  outcome?: RunOutcome;
  reason?: string | null;
  safeOff?: boolean;
  /** false: the receipt readback SHA256 differs from the expected Image. */
  readbackOk?: boolean;
  /** Number of status reads that still report a running Job. */
  runningPolls?: number;
  /** All selected stages finished between two Manager polls, before the Receipt. */
  fastStages?: boolean;
  /** The list the PPU claims it ran (default: exactly the planned list). */
  observedOperations?: string[];
  /** true: the Read Memory download differs from the receipt SHA256. */
  readTamper?: boolean;
  /** HTTP status of the Read Memory download (default 200). */
  readDownloadStatus?: number;
};

export type Counters = {
  plans: Array<{ alias: string; body: Record<string, unknown> }>;
  starts: Array<{ alias: string; body: Record<string, unknown> }>;
  /** Read Memory binary downloads (run IDs). */
  downloads: string[];
  /** EMode Batch requests, stop-queuing requests and Jobs the mock PPU accepted. */
  batches: Array<{ alias: string; body: Record<string, unknown> }>;
  stops: string[];
  jobs: string[];
  polls: number;
  acks: number;
  /** Start Outcome Reconciliation: issued Batch start IDs, read-only queries, voids. */
  issued: string[];
  reconciles: string[];
  voids: string[];
  requests: string[];
  /** Project files made and opened. */
  projects: Array<Record<string, unknown>>;
  /** Programming / Manager state writes. Operator-log appends are counted apart. */
  mutations: string[];
  /** Browser-reported Console events the mock production log accepted. */
  operatorEvents: Array<{ mode: string; event: string; ppu_alias: string; detail: string }>;
  /** Append one Manager line to the mock production log (for scripted Managers). */
  managerLog: (severity: string, category: string, event: string, summary: string, data?: Record<string, unknown>) => number;
};

// The Manager's allowlist (production_log.operator_event): it, not the
// browser, assigns category and severity.
const OPERATOR_EVENTS: Record<string, [string, string]> = {
  TARGET_SELECTED: ["USR", "INFO"], IC_SELECTED: ["USR", "INFO"], SOURCE_SELECTED: ["USR", "INFO"],
  IMAGE_SELECTED: ["USR", "INFO"], OPERATIONS_SELECTED: ["USR", "INFO"], SITES_SELECTED: ["USR", "INFO"],
  PRODUCTION_SET: ["USR", "INFO"], STATUS_LOST: ["NET", "WARN"], STATUS_RESTORED: ["NET", "INFO"],
  READ_SAVED: ["DAT", "INFO"], READ_SAVE_FAILED: ["SYS", "WARN"],
};
const OPERATOR_EVENT_PATH = "/api/manager/programming/production-log/operator-events";

const json = (body: unknown, status = 200) => ({ status, contentType: "application/json", body: JSON.stringify(body) });
const hex32 = (n: number) => n.toString(16).padStart(32, "0");

/**
 * Mock Manager. `script(alias, siteId)` decides each run. Every identity is
 * derived per (alias, site, run) so cross-PPU / cross-Site mix-ups are visible.
 */
export async function mockManager(page: Page, options: {
  ppus?: MockPpu[];
  routes?: unknown[];
  /** #2012: customer Routes of the Controller, and ICs of the local list. */
  customerRoutes?: Array<Record<string, unknown>>;
  localIcs?: string[];
  /** Fault injection: the Batch answer names another Project. */
  answeredProject?: string;
  /** Fault injection: the Batch answer names another customer Route. */
  answeredRoute?: string;
  answeredRouteSha?: string;
  /** A HEX file that does not fit: refused as the PPU does until exactly this plan is approved. */
  /** The Image is an Intel HEX file with these decoded sections. */
  hexSections?: Array<{ address: number; length: number; sha256: string }>;
  truncation?: { plan_sha256: string; dropped: Array<{ address: number; length: number }>; dropped_bytes: number };
  routesStatus?: number;
  /** `attempt` is 1 for a single run and the attempt number inside a Batch. */
  script?: (alias: string, siteId: number, attempt: number) => RunScript;
  registryStatus?: number;
  /** Batch request refusal / lost response. */
  batchStatus?: number;
  batchError?: { code: string; message: string };
  /** true: the Manager admits the Batch but the answer never arrives (HTTP 504). */
  batchLost?: boolean;
  /** true: the Manager applies STOP QUEUING but its answer is lost (BFF 503). */
  stopLost?: boolean;
  /** Fault injection on the reconciliation answer: an HTTP status, or an edited view. */
  reconcile?: (view: Record<string, unknown>) => Record<string, unknown> | number;
  /** What the PPU recorded for an UNKNOWN run of this Site (#1857); default: not read. */
  unknownRecord?: (alias: string, siteId: number) => Record<string, unknown> | undefined;
  /** HTTP status of the Batch start ID issue (default 200). */
  issueStatus?: number;
  /**
   * true: a Batch runs its Sites in concurrent lanes, as the real Manager does
   * with max_concurrent_jobs > 1. Every Site is submitted at once and the
   * Batch's current_run is only the most recently submitted run.
   */
  concurrentLanes?: boolean;
  /** false: a Manager older than per-unit `progress` (only current_run has progress). */
  unitProgress?: boolean;
  /** Authoritative Manager wall-clock fixture; never a sum of Site durations. */
  batchTiming?: { startedAt: string; finishedAt: string };
  /** Receipt regression: simulate the real Manager after the last settled Cycle
   * has left the active Attempt List and a Run has been pruned by retention. */
  archiveCompletedReceipts?: boolean;
  prunedReceiptAliases?: string[];
  /** Inject a fault ONLY in the completed Run GET, not the Batch evidence. */
  receiptReadFault?: { alias: string; kind: "job-id" | "receipt-job-id" | "403" | "500" | "network" };
  /** Fault injection for the completed Batch GET. */
  receiptBatchReadStatus?: 403 | 500;
  /** Programming Profile v2: a save answers 409 (another client saved first). */
  profileConflict?: boolean;
  /** The Provider offers pacing and the BSY check (#2052). */
  programmingSettings?: boolean;
  /** Official Configs, FPGA Images and Project files (#2052, P4). */
  configs?: boolean;
  /** A Project file is refused with this answer. */
  projectError?: { code: string; message: string };
  history?: Array<Record<string, unknown>>;
} = {}) {
  const ppus = options.ppus ?? [Z2];
  const counters: Counters = { plans: [], starts: [], downloads: [], batches: [], stops: [], jobs: [], polls: 0, acks: 0, issued: [], reconciles: [], voids: [], requests: [], projects: [], mutations: [], operatorEvents: [],
    managerLog: () => 0 };
  // Journalled start admissions, as the Manager keeps them.
  // A Batch start is issued under no PPU: it gets one only when a Target Set
  // is admitted with it (PR-C, ADR 5.8).
  type StartRecord = { alias: string | null; kind: "run" | "batch"; state: "ISSUED" | "CONSUMED" | "VOIDED";
    siteId: number | null; targets?: Array<{ ppu_alias: string; site_ids: number[] }> | null;
    operation: string; operations: string[] | null; bindingSha: string | null; runId: string | null; batchId: string | null };
  const startRecords = new Map<string, StartRecord>();
  const pendingBatchStarts = new Set<string>();
  const plans = new Map<string, { alias: string; siteId: number; body: Record<string, unknown>; script: RunScript; payload: Record<string, unknown> }>();
  const runs = new Map<string, { alias: string; planId: string; polls: number; acknowledged: boolean; logged?: boolean; approval?: string }>();
  let sequence = 0;

  page.on("request", request => {
    const url = new URL(request.url());
    if (!url.pathname.startsWith("/api/")) return;
    counters.requests.push(`${request.method()} ${url.pathname}`);
    if (request.method() !== "GET" && url.pathname !== OPERATOR_EVENT_PATH) counters.mutations.push(`${request.method()} ${url.pathname}`);
  });

  // The Controller production log (UEL-01 v2): one Manager-formatted line per
  // event, `<at> <seq> <SEV> <CAT> <EVENT> <summary>\t<json>`, ASCII only.
  const logEvents: Array<{ seq: number; at: string; category: string; severity: string; event: string; line: string; durable: boolean }> = [];
  const managerLog = (severity: string, category: string, event: string, summary: string, data: Record<string, unknown>) => {
    const seq = logEvents.length + 1;
    const at = new Date().toISOString();
    const ascii = summary.replace(/[^\x20-\x7e]/g, char => `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`);
    const line = `${at} ${seq} ${severity} ${category} ${event} ${ascii}\t${JSON.stringify(data).replace(/[^\x20-\x7e]/g,
      char => `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`)}`;
    logEvents.push({ seq, at, category, severity, event, line, durable: true });
    return seq;
  };
  counters.managerLog = (severity, category, event, summary, data = {}) => managerLog(severity, category, event, summary, data);
  const words = (...parts: unknown[]) => parts.filter(part => part != null && part !== false && part !== "").join(" ");
  await page.route(/\/api\/manager\/programming\/production-log\/events\?/, r => {
    const after = Number(new URL(r.request().url()).searchParams.get("after") ?? 0);
    const events = logEvents.filter(event => event.seq > after);
    return r.fulfill(json({ events, epoch: "e2e", last_seq: logEvents.length, durable_seq: logEvents.length,
      next_after: logEvents.length, active_file: "20261207_000000.log", failure: null }));
  });
  await page.route(/\/api\/manager\/programming\/production-log\/operator-events\?/, r => {
    const body = r.request().postDataJSON() as Counters["operatorEvents"][number];
    const mapped = OPERATOR_EVENTS[body?.event];
    const alias = new URL(r.request().url()).searchParams.get("ppu_alias");
    if (!mapped || body.ppu_alias !== alias || !body.detail) {
      return r.fulfill(json({ ok: false, error: { code: "invalid_operator_event", message: "invalid operator event" } }, 400));
    }
    counters.operatorEvents.push(body);
    const seq = managerLog(mapped[1], mapped[0], `OPERATOR.${body.event}`, `PPU ${alias} ${body.detail}`,
      { origin: "browser_reported", mode: body.mode, ppu_alias: alias, detail: body.detail });
    return r.fulfill(json({ seq }));
  });

  await page.route(/\/api\/manager\/programming\/removed-ppu-acks$/, r => r.fulfill(json({ ok: true, removed_ppus: [] })));
  await page.route("**/api/manager/ppu", r => r.fulfill(json({ ok: true, managed: true, configured: true, ppu_alias: ppus[0]?.alias ?? "z2" })));
  await page.route(/\/api\/manager\/registry$/, r => r.fulfill(options.registryStatus
    ? json({ ok: false, error: { code: "manager_unavailable", message: "Manager Registry unavailable" } }, options.registryStatus)
    : json({ ok: true, service: "plasma-manager", contract_version: "1", mutable: true, storage: "file",
      ppus: ppus.map(ppu => ({ alias: ppu.alias, endpoint: "http://192.0.2.10:18080", lifecycle: ppu.lifecycle ?? "commissioned",
        registered_at: "2026-11-09T00:00:00+00:00", updated_at: "2026-11-09T00:00:00+00:00" })) })));
  await page.route(/\/api\/fleet$/, r => r.fulfill(json({
    ok: true, contract_version: "1", observed_at: "2026-11-11T00:00:00+00:00", degraded: false,
    summary: {}, manager: {}, ppus: ppus.map(fleetView) })));
  await page.route(/\/api\/manager\/devices\/search\?/, r => r.fulfill(json({
    ok: true, scope: "customer_ic_selector", query: "STM32", levels: [1, 2, 3], catalog_size: 1,
    count: 1, total_count: 1, limit: 8, offset: 0, results: [device],
    ...(options.localIcs ? { local_results: options.localIcs.map(identifier => ({ revision: 1, origin: "CUSTOMER", verification: "UNVERIFIED",
      record: { vendor: "ACME", identifier, family: "ACME-F1", package: "LQFP48", flash_size: "64K" } })) } : {}) })));
  await page.route(/\/api\/manager\/registry\/[^/]+\/bootstrap$/, r => {
    const alias = new URL(r.request().url()).pathname.split("/")[4];
    const ppu = ppus.find(item => item.alias === alias);
    return r.fulfill(ppu ? json(bootstrapStatus(ppu)) : json({ ok: false, error: { code: "ppu_not_found", message: "not found" } }, 404));
  });
  // Programming Profile v2 Phase 3: the Manager's Controller-local Profiles.
  // The built-in Profile is derived from each Route; saves are revisioned.
  const userProfiles = new Map<string, Record<string, unknown>>();
  const profileRoutes = [...(options.routes ?? [operationsRoute()]), ...(options.customerRoutes ?? [])
    .filter(item => item.status === "VALID")] as Array<ReturnType<typeof operationsRoute>>;
  const constraintsOf = (r: ReturnType<typeof operationsRoute>) => ({
    base_route: { route_id: r.route_id, platform: r.target.platform, site_interface: r.site_interface,
      provider: r.provider, profile: r.profile, driver_abi: r.driver_abi, target_config: r.target_config },
    memory: { flash_window: { address: r.flash_base, size: r.flash_size, erase_unit: 1024, program_unit: 1024 },
      operations: r.operations, max_regions: 1, editable: ["address", "size", "operations"],
      backends: { eeprom: "UNSUPPORTED", otp: "UNSUPPORTED", option_bytes: "UNSUPPORTED" } },
    provider_settings: { swd_clock_hz: { type: "integer", unit: "Hz", minimum: 1000, maximum: 12_500_000,
      multiple_of: 1000, default: null, provider_range: { minimum: 1000, maximum: 12_500_000 },
      manufacturer_limit: null, route_value: null, editable: true },
      ...(options.programmingSettings ? {
        programming_pacing_us: { type: "integer", unit: "us", minimum: 0, maximum: 1_000_000, multiple_of: 1, default: 0, write_bytes: 2,
          route_value: null, manufacturer_reference: { program_time_us: { min: 40, typical: 52.5, max: 70 },
            conditions: "16-bit programming, TA -40 to +105 C", source: "ST DS5319 Rev 20, Table 28" } },
        busy_check_enable: { type: "boolean", default: true, route_value: null },
        program_unit_timeout_ms: { type: "integer", unit: "ms", minimum: 1, maximum: 1000, multiple_of: 1, default: 100, route_value: null,
          manufacturer_reference: { longest_ms: 0.07, conditions: "16-bit programming, TA -40 to +105 C", source: "ST DS5319 Rev 20, Table 28" } },
        erase_unit_timeout_ms: { type: "integer", unit: "ms", minimum: 1, maximum: 2000, multiple_of: 1, default: 200, route_value: null,
          manufacturer_reference: { longest_ms: 40, conditions: "page (1 KB) erase, TA -40 to +105 C", source: "ST DS5319 Rev 20, Table 28" } },
        busy_polling_interval_us: { type: "integer", unit: "us", minimum: 0, maximum: 1000, multiple_of: 1, default: 0, route_value: null } } : {}) },
    parameters: options.programmingSettings ? [{ name: "programming_pacing_us", state: "CONFIGURABLE" },
      { name: "wait_retry_limit", state: "READ_ONLY", value: 64, unit: "retries" },
      { name: "job_timeout", state: "CONFIGURABLE", value: 180, unit: "s", minimum: 10, maximum: 300 },
      { name: "hardware_watchdog", state: "NOT_IMPLEMENTED" }]
      : [{ name: "programming_pacing_us", state: "PROVIDER_MANAGED" }],
    read_only_settings: { target_config: r.target_config },
    completion: { policies: ["NO_RESET", "RESET_HALT", "RESET_RUN"], default: "NO_RESET", route_permitted: ["NO_RESET"] },
    power_sources: { external: "SUPPORTED", ppu: "UNSUPPORTED", fixture: "UNSUPPORTED" },
  });
  const electrical = {
    manufacturer: { state: "RESOLVED", manufacturer_baseline_id: "stm32f103c8t6-manufacturer-only-v1",
      sha256: sha("3"), icpn: "STM32F103C8T6", operating_vdd_v: { min: 2.0, max: 3.6 },
      programming: { vdd_programming_v: { min: 2.0, max: 3.6 } } },
    reference: null, requested: { power_source: "external" },
    site_hardware: Object.fromEntries(["programmable_vdd", "programmable_vpp", "current_limit",
      "voltage_current_measurement", "hardware_nrst", "boot_control", "pin_matrix"]
      .map(name => [name, { state: "UNSUPPORTED", reason: "no Site hardware adapter in this release" }])),
    electrical_compatibility: "NOT_EVALUATED", measurement: "NOT_MEASURED",
  };
  const builtinOf = (r: ReturnType<typeof operationsRoute>) => ({
    kind: "builtin", profile_id: null, display_name: `Built-in · ${r.route_id}`, exact_icpn: r.icpn,
    base_route_id: r.route_id, revision: null, snapshot_sha256: sha("c"), status: "VALID", errors: [],
    profile: {
      schema: "plasma.programming-profile.v2",
      identity: { profile_id: r.profile, part_number: r.icpn, manufacturer_icpn: r.icpn },
      provider: { id: r.provider, settings: {} },
      memory: { regions: [{ id: "flash", address: r.flash_base, size: r.flash_size, erase_unit: 1024,
        program_unit: 1024, operations: r.operations }] },
      workflows: { programming: { steps: [{ id: "programming", type: "provider.execute", procedure: "programming" }] },
        read: { steps: [{ id: "read", type: "provider.execute", procedure: "read" }] } },
      completion: { permitted: ["NO_RESET"] }, hardware: { power_source: "external" },
    },
    constraints: constraintsOf(r), electrical,
    ...(options.configs && !r.route_id.startsWith("customer.") ? { official: { evidence: { level: "L3", basis: "DIRECT_HIL", configuration_id: "c8t6-test" } },
      job: { fpga_package_sha256: IMAGE_A.fpga_package_sha256, operations: ["erase", "program", "verify"], target_finalization: "NO_RESET", retry_limit: 0 } } : {}),
  });
  const effectiveOf = (settings: Record<string, unknown>) => {
    const pacing = Number(settings.programming_pacing_us ?? 0);
    if (!("programming_pacing_us" in settings || "busy_check_enable" in settings)) return null;
    const check = settings.busy_check_enable !== false || pacing === 0;
    return { pacing_us: pacing, busy_check: check, risks: check ? [] : ["BUSY_CHECK_OFF",
      ...(pacing < 70 ? ["PACING_BELOW_MANUFACTURER_PROGRAM_TIME"] : [])] };
  };
  const profileSha = (document: unknown) => createHash("sha256").update(JSON.stringify(document)).digest("hex");
  await page.route(/\/api\/manager\/programming\/profiles(\/[0-9a-f]{32})?(\?|$)/, async (r: Route) => {
    const url = new URL(r.request().url());
    const id = url.pathname.split("/")[5] ?? null;
    const method = r.request().method();
    if (method === "GET" && id === null) {
      const icpn = url.searchParams.get("icpn");
      return r.fulfill(json({ ok: true, icpn,
        builtin: profileRoutes.filter(item => item.icpn === icpn).map(builtinOf),
        profiles: [...userProfiles.values()].filter(item => item.exact_icpn === icpn) }));
    }
    const body = method === "GET" || method === "DELETE" ? {} : r.request().postDataJSON() as Record<string, unknown>;
    if (method === "POST" || method === "PUT") {
      const current = id ? userProfiles.get(id) : null;
      if (options.profileConflict || (id && (!current || current.revision !== body.revision))) {
        return r.fulfill(json({ ok: false, error: { code: "profile_revision_conflict", message: "the Profile changed since it was read; reload it" } }, 409));
      }
      const base = profileRoutes.find(item => item.route_id === body.base_route_id)!;
      const profileId = id ?? hex32(0xa0000 + userProfiles.size + 1);
      const saved = { ...builtinOf(base), kind: "user", profile_id: profileId,
        display_name: body.display_name, revision: current ? Number(current.revision) + 1 : 1,
        profile: body.profile, snapshot_sha256: profileSha(body.profile), job: body.job ?? null, official: null,
        effective_programming: effectiveOf(body.profile.provider.settings) };
      userProfiles.set(profileId, saved);
      return r.fulfill(json({ ok: true, profile: saved }, id ? 200 : 201));
    }
    if (method === "DELETE" && id) {
      userProfiles.delete(id);
      return r.fulfill(json({ ok: true, profile_id: id, deleted: true }));
    }
    return r.fulfill(json({ ok: true, profile: id ? userProfiles.get(id) : null }));
  });
  // A Project file of this mock is JSON; the real one is a Bundle v3 with project.json.
  await page.route(/\/api\/manager\/programming\/fpga-images$/, r => r.fulfill(json({ ok: true, fpga_images: options.configs ? [IMAGE_A,
    { ...IMAGE_A, fpga_package_sha256: sha("8"), image_id: "other-board", target: { ...IMAGE_A.target, platform: "other" } }] : [] })));
  await page.route(/\/api\/manager\/programming\/projects(\/open)?\?ppu_alias=[^&]+$/, r => {
    const body = r.request().postDataJSON() as Record<string, never>;
    counters.projects.push(body);
    if (options.projectError) return r.fulfill(json({ ok: false, error: options.projectError }, 409));
    const read = (text: string) => JSON.parse(Buffer.from(text, "base64").toString());
    if (body.project_base64) return r.fulfill(json({ ok: true, project: read(body.project_base64) }));
    const config = body.config as Record<string, string>;
    const bytes = Buffer.from(String(body.image_base64), "base64");
    const firmware = { filename: body.image_filename, sha256: createHash("sha256").update(bytes).digest("hex"), size: bytes.length };
    const saved = config.profile_id ? userProfiles.get(config.profile_id)! : builtinOf(profileRoutes[0]);
    const base = config.project_base64 ? read(config.project_base64) : {
      icpn: body.icpn, job: saved.job, effective_programming: (saved as Record<string, unknown>).effective_programming ?? null,
      config: config.profile_id ? { kind: "customer", profile_id: config.profile_id, revision: config.revision, display_name: saved.display_name }
        : { kind: "official", route_id: saved.base_route_id },
      qualification: config.profile_id ? "CUSTOMER / NOT QUALIFIED" : "OFFICIAL",
      route: { route_id: saved.base_route_id, route_sha256: sha("d") }, fpga_image: IMAGE_A, programmer: null };
    const view = { ...base, programming_image: firmware };
    view.project_id = createHash("sha256").update(JSON.stringify(view)).digest("hex");
    return r.fulfill(json({ ok: true, project: view, project_base64: Buffer.from(JSON.stringify(view)).toString("base64") }));
  });
  await page.route(/\/api\/manager\/programming\/history\?/, r => {
    const query = new URL(r.request().url()).searchParams, all = options.history ?? [];
    const offset = Number(query.get("offset") ?? 0), records = all.slice(offset, offset + Number(query.get("limit") ?? 100));
    return r.fulfill(json({ ok: true, offset, next_offset: offset + records.length, total: all.length, records }));
  });
  await page.route(/\/bootstrap\/programming\/routes$/, r => r.fulfill(options.routesStatus
    ? json({ ok: false, error: { code: "programming_routes_unavailable", message: "Programming Routes are unavailable: ROUTE_ROOT_UNAVAILABLE" } }, options.routesStatus)
    : json({ ok: true, routes: options.routes ?? [operationsRoute()],
      ...(options.customerRoutes ? { customer_routes: options.customerRoutes } : {}) })));

  function makePlan(alias: string, body: Record<string, unknown>, attempt: number) {
    const siteId = Number(body.site_id);
    const script = options.script?.(alias, siteId, attempt) ?? {};
    if (script.planError) return { error: script.planError, status: script.planStatus ?? 422 };
    sequence += 1;
    const planId = hex32(sequence);
    // One programming Job carries `operations`; read carries a single `operation`.
    const operations = Array.isArray(body.operations) ? body.operations as string[] : null;
    const kind = operations ? "programming" : String(body.operation);
    const hasImage = "bundle_base64" in body || "image_base64" in body;
    const source = "bundle_base64" in body ? "bundle" : hasImage ? "image" : "range";
    const bytes = hasImage ? Buffer.from(String(body.bundle_base64 ?? body.image_base64), "base64") : Buffer.alloc(0);
    const digest = createHash("sha256").update(bytes).digest("hex");
    const range = hasImage ? { address: 134217728, length: bytes.length }
      : { address: Number(body.address), length: Number(body.length) };
    const activation = script.activationRequired ?? false;
    const ppu = ppus.find(item => item.alias === alias);
    const planRoute = operationsRoute();
    const payload = {
      schema: "plasma.manager.bundle-programming-plan.v3", plan_id: planId, ppu_alias: alias, site_id: siteId,
      operation: kind, operations, source, route: planRoute,
      bundle: hasImage ? { archive_sha256: source === "bundle" ? digest : sha("a"), archive_size: bytes.length, bundle_name: "bundle",
        provider: planRoute.provider, profile: planRoute.profile, asset_package_id: "fw",
        image_filename: "image.bin", image_sha256: source === "bundle" ? sha("5") : digest, image_size: bytes.length, icpn: "STM32F103C8T6" } : null,
      resource: { resource_set_sha256: RESOURCE_SHA, reuse: !activation,
        ppu_reported: { state: "VERIFIED", asset_set_sha256: ACTIVE_SET_SHA, generation: 3,
          resource_set_sha256: activation ? sha("7") : RESOURCE_SHA } },
      image_asset: hasImage ? { image_asset_sha256: sha("6"), sha256: source === "bundle" ? sha("5") : digest, size: bytes.length,
        load_address: 134217728, format: "binary" } : null,
      job_binding: { operation: kind, ...(operations ? { operations } : {}), range,
        image_asset_sha256: hasImage ? sha("6") : null, resource_set_sha256: RESOURCE_SHA, ppu_id: ppu?.ppuId, site_id: siteId },
      // Binding identity is unique per (PPU, Site, plan): never shared.
      job_binding_sha256: `${alias}-site${siteId}-plan${sequence}`.padEnd(64, "0").slice(0, 64),
      active_asset_set: { state: "ACTIVE", asset_set_sha256: ACTIVE_SET_SHA },
      activation_required: activation, fpga_load: false,
      steps: [...(activation ? ["B1_UPLOAD", "B2_ADMIT", "B3_ACTIVATE"] : ["RESOURCE_REUSE"]), `${kind.toUpperCase()}_JOB`, "VERIFY_RECEIPT"],
      catalog_gate: "NOT_USED", confirm_required: "PROGRAM",
    };
    plans.set(planId, { alias, siteId, body, script, payload });
    startRecords.set(planId, { alias, kind: "run", state: "ISSUED", siteId, operation: kind, operations,
      bindingSha: payload.job_binding_sha256, runId: null, batchId: null });
    return { payload };
  }

  // U2: the single plan + run retired; `legacyRequests` reports any call to them.
  await page.route(/\/bootstrap\/programming\/(plans|runs)$/, async (r: Route) => {
    await r.fulfill(json({ ok: false, error: { code: "programming_route_retired", message: "retired" } }, 410));
  });

  /** What the Manager adds to a PASS. */
  function resultNote(operations: string[] | null) {
    return [options.truncation ? "TRUNCATED" : null,
      operations?.includes("program") && !operations.includes("verify") ? "VERIFY NOT_PERFORMED" : null].filter(Boolean).join(", ") || null;
  }

  function runRecord(runId: string) {
    const state = runs.get(runId)!;
    const planned = plans.get(state.planId)!;
    const script = planned.script;
    const finished = state.polls > (script.runningPolls ?? 1);
    const cut = options.truncation;
    const refused = cut != null && state.approval !== cut.plan_sha256;
    const outcome = finished ? refused ? "BLOCKED" as const : script.outcome ?? "PASS" : null;
    const activation = Boolean(planned.payload.activation_required);
    const asset = planned.payload.image_asset as { sha256: string; size: number } | null;
    const imageSha = asset?.sha256 ?? null;
    const size = asset?.size ?? null;
    const kind = String(planned.payload.operation);
    const operations = planned.payload.operations as string[] | null;
    const range = (planned.payload.job_binding as { range: { address: number; length: number } }).range;
    const readback = script.readbackOk === false ? sha("0") : imageSha;
    const expectedSteps: Record<string, Record<string, unknown>> = {};
    if (operations?.includes("erase")) {
      expectedSteps.erase = { erase_address: range.address, erase_length: Math.ceil(range.length / 1024) * 1024,
        ...(operations.length === 1 ? { blank_verified: true, bytes_verified: range.length } : {}) };
    }
    if (operations?.includes("program")) expectedSteps.program = { write_address: range.address, bytes_written: range.length, image_sha256: imageSha };
    if (operations?.includes("verify")) expectedSteps.verify = { verify_address: range.address, bytes_verified: range.length, readback_sha256: imageSha };
    const observedSteps: Record<string, Record<string, unknown>> = { ...expectedSteps,
      ...(expectedSteps.verify ? { verify: { ...expectedSteps.verify, readback_sha256: readback } } : {}) };
    const verifies = Boolean(operations?.includes("verify"));
    const hexed = options.hexSections;
    const decoded = hexed?.reduce((total, item) => total + item.length, 0) ?? null;
    if (hexed && verifies) observedSteps.verify = expectedSteps.verify = {
      verify_ranges: hexed.map(item => [item.address, item.length]), bytes_verified: decoded,
      readback_sha256s: hexed.map(item => item.sha256) };
    const note = resultNote(operations);
    const readSha = createHash("sha256").update(flashBytes(range.address, range.length)).digest("hex");
    const jobId = `job-${planned.alias}-site${planned.siteId}-${state.planId.slice(-4)}`;
    const selectedStages = (operations ?? []).filter(stage => stage !== "read");
    const terminalStage = outcome === "FAIL" ? "failed" : "completed";
    const stageTransitions = selectedStages.flatMap((stage, index) => [
      { stage, state: "started", order: index * 2 + 1 },
      ...(finished || script.fastStages || index < selectedStages.length - 1
        ? [{ stage, state: finished && index === selectedStages.length - 1 ? terminalStage : "completed", order: index * 2 + 2 }]
        : []),
    ]);
    const visibleTransitions = finished || script.fastStages
      ? stageTransitions : stageTransitions.filter(item => item.order <= Math.max(1, selectedStages.length * 2 - 1));
    const stageEvents = visibleTransitions.map((item, index) => ({
      job_id: jobId, site_id: planned.siteId, session_id: `session-${jobId}`,
      attempt: 1, sequence: index + 1, stage: item.stage, state: item.state, at: "t",
    }));
    const steps = [
      { step: "PREFLIGHT", result: "PASS", at: "t" },
      ...(activation
        ? [{ step: "B1_UPLOAD", result: "PASS", at: "t" }, { step: "B2_ADMIT", result: "PASS", at: "t" }, { step: "B3_ACTIVATE", result: "PASS", at: "t" }]
        : [{ step: "RESOURCE_REUSE", result: "PPU_VERIFIED", at: "t" }]),
      { step: `${kind.toUpperCase()}_SUBMIT`, result: "ACCEPTED", at: "t" },
      ...(outcome === "PASS" || outcome === "FAIL" ? [{ step: "VERIFY_RECEIPT", result: outcome, at: "t" }] : []),
    ];
    const safeOff = script.safeOff ?? true;
    const reason = outcome === "PASS" ? null : outcome ? refused ? "TRUNCATION_REQUIRED" : script.reason ?? `${outcome}_REASON` : null;
    if (outcome && !state.logged) {
      state.logged = true;
      managerLog(outcome === "PASS" ? "INFO" : outcome === "OUTCOME_UNKNOWN" ? "ERROR" : "WARN", "PPU", "RUN.RESULT",
        words(`RUN ${runId} PPU ${planned.alias} SITE ${planned.siteId}`, outcome, reason, `JOB ${jobId}`,
          outcome === "PASS" || outcome === "FAIL" ? `SAFE_OFF ${safeOff ? "VERIFIED" : "NOT_VERIFIED"}` : null),
        { run_id: runId, ppu_alias: planned.alias, site_id: planned.siteId, outcome, reason, job_id: jobId });
    }
    return {
      schema: "plasma.manager.bundle-programming-run.v1", run_id: runId, ppu_alias: planned.alias, site_id: planned.siteId,
      plan: planned.payload, state: outcome ? "finished" : "running", outcome, reason,
      created_at: "t", updated_at: "t", steps, activation: activation ? { b3_transaction_id: "c".repeat(32) } : {},
      job: { job_id: jobId, state: outcome ? (outcome === "PASS" ? "success" : "failed") : "running", stage: kind,
        progress_percent: outcome ? 100 : 40, attempt: 1, stage_events: stageEvents },
      receipt: outcome === "PASS" || outcome === "FAIL" ? {
        schema: "plasma.manager.programming-receipt.v3", job_id: jobId, job_state: "success", operation: kind,
        ...(cut || hexed ? { image_plan: { sections: hexed ?? [], dropped: cut?.dropped ?? [] }, truncated: cut != null } : {}),
        ...(note && outcome === "PASS" ? { result_note: note } : {}),
        operations, observed_operations: operations ? script.observedOperations ?? operations : null,
        expected_steps: operations ? expectedSteps : null, observed_steps: operations ? observedSteps : null,
        range, read_output: kind === "read" ? { address: range.address, bytes: range.length, sha256: readSha,
          filename: `read-STM32F103C8T6-0x${range.address.toString(16).padStart(8, "0")}-${range.length}.bin`,
          available: outcome === "PASS" } : null,
        site_id: planned.siteId, target: "STM32F103C8T6",
        expected_image_sha256: imageSha, expected_image_size: size, observed_image_sha256: imageSha, observed_image_size: size,
        readback_sha256: verifies && !hexed ? readback : null, bytes_verified: verifies ? decoded ?? size : null,
        expected_resource_set_sha256: RESOURCE_SHA, observed_resource_set_sha256: RESOURCE_SHA,
        expected_job_binding_sha256: planned.payload.job_binding_sha256, observed_job_binding_sha256: planned.payload.job_binding_sha256,
        active_asset_set_sha256: ACTIVE_SET_SHA, resource_reuse: !activation,
        safe_off: safeOff, flash_result: "PASS", elapsed_ms: 7000,
      } : null,
      job_submission_count: 1, auto_retry: "DISABLED", acknowledged: state.acknowledged,
    };
  }

  await page.route(/\/bootstrap\/programming\/runs\/[0-9a-f]{32}$/, async (r: Route) => {
    counters.polls += 1;
    const runId = new URL(r.request().url()).pathname.split("/").pop()!;
    const state = runs.get(runId);
    if (!state || (options.archiveCompletedReceipts && options.prunedReceiptAliases?.includes(state.alias))) {
      return r.fulfill(json({ ok: false, error: { code: "programming_run_not_found", message: "not found" } }, 404));
    }
    state.polls += 1;
    const run = runRecord(runId);
    const fault = options.receiptReadFault;
    if (run.outcome && fault?.alias === state.alias) {
      if (fault.kind === "network") return r.abort("failed");
      if (fault.kind === "403" || fault.kind === "500") {
        return r.fulfill(json({ ok: false, error: { code: "receipt_read_failed", message: "injected read failure" } }, Number(fault.kind)));
      }
      if (fault.kind === "job-id") run.job.job_id = "wrong-run-job-id";
      if (fault.kind === "receipt-job-id" && run.receipt) run.receipt.job_id = "wrong-receipt-job-id";
    }
    await r.fulfill(json({ ok: true, run }));
  });
  // ---- EMode Batch: the mock Manager applies the same Retry / Stop contract
  // over a Target Set. By default it walks the Sites one at a time; with
  // `concurrentLanes` it runs them at once like the real lanes.
  type MockAttempt = { attempt: number; planId: string; runId: string; retry: Record<string, unknown> | null };
  type MockUnit = {
    alias: string; siteId: number; status: string; outcome: string | null; reason: string | null;
    failureDomain: string | null; attempts: MockAttempt[];
  };
  type MockBatch = {
    alias: string; body: Record<string, unknown>; stopRequested: boolean; startId: string | null;
    units: MockUnit[]; index: number; outcome: string | null; reason: string | null; logged?: boolean;
    lastRunId?: string;
  };
  const batches = new Map<string, MockBatch>();

  function batchSites(body: Record<string, unknown>): Array<{ alias: string; siteId: number }> {
    const targets = (body.targets ?? []) as Array<{ ppu_alias: string; site_ids: number[] }>;
    return targets.flatMap(target => target.site_ids.map(siteId => ({
      alias: target.ppu_alias, siteId: Number(siteId),
    })));
  }

  function planBodyFor(batch: MockBatch, siteId: number) {
    const { operations, operation, image_base64, image_filename, bundle_base64, address, length, icpn } = batch.body;
    return Object.fromEntries(Object.entries({
      icpn, site_id: siteId, operations, operation, image_base64, image_filename, bundle_base64, address, length,
    }).filter(([, value]) => value !== undefined));
  }

  function submitAttempt(batch: MockBatch, unit: MockUnit, planId: string) {
    const runId = hex32(0xb000 + runs.size + 1);
    runs.set(runId, { alias: unit.alias, planId, polls: 0, acknowledged: false,
      approval: batch.body.truncation_approval as string | undefined });
    unit.attempts.push({ attempt: unit.attempts.length + 1, planId, runId, retry: null });
    batch.lastRunId = runId;
    unit.status = "RUNNING";
    Object.assign(startRecords.get(planId)!, { state: "CONSUMED", runId });
    counters.starts.push({ alias: unit.alias, body: { plan_id: planId, confirm: "PROGRAM" } });
    counters.jobs.push(runRecord(runId).job.job_id);
  }

  /** Plan + submit the first attempt of the Site the walk is now on. */
  function startUnit(batch: MockBatch): boolean {
    const unit = batch.units[batch.index];
    if (!unit) return false;
    const made = makePlan(unit.alias, planBodyFor(batch, unit.siteId), 1);
    if (!made.payload) {
      // Nothing was submitted for this Site: provably BLOCKED, and the rest
      // of the Batch is untouched.
      unit.status = "BLOCKED";
      unit.outcome = "BLOCKED";
      unit.reason = String((made.error as { code?: string } | undefined)?.code ?? "programming_plan_refused");
      unit.failureDomain = "TARGET_NOT_READY";
      return nextUnit(batch);
    }
    submitAttempt(batch, unit, String(made.payload.plan_id));
    return true;
  }

  /** Move to the next Site, or finish. Returns whether a Job was submitted. */
  function nextUnit(batch: MockBatch): boolean {
    const failed = batch.units.filter(unit => unit.outcome === "FAIL").length;
    const stop = batch.body.stop_policy as { kind: string; threshold?: number } | undefined;
    batch.index += 1;
    const skip = (reason: string) => {
      for (const unit of batch.units.slice(batch.index)) {
        if (unit.outcome != null) continue;
        unit.status = "SKIPPED";
        unit.outcome = "BLOCKED";
        unit.reason = reason;
        unit.failureDomain = "TARGET_NOT_READY";
      }
      batch.index = batch.units.length;
      finish(batch, reason);
      return false;
    };
    if (batch.index >= batch.units.length) {
      finish(batch, null);
      return false;
    }
    if (batch.stopRequested) return skip("STOP_REQUESTED_NOTHING_SUBMITTED");
    if (stop?.kind === "failed_sites" && failed >= Number(stop.threshold ?? 1)) {
      return skip("STOP_POLICY_FAILED_SITES_THRESHOLD_REACHED");
    }
    // UNKNOWN latches only that PPU; other PPUs remain independently admissible.
    const held = new Set(batch.units.filter(unit => unit.outcome === "OUTCOME_UNKNOWN").map(unit => unit.alias));
    while (batch.index < batch.units.length && held.has(batch.units[batch.index].alias)) {
      const next = batch.units[batch.index];
      next.status = "SKIPPED";
      next.outcome = "BLOCKED";
      next.reason = "PPU_LATCHED_OUTCOME_UNKNOWN";
      next.failureDomain = "TARGET_TRANSACTION_UNKNOWN";
      batch.index += 1;
    }
    if (batch.index >= batch.units.length) {
      finish(batch, null);
      return false;
    }
    return startUnit(batch);
  }

  /** Worst wins: OUTCOME_UNKNOWN > FAIL > PARTIAL > PASS; BLOCKED ran nothing. */
  function finish(batch: MockBatch, reason: string | null) {
    const outcomes = batch.units.map(unit => unit.outcome);
    const executed = outcomes.filter(outcome => outcome === "PASS" || outcome === "FAIL"
      || outcome === "OUTCOME_UNKNOWN");
    batch.outcome = outcomes.includes("OUTCOME_UNKNOWN") ? "OUTCOME_UNKNOWN"
      : outcomes.includes("FAIL") ? "FAIL"
      : !executed.length ? "BLOCKED"
      : executed.length < outcomes.length ? "PARTIAL"
      : "PASS";
    batch.reason = reason
      ?? batch.units.find(unit => unit.outcome !== "PASS" && unit.reason)?.reason
      ?? null;
  }

  function advance(batch: MockBatch) {
    if (batch.outcome) return;
    if (options.concurrentLanes) {
      // Every lane advances on its own; the Batch ends when every Site has.
      for (const unit of batch.units) {
        if (unit.outcome == null && unit.attempts.length) advanceUnit(batch, unit, () => {});
      }
      if (batch.units.every(unit => unit.outcome != null)) finish(batch, null);
      return;
    }
    const unit = batch.units[batch.index];
    if (!unit || !unit.attempts.length) return;
    advanceUnit(batch, unit, () => nextUnit(batch));
  }

  function advanceUnit(batch: MockBatch, unit: MockUnit, done: () => void) {
    const last = unit.attempts[unit.attempts.length - 1];
    runs.get(last.runId)!.polls += 1;
    const run = runRecord(last.runId);
    if (!run.outcome) return;
    if (run.outcome !== "FAIL") {
      unit.status = run.outcome === "OUTCOME_UNKNOWN" ? "UNKNOWN" : "COMPLETED";
      unit.outcome = run.outcome;
      unit.reason = run.reason;
      if (run.outcome === "OUTCOME_UNKNOWN") unit.failureDomain = "TARGET_TRANSACTION_UNKNOWN";
      done();
      return;
    }
    const retryLimit = Number(batch.body.retry_limit ?? 0);
    const stop = batch.body.stop_policy as { kind: string; threshold?: number } | undefined;
    const eligible = run.receipt?.safe_off === true;
    const why = eligible ? "DEFINITE_FAIL_SAFE_OFF_VERIFIED" : "SAFE_OFF_NOT_VERIFIED";
    const failedBefore = batch.units.filter(item => item.outcome === "FAIL").length;
    let final: string | null;
    if (last.attempt > retryLimit) final = retryLimit ? "RETRY_LIMIT_EXHAUSTED" : run.reason;
    else if (!eligible) final = `RETRY_NOT_ELIGIBLE_${why}`;
    else if (stop?.kind === "failed_sites" && failedBefore + 1 >= Number(stop.threshold ?? 1)) {
      final = "STOP_POLICY_FAILED_SITES_THRESHOLD_REACHED";
    }
    else if (batch.stopRequested) final = "STOP_REQUESTED_NO_FURTHER_ATTEMPT";
    else final = null;
    last.retry = { eligible, reason: why, decision: final === null ? "RETRY" : "NO_RETRY" };
    if (final !== null) {
      unit.status = "COMPLETED";
      unit.outcome = "FAIL";
      unit.reason = final;
      done();
      return;
    }
    const made = makePlan(unit.alias, planBodyFor(batch, unit.siteId), last.attempt + 1);
    submitAttempt(batch, unit, String(made.payload!.plan_id));
  }

  function batchRecord(batchId: string) {
    const batch = batches.get(batchId)!;
    const attemptsOf = (unit: MockUnit) => unit.attempts.map(item => {
      const run = runRecord(item.runId);
      return { attempt: item.attempt,
        job_key: { batch_id: batchId, ppu_alias: unit.alias, site_id: unit.siteId, attempt: item.attempt },
        plan_id: item.planId, run_id: item.runId, job_id: run.job.job_id,
        job_binding_sha256: plans.get(item.planId)!.payload.job_binding_sha256,
        state: run.outcome ? "finished" : "running", outcome: run.outcome, reason: run.reason,
        safe_off: run.receipt?.safe_off ?? null, retry: item.retry,
        ...(runs.get(item.runId)!.acknowledged ? { acknowledged: true } : {}) };
    });
    const progressOf = (unit: MockUnit) => {
      const latest = unit.attempts[unit.attempts.length - 1];
      if (!latest) return null;
      const job = runRecord(latest.runId).job;
      return { attempt: latest.attempt, run_id: latest.runId, job_id: job.job_id, job_state: job.state,
        stage: job.stage, progress_percent: job.progress_percent,
        job_attempt: job.attempt, stage_events: job.stage_events };
    };
    const units = batch.units.map(unit => ({
      ppu_alias: unit.alias, site_id: unit.siteId, status: unit.status, outcome: unit.outcome,
      reason: unit.reason, failure_domain: unit.failureDomain, attempts: attemptsOf(unit),
      ...(options.unitProgress === false ? {} : { progress: progressOf(unit) }),
    }));
    const attempts = units.flatMap(unit => unit.attempts);
    const running = batch.units[batch.index] ?? batch.units[batch.units.length - 1];
    const last = options.concurrentLanes && batch.lastRunId
      ? { runId: batch.lastRunId }
      : running?.attempts[running.attempts.length - 1]
        ?? [...batch.units].reverse().flatMap(unit => unit.attempts).slice(-1)[0];
    const outcomes = units.map(unit => unit.outcome);
    if (batch.outcome && !batch.logged) {
      batch.logged = true;
      for (const unit of batch.units) {
        managerLog(unit.outcome === "PASS" ? "INFO" : "WARN", "PPU", "SITE.ENDED",
          words(`BATCH ${batchId} PPU ${unit.alias} SITE ${unit.siteId}`, unit.outcome, unit.reason, unit.failureDomain,
            `ATTEMPTS ${unit.attempts.length}`), { batch_id: batchId, ppu_alias: unit.alias, site_id: unit.siteId });
      }
      managerLog(batch.outcome === "PASS" ? "INFO" : "WARN", "DAT", "BATCH.FINISHED",
        words(`BATCH ${batchId}`, batch.outcome, batch.reason, `SITES ${outcomes.length}`,
          ...["PASS", "FAIL", "PARTIAL", "BLOCKED", "OUTCOME_UNKNOWN"].map(name =>
            outcomes.filter(outcome => outcome === name).length ? `${name} ${outcomes.filter(outcome => outcome === name).length}` : null)),
        { batch_id: batchId, outcome: batch.outcome, reason: batch.reason });
    }
    const record: Record<string, unknown> = {
      schema: "plasma.manager.programming-batch.v1", batch_id: batchId, start_id: batch.startId,
      targets: batch.body.targets, units,
      ppu_class: ppus.find(ppu => ppu.alias === batch.alias)?.ppuClass ?? "physical",
      // A Read Memory Batch (U2) carries `operation: "read"` and no operations list.
      ...(batch.body.route_id ? { customer_route: { route_id: options.answeredRoute ?? batch.body.route_id, route_sha256: options.answeredRouteSha ?? sha("d"),
        qualification: "CUSTOMER / NOT QUALIFIED" } } : {}),
      ...(batch.body.recorded as object | undefined),
      ...(batch.body.truncation_approval ? { truncation_approval: batch.body.truncation_approval } : {}),
      ...(options.truncation && batch.outcome ? { truncation: { ...options.truncation,
        accepted: batch.body.truncation_approval === options.truncation.plan_sha256 } } : {}),
      ...(batch.outcome === "PASS" && resultNote(batch.body.operations as string[] | null)
        ? { result_note: resultNote(batch.body.operations as string[] | null) } : {}),
      icpn: batch.body.icpn ?? "STM32F103C8T6", operations: batch.body.operations ?? null, operation: batch.body.operation ?? null,
      source: "bundle_base64" in batch.body ? "bundle" : "image_base64" in batch.body ? "image" : "range",
      policy: { repeat: 1, retry_limit: Number(batch.body.retry_limit ?? 0), stop_policy: batch.body.stop_policy ?? { kind: "never" } },
      started_at: options.batchTiming?.startedAt ?? "2026-11-16T12:00:00+00:00",
      finished_at: batch.outcome ? (options.batchTiming?.finishedAt ?? "2026-11-16T12:00:16+00:00") : null,
      state: batch.outcome ? "finished" : "running",
      execution_status: batch.outcome ? (batch.stopRequested ? "STOPPED" : "COMPLETED") : "RUNNING",
      outcome: batch.outcome, reason: batch.reason, failure_domain: null,
      stop_requested: batch.stopRequested, attempts, current_run: last ? runRecord(last.runId) : null,
      counts: {
        pass: outcomes.filter(outcome => outcome === "PASS").length,
        fail: outcomes.filter(outcome => outcome === "FAIL").length,
        blocked: outcomes.filter(outcome => outcome === "BLOCKED").length,
        unknown: outcomes.filter(outcome => outcome === "OUTCOME_UNKNOWN").length,
        sites: units.length, attempts: attempts.length,
      },
      auto_retry: "DISABLED",
    };
    if (options.archiveCompletedReceipts && batch.outcome) {
      record.units = units.map(unit => {
        const last = unit.attempts.at(-1);
        const run = last ? runRecord(last.run_id) : null;
        const receipt = run?.receipt;
        const settled = unit.outcome === "PASS" || unit.outcome === "FAIL";
        if (!settled || !run || !receipt) return unit;
        return { ...unit, attempts: [], progress: null, cycle: {
          planned: 1, index: 1, cycle_id: run.run_id, state: "ENDED", disposition: "COMPLETED",
          settled: 1, pass: unit.outcome === "PASS" ? 1 : 0, fail: unit.outcome === "FAIL" ? 1 : 0,
          retry_attempts: Math.max(0, unit.attempts.length - 1), attempts: unit.attempts.length,
          remaining: 0, continue_seq: 0, continued_seq: 0, wait_reason: null,
          last: { cycle_index: 1, cycle_id: run.run_id, outcome: unit.outcome,
            reason: unit.reason, attempts: unit.attempts.length, settled_at: "t",
            receipt: { run_id: run.run_id, job_id: receipt.job_id, job_state: receipt.job_state,
              flash_result: receipt.flash_result, safe_off: receipt.safe_off,
              job_binding_confirmed: true, job_binding_sha256: receipt.observed_job_binding_sha256,
              resource_set_sha256: receipt.observed_resource_set_sha256,
              readback_sha256: receipt.readback_sha256, bytes_verified: receipt.bytes_verified,
              ...(receipt.result_note ? { result_note: receipt.result_note } : {}),
              ...(options.hexSections && receipt.bytes_verified != null ? { verified_sections: options.hexSections } : {}) } },
        } };
      });
      record.attempts = [];
      record.current_run = null;
    }
    // The projection a single-Site Batch has always carried.
    if (units.length === 1) {
      record.ppu_alias = units[0].ppu_alias;
      record.site_id = units[0].site_id;
    }
    return record;
  }

  // The canonical Manager-owned Batch resource: not under a PPU (ADR 5.8).
  await page.route(/\/api\/manager\/programming\/batches$/, async (r: Route) => {
    const sent = r.request().postDataJSON() as Record<string, unknown>;
    const targets = (sent.targets ?? []) as Array<{ ppu_alias: string; site_ids: number[] }>;
    const alias = targets[0]?.ppu_alias ?? "";
    counters.batches.push({ alias, body: sent });
    // As the Manager: the file or the Official Config stands for one exact request.
    const project = sent.project_base64 ? JSON.parse(Buffer.from(String(sent.project_base64), "base64").toString()) : null;
    const chosen = project?.job ?? (sent.quick ? (builtinOf(profileRoutes[0]) as Record<string, unknown>).job : null);
    const body: Record<string, unknown> = chosen ? { ...sent, icpn: project?.icpn ?? sent.icpn, operations: chosen.operations, retry_limit: chosen.retry_limit,
      image_base64: sent.image_base64 ?? FIRMWARE.toString("base64"), image_filename: project?.programming_image.filename ?? sent.image_filename,
      ...(project?.route.route_id.startsWith("customer.") ? project.route : {}),
      recorded: project ? { project: { project_id: options.answeredProject ?? project.project_id, filename: sent.project_filename, qualification: project.qualification } }
        : { quick_programming: { qualification: "OFFICIAL" } } } : sent;
    // A Batch request carries the plan inputs; the Manager plans PER SITE, so
    // the plan counter records the body the first Site is planned with.
    counters.plans.push({ alias, body: planBodyFor({ alias, body } as MockBatch, batchSites(body)[0].siteId) });
    if (options.batchStatus) {
      return r.fulfill(json({ ok: false, error: options.batchError ?? { code: "manager_unavailable", message: "Manager unavailable" } }, options.batchStatus));
    }
    const startId = "start_id" in body ? String(body.start_id) : null;
    // The canonical resource REQUIRES a Manager-issued start (ADR 5.3).
    if (startId === null) {
      return r.fulfill(json({ ok: false, error: { code: "invalid_request", message: "a Batch requires a Manager-issued start_id; obtain one first" } }, 400));
    }
    if (!pendingBatchStarts.has(startId)) {
      return r.fulfill(json({ ok: false, error: { code: "programming_start_not_startable", message: "this start ID is unknown, was already used, was voided or expired; nothing was started" } }, 409));
    }
    const sites = batchSites(body);
    const first = makePlan(sites[0].alias, planBodyFor({ alias, body } as MockBatch, sites[0].siteId), 1);
    if (!first.payload) return r.fulfill(json({ ok: false, error: first.error }, first.status));
    const planned = plans.get(String(first.payload.plan_id))!;
    if (planned.script.startError) {
      counters.starts.push({ alias, body: { plan_id: first.payload.plan_id, confirm: "PROGRAM" } });
      return r.fulfill(json({ ok: false, error: planned.script.startError }, planned.script.startStatus ?? 409));
    }
    const batchId = hex32(0xba000 + batches.size + 1);
    const batch: MockBatch = {
      alias, body, stopRequested: false, startId, index: 0, outcome: null, reason: null,
      units: sites.map(({ alias: targetAlias, siteId }) => ({
        alias: targetAlias, siteId, status: "NOT_RUN", outcome: null, reason: null, failureDomain: null, attempts: [],
      })),
    };
    pendingBatchStarts.delete(startId);
    Object.assign(startRecords.get(startId)!, {
      state: "CONSUMED", batchId, alias, targets: body.targets,
      siteId: sites.length === 1 ? sites[0].siteId : null,
      // A Read Memory Batch is admitted as "read" (U2).
      operation: body.operation ?? "programming",
    });
    batches.set(batchId, batch);
    // B0, as the Manager writes it (programming_batch._policy_detail).
    const stopPolicy = body.stop_policy as { kind?: string; threshold?: number } | undefined;
    managerLog("INFO", "USR", "BATCH.ACCEPTED", words(`BATCH ${batchId} ACCEPTED ${sites.length} Sites`,
      body.operation, `ICPN ${body.icpn}`, `REPEAT ${body.repeat ?? 1}`, `RETRY ${body.retry_limit ?? 0}`,
      (stopPolicy?.kind ?? "never") === "never" ? "STOP never" : `STOP after ${stopPolicy?.threshold} failed Sites`),
    { batch_id: batchId, start_id: startId, targets: body.targets });
    submitAttempt(batch, batch.units[0], String(first.payload.plan_id));
    if (options.concurrentLanes) {
      for (const unit of batch.units.slice(1)) {
        const made = makePlan(unit.alias, planBodyFor(batch, unit.siteId), 1);
        if (made.payload) {
          submitAttempt(batch, unit, String(made.payload.plan_id));
        } else {
          unit.status = "BLOCKED";
          unit.outcome = "BLOCKED";
          unit.reason = "programming_plan_refused";
          unit.failureDomain = "TARGET_NOT_READY";
        }
      }
    }
    if (options.batchLost || planned.script.startLost) {
      return r.fulfill(json({ ok: false, error: { code: "manager_unavailable", message: "Manager unavailable" } }, 504));
    }
    await r.fulfill(json({ ok: true, batch: batchRecord(batchId) }, 202));
  });
  await page.route(/\/api\/manager\/programming\/batches\/[0-9a-f]{32}$/, async (r: Route) => {
    counters.polls += 1;
    const batchId = new URL(r.request().url()).pathname.split("/").pop()!;
    const batch = batches.get(batchId)!;
    advance(batch);
    if (batch.outcome && options.receiptBatchReadStatus) {
      return r.fulfill(json({ ok: false, error: { code: "batch_read_failed", message: "injected read failure" } }, options.receiptBatchReadStatus));
    }
    await r.fulfill(json({ ok: true, batch: batchRecord(batchId) }));
  });
  await page.route(/\/api\/manager\/programming\/batches\/[0-9a-f]{32}\/stop$/, async (r: Route) => {
    const batchId = new URL(r.request().url()).pathname.split("/").slice(-2)[0];
    counters.stops.push(JSON.stringify(r.request().postDataJSON()));
    const batch = batches.get(batchId)!;
    if (!batch.outcome) batch.stopRequested = true;
    if (options.stopLost) {
      await r.fulfill(json({ ok: false, error: { code: "manager_unavailable", message: "Network connection lost" } }, 503));
      return;
    }
    await r.fulfill(json({ ok: true, batch: batchRecord(batchId) }));
  });

  await page.route(/\/bootstrap\/programming\/runs\/[0-9a-f]{32}\/output$/, async (r: Route) => {
    const runId = new URL(r.request().url()).pathname.split("/").slice(-2)[0];
    counters.downloads.push(runId);
    const planned = plans.get(runs.get(runId)!.planId)!;
    if (planned.script.readDownloadStatus) {
      return r.fulfill(json({ ok: false, error: { code: "read_output_unavailable", message: "the Read Memory output is no longer retained; read again" } },
        planned.script.readDownloadStatus));
    }
    const range = (planned.payload.job_binding as { range: { address: number; length: number } }).range;
    const data = flashBytes(range.address, range.length);
    if (planned.script.readTamper) data[0] ^= 0xff;
    await r.fulfill({ status: 200, contentType: "application/octet-stream", body: data });
  });
  await page.route(/\/bootstrap\/programming\/runs\/[0-9a-f]{32}\/acknowledge$/, async (r: Route) => {
    counters.acks += 1;
    const runId = new URL(r.request().url()).pathname.split("/").slice(-2)[0];
    const state = runs.get(runId)!;
    state.acknowledged = true;
    managerLog("WARN", "USR", "RUN.UNKNOWN_ACKNOWLEDGED", `RUN ${runId} PPU ${state.alias} SITE ${plans.get(state.planId)!.siteId} OUTCOME_UNKNOWN acknowledged`,
      { run_id: runId, ppu_alias: state.alias });
    await r.fulfill(json({ ok: true, run: runRecord(runId) }));
  });

  // The open UNKNOWN runs of every Batch (#1857): the list asks no PPU, one run does.
  await page.route(/\/api\/manager\/programming\/unknown-runs(?:\/[0-9a-f]{32})?$/, async (r: Route) => {
    const wanted = /([0-9a-f]{32})$/.exec(new URL(r.request().url()).pathname)?.[1];
    const open = [...batches.keys()].flatMap(batchId => (batchRecord(batchId).units as Array<{
      ppu_alias: string; site_id: number; outcome: string | null; reason: string | null;
      attempts: Array<{ run_id: string; job_id: string; acknowledged?: boolean }>;
    }>).filter(unit => unit.outcome === "OUTCOME_UNKNOWN" && !unit.attempts.at(-1)!.acknowledged).map(unit => ({
      run_id: unit.attempts.at(-1)!.run_id, ppu_alias: unit.ppu_alias, site_id: unit.site_id,
      ppu_class: ppus.find(ppu => ppu.alias === unit.ppu_alias)?.ppuClass ?? "physical",
      job_id: unit.attempts.at(-1)!.job_id, reason: unit.reason, batch_id: batchId,
      created_at: "2026-11-16T12:00:00+00:00", updated_at: "2026-11-16T12:00:16+00:00",
      ppu_record: null as Record<string, unknown> | null,
    })));
    if (!wanted) return r.fulfill(json({ ok: true, unknown_runs: open }));
    const run = open.find(item => item.run_id === wanted);
    if (!run) return r.fulfill(json({ ok: false, error: { code: "programming_run_not_found", message: "not found" } }, 404));
    const record = options.unknownRecord?.(run.ppu_alias, run.site_id) ?? { state: "NOT_READ", reason: "PPU_NOT_READ" };
    await r.fulfill(json({ ok: true, unknown_run: { ...run, ppu_record: record } }));
  });

  // ---- Start Outcome Reconciliation (same contract as plasma_manager.programming).
  function reconciliation(alias: string | null, startId: string): Record<string, unknown> {
    const record = startRecords.get(startId);
    const view: Record<string, unknown> = {
      schema: "plasma.manager.programming-start-reconciliation.v1", start_id: startId, ppu_alias: alias,
      kind: null, state: "OUTCOME_UNKNOWN", reason: null, outcome: null, identity: null, run: null, batch: null,
      acknowledged: null, unknown_run_id: null, expires_in_s: null, read_only: true, auto_retry: "DISABLED",
    };
    if (!record) return { ...view, reason: "START_NOT_RECORDED" };
    // The PPU is an answer here, read off the record, never asked for.
    view.ppu_alias = record.alias;
    view.kind = record.kind;
    view.identity = { ppu_alias: record.alias, site_id: record.siteId, targets: record.targets ?? null,
      ppu_id: ppus.find(item => item.alias === record.alias)?.ppuId ?? null,
      operation: record.operation, operations: record.operations, job_binding_sha256: record.bindingSha };
    if (record.state === "VOIDED") return { ...view, state: "NOT_ACCEPTED", reason: "START_VOIDED_BEFORE_ADMISSION" };
    if (record.state === "ISSUED") {
      return { ...view, state: "ACCEPTANCE_PENDING", reason: "START_STILL_ADMISSIBLE", expires_in_s: 1800 };
    }
    if (record.kind === "run") {
      const state = runs.get(record.runId!)!;
      state.polls += 1;  // the Job advances with time, not because it was asked about
      const run = runRecord(record.runId!);
      Object.assign(view, { run, outcome: run.outcome });
      if (run.outcome === null) return { ...view, state: "ACCEPTED_RUNNING", reason: "RUN_IN_PROGRESS" };
      if (run.outcome === "OUTCOME_UNKNOWN") {
        return { ...view, reason: run.reason, acknowledged: state.acknowledged, unknown_run_id: record.runId };
      }
      return { ...view, state: "TERMINAL_CONFIRMED", reason: run.reason };
    }
    const batch = batches.get(record.batchId!)!;
    advance(batch);
    const shown = batchRecord(record.batchId!) as {
      operations: unknown; outcome: string | null; reason: string | null;
      attempts: Array<{ job_binding_sha256: string }>;
      current_run: { acknowledged: boolean; outcome: string | null; run_id: string } | null;
    };
    (view.identity as Record<string, unknown>).operations = shown.operations;
    (view.identity as Record<string, unknown>).job_binding_sha256 = shown.attempts[shown.attempts.length - 1]?.job_binding_sha256 ?? null;
    Object.assign(view, { batch: shown, outcome: shown.outcome });
    if (shown.outcome === null) return { ...view, state: "ACCEPTED_RUNNING", reason: "BATCH_IN_PROGRESS" };
    if (shown.outcome === "OUTCOME_UNKNOWN") {
      const current = shown.current_run;
      return { ...view, reason: shown.reason, acknowledged: current ? current.acknowledged : null,
        unknown_run_id: current?.outcome === "OUTCOME_UNKNOWN" ? current.run_id : null };
    }
    return { ...view, state: "TERMINAL_CONFIRMED", reason: shown.reason };
  }

  // The canonical start resource: Manager-owned, issued under no PPU.
  // The BFF takes `?ppu_alias=` for its capability check; the Manager never sees it.
  await page.route(/\/api\/manager\/programming\/starts(\?|$)/, async (r: Route) => {
    if (options.issueStatus) {
      return r.fulfill(json({ ok: false, error: { code: "manager_unavailable", message: "Manager unavailable" } }, options.issueStatus));
    }
    const startId = hex32(0x5a000 + counters.issued.length + 1);
    counters.issued.push(startId);
    pendingBatchStarts.add(startId);
    startRecords.set(startId, { alias: null, kind: "batch", state: "ISSUED", siteId: null, operation: "programming",
      operations: null, bindingSha: null, runId: null, batchId: null });
    await r.fulfill(json({ ok: true, start: { start_id: startId, kind: "batch", ppu_alias: null, expires_in_s: 1800 } }));
  });
  await page.route(/\/api\/manager\/programming\/starts\/[0-9a-f]{32}$/, async (r: Route) => {
    const startId = new URL(r.request().url()).pathname.split("/").pop()!;
    counters.reconciles.push(startId);
    const view = reconciliation(startRecords.get(startId)?.alias ?? null, startId);
    const edited = options.reconcile ? options.reconcile(view) : view;
    if (typeof edited === "number") {
      return r.fulfill(json({ ok: false, error: { code: "manager_unavailable", message: "Manager unavailable" } }, edited));
    }
    await r.fulfill(json({ ok: true, reconciliation: edited }));
  });
  await page.route(/\/api\/manager\/programming\/starts\/[0-9a-f]{32}\/void(\?|$)/, async (r: Route) => {
    const startId = new URL(r.request().url()).pathname.split("/").slice(-2)[0];
    counters.voids.push(startId);
    const record = startRecords.get(startId);
    if (!record) {
      return r.fulfill(json({ ok: false, error: { code: "programming_start_not_found", message: "no start with this ID is recorded" } }, 404));
    }
    if (record.state !== "ISSUED") {
      return r.fulfill(json({ ok: false, error: { code: "programming_start_not_voidable", message: "only a start that was never admitted can be voided" } }, 409));
    }
    record.state = "VOIDED";
    pendingBatchStarts.delete(startId);
    await r.fulfill(json({ ok: true, reconciliation: reconciliation(record.alias ?? null, startId) }));
  });
  return counters;
}

/** No request may ever reach a PPU Gateway relay, the Mock provider or the Batch runtime. */
export function legacyRequests(counters: Counters): string[] {
  return counters.requests.filter(entry =>
    /\/api\/manager\/ppu\/|\/api\/engineering\/|\/api\/jobs|\/api\/batches|\/api\/status|\/api\/programming-assets|\/bootstrap\/programming\/(plans|runs)$/.test(entry));
}

// UEL-01 D1: the Console shows the Manager's own lines. Matchers for the
// summaries the Manager (and this mock) writes.
export const runResult = (outcome: string, rest = "", site = "\\d+") =>
  new RegExp(`RUN\\.RESULT RUN [0-9a-f]{32} PPU \\S+ SITE ${site} ${outcome}${rest}`);
export const batchFinished = (rest: string) => new RegExp(`BATCH\\.FINISHED BATCH [0-9a-f]{32} ${rest}`);
export const siteEnded = (site: number, rest: string) =>
  new RegExp(`SITE\\.ENDED BATCH [0-9a-f]{32} PPU \\S+ SITE ${site} ${rest}`);
