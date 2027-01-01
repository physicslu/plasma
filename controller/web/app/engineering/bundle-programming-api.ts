import { BootstrapApiError } from "./ppu-bootstrap-api";
import type { CycleHistoryPage, SafeOffState } from "../programming/batch-statistics";

// Console-driven Bundle programming (owner Gate 1, 2026-11-09; OFE-1B).
// Browser -> same-origin BFF -> Manager. The Manager resolves the
// Programming Route, compares the Resource Set the PPU itself derived from
// its Active Set, runs B1/B2/B3 only when the Resources differ and submits
// exactly one Job with the user-selected Operation and its Job Binding.
// The Browser never builds or signs a Bundle and never talks to the PPU.

export const PROGRAMMING_ACK_TOKEN = "OUTCOME_UNKNOWN_RECONCILED";

export type ProgrammingRoute = {
  route_id: string;
  target: { platform: string; board: string; fpga_part: string };
  icpn: string;
  site_interface: string;
  provider: string;
  profile: string;
  operations: string[];
  driver_abi: string;
  transport: string;
  max_image_bytes: number;
  target_config: string;
  flash_base: number;
  flash_size: number;
};

/** One customer Route by name and content. */
export type CustomerRouteReference = { route_id: string; route_sha256: string };

/** A Route a customer added on the Controller; listed for PPUs of its class only. */
export type CustomerRoute = { route_id: string; qualification: string } & (
  | (ProgrammingRoute & { status: "VALID"; route_sha256: string })
  | { status: "INVALID"; reason: string }
);

// The formal execution model is ONE programming Job that runs an ordered
// `operations` list drawn from erase -> program -> verify: every legal E/P/V
// selection (all three included) is that one Job with one Job ID, one Site
// lease, one Job Binding and one receipt. A Route Profile declares the basic
// operations it supports.
export const SEQUENCE_OPERATIONS = ["erase", "program", "verify"] as const;
export type SequenceOperation = typeof SEQUENCE_OPERATIONS[number];
// Programming carries operations[]; read is an independent Job.
export type ProgrammingOperation = "programming" | "read";

/** The list in its fixed order; null when it is empty or not a legal Job. */
export function normalizeOperations(selected: Iterable<string>): SequenceOperation[] | null {
  const chosen = new Set(selected);
  const ordered = SEQUENCE_OPERATIONS.filter(operation => chosen.has(operation));
  if (!ordered.length || ordered.length !== chosen.size) return null;
  // Verify compares the IC with the Programming Image; an IC that was only
  // erased can never equal it.
  if (ordered.length === 2 && ordered[0] === "erase" && ordered[1] === "verify") return null;
  return ordered;
}

export function operationsTakeImage(operations: readonly string[]): boolean {
  return operations.includes("program") || operations.includes("verify");
}

// One Programming Source per Image Operation: a Programming Image the Manager
// wraps in the canonical Bundle, or the user's own canonical Bundle v3.
export type BundleSource = "image" | "bundle";
// What the operator starts from. A Project file and Quick Programming (Official
// Config + Programming Image) decide every programming setting themselves (#2052).
export type ProgrammingSource = BundleSource | "project" | "quick";

export type ProgrammingPlan = {
  plan_id: string;
  ppu_alias: string;
  site_id: number;
  operation: ProgrammingOperation;
  /** The ordered list of a programming Job; null for read. */
  operations: SequenceOperation[] | null;
  source: BundleSource | "range";
  route: ProgrammingRoute;
  bundle: {
    archive_sha256: string;
    archive_size: number;
    bundle_name: string;
    provider: string;
    profile: string;
    asset_package_id: string;
    image_filename: string;
    image_sha256: string;
    image_size: number;
    icpn: string;
  } | null;
  resource: {
    resource_set_sha256: string;
    ppu_reported: {
      state: string;
      asset_set_sha256: string | null;
      generation: number | null;
      resource_set_sha256: string | null;
    };
    reuse: boolean;
  };
  image_asset: {
    image_asset_sha256: string;
    sha256: string;
    size: number;
    load_address: number;
    format: string;
  } | null;
  job_binding: {
    operation: ProgrammingOperation;
    operations?: SequenceOperation[];
    range: { address: number; length: number };
    image_asset_sha256: string | null;
    resource_set_sha256: string;
  };
  job_binding_sha256: string;
  active_asset_set: { state: string; asset_set_sha256: string | null };
  activation_required: boolean;
  fpga_load: false;
  steps: string[];
  catalog_gate: "NOT_USED";
};

export type ProgrammingRunOutcome = "PASS" | "FAIL" | "OUTCOME_UNKNOWN" | "BLOCKED";

export type TimeSyncObservation = {
  ppu_id: string | null;
  status: "SYNCED" | "CORRECTED" | "SKIPPED_BUSY" | "UNAVAILABLE"
    | "UNTRUSTED_SOURCE" | "TIMEOUT" | "FAILED" | "UNSUPPORTED";
  source: string | null;
  service: string | null;
  before_offset_ms: number | null;
  after_offset_ms: number | null;
  uncertainty_ms: number | null;
  elapsed_ms: number;
  adjustment_performed: boolean;
  warning_code: string | null;
  observed_at_utc: string;
  /** An earlier Batch of the same Work Order measured this. */
  reused?: boolean;
};

export type ProgrammingStageEvent = {
  job_id: string; site_id: number; session_id: string; attempt: number;
  sequence: number; stage: SequenceOperation;
  state: "started" | "completed" | "failed"; at: string;
  source?: "runtime_terminal";
};

export type ProgrammingRun = {
  run_id: string;
  ppu_alias: string;
  site_id: number;
  /** The Manager plan this run consumed (technical diagnostics). */
  plan?: ProgrammingPlan;
  state: string;
  outcome: ProgrammingRunOutcome | null;
  reason: string | null;
  steps: Array<{ step: string; result: string; at: string; [key: string]: unknown }>;
  activation: Record<string, unknown>;
  job: {
    job_id?: string;
    state?: string;
    stage?: string | null;
    stage_state?: string | null;
    stage_states?: Partial<Record<SequenceOperation, string>>;
    stage_events?: ProgrammingStageEvent[];
    attempt?: number | null;
    progress_percent?: number | null;
    bytes_done?: number | null;
    bytes_total?: number | null;
  } | null;
  receipt: {
    schema: "plasma.manager.programming-receipt.v3";
    job_id: string | null;
    job_state: string | null;
    operation: string | null;
    /** Planned list and the list the PPU reports it ran (programming Jobs). */
    operations: SequenceOperation[] | null;
    observed_operations: string[] | null;
    /** Per listed step: what the Manager expected and what the PPU observed. */
    expected_steps: Record<string, Record<string, unknown>> | null;
    observed_steps: Record<string, Record<string, unknown>> | null;
    range: { address: number; length: number };
    /** Read Memory only: the Manager-verified binary. */
    read_output: {
      address: number;
      bytes: number;
      sha256: string | null;
      filename: string;
      available: boolean;
    } | null;
    site_id: number | null;
    target: string;
    expected_image_sha256: string | null;
    expected_image_size: number | null;
    observed_image_sha256: string | null;
    observed_image_size: number | null;
    /** Intel HEX only: the decoded ranges the PPU wrote and the ones it dropped. */
    image_plan?: { sections: Array<{ address: number; length: number }>;
      dropped: Array<{ address: number; length: number }> } & Record<string, unknown>;
    truncated?: boolean;
    /** What a PASS does not prove, e.g. "VERIFY NOT_PERFORMED"; shown after it. */
    result_note?: string;
    /** NOT_PERFORMED: Verify was not chosen, so nothing was read back; null: no evidence of it. */
    verification?: "PERFORMED" | "NOT_PERFORMED" | null;
    provider_settings?: { effective?: Partial<Omit<EffectiveProgramming, "risks">> & Record<string, unknown> }
      & Record<string, unknown>;
    readback_sha256: string | null;
    bytes_verified: number | null;
    expected_resource_set_sha256: string;
    observed_resource_set_sha256: string | null;
    expected_job_binding_sha256: string;
    observed_job_binding_sha256: string | null;
    active_asset_set_sha256: string | null;
    resource_reuse: boolean;
    safe_off: boolean | null;
    // Where SAFE_OFF was read: the Job details (any outcome) or, for a
    // definite Site Worker FAIL, the PPU Job error. Absent on older receipts.
    safe_off_source?: "job_details" | "site_worker_failure" | "site_worker_safety" | null;
    /** The Site's end state, apart from the result (absent on older receipts). */
    safe_off_state?: SafeOffState | null;
    /** The Worker's trusted refusal class and code, when the Job was refused. */
    site_safety?: { class: string; code: string } | null;
    flash_result: string | null;
    elapsed_ms: number | null;
  } | null;
  job_submission_count: number;
  auto_retry: "DISABLED";
  acknowledged: boolean;
};

function base(alias: string): string {
  return `/api/manager/registry/${encodeURIComponent(alias)}/bootstrap/programming`;
}

/**
 * The canonical Manager-owned programming resources (ADR 5.8). A Batch and
 * the start it is admitted with are not under a PPU, because no PPU owns
 * them. The alias-scoped entry retired in PR-C.
 */
const PROGRAMMING = "/api/manager/programming";

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, {
    cache: "no-store",
    ...init,
    headers: {
      Accept: "application/json",
      ...(init?.body ? { "Content-Type": "application/json" } : {}),
    },
  });
  const payload = await response.json().catch(() => null) as
    | (T & { error?: { code?: string; message?: string } })
    | null;
  if (!response.ok || payload == null) {
    const error = payload?.error;
    throw new BootstrapApiError(
      response.status,
      error?.code ?? null,
      error?.message ?? `Programming request failed with HTTP ${response.status}`,
    );
  }
  return payload;
}

export async function getProgrammingRoutes(
  alias: string,
): Promise<{ routes: ProgrammingRoute[]; customerRoutes: CustomerRoute[] }> {
  const payload = await request<{ ok: true; routes: ProgrammingRoute[]; customer_routes?: CustomerRoute[] }>(
    `${base(alias)}/routes`);
  return { routes: payload.routes, customerRoutes: payload.customer_routes ?? [] };
}

export function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  const stride = 0x8000;
  for (let offset = 0; offset < bytes.length; offset += stride) {
    binary += String.fromCharCode(...bytes.subarray(offset, Math.min(bytes.length, offset + stride)));
  }
  return btoa(binary);
}



export async function getProgrammingRun(alias: string, runId: string): Promise<ProgrammingRun> {
  const payload = await request<{ ok: true; run: ProgrammingRun }>(`${base(alias)}/runs/${runId}`);
  return payload.run;
}

export async function acknowledgeProgrammingRun(alias: string, runId: string): Promise<ProgrammingRun> {
  const payload = await request<{ ok: true; run: ProgrammingRun }>(`${base(alias)}/runs/${runId}/acknowledge`, {
    method: "POST",
    body: JSON.stringify({ acknowledge: PROGRAMMING_ACK_TOKEN }),
  });
  return payload.run;
}

/** What the PPU recorded for a Job whose result the Manager lost. It never changes that result. */
export type UnknownRunRecord = {
  state: "RECORDED" | "NO_PROOF" | "NOT_READ";
  reason: string | null;
  job_state: string | null;
  safe_off_state: SafeOffState | null;
  receipt_sha256: string | null;
  read_at: string;
};

/** One unacknowledged OUTCOME_UNKNOWN run: it blocks its Site (#1857). */
export type UnknownRun = {
  run_id: string;
  ppu_alias: string;
  /** In the list only. */
  ppu_class?: "physical" | "mock" | "unknown";
  site_id: number;
  job_id: string | null;
  reason: string | null;
  created_at: string;
  updated_at: string;
  batch_id: string | null;
  ppu_record: UnknownRunRecord | null;
};

/** Read-only, from the Manager's memory: no PPU is asked. */
export async function getUnknownRuns(): Promise<UnknownRun[]> {
  return (await request<{ ok: true; unknown_runs: UnknownRun[] }>(`${PROGRAMMING}/unknown-runs`)).unknown_runs;
}

/** Read-only: one of them, after the Manager read its exact Receipt on the PPU. */
export async function getUnknownRun(runId: string): Promise<UnknownRun> {
  return (await request<{ ok: true; unknown_run: UnknownRun }>(`${PROGRAMMING}/unknown-runs/${runId}`)).unknown_run;
}

/** Same-origin download of a PASS Read Memory run (Console -> BFF -> Manager). */
export function readOutputUrl(alias: string, runId: string): string {
  return `${base(alias)}/runs/${runId}/output`;
}

/** Fetch the Read Memory binary; the caller re-hashes it against the receipt. */
export async function getReadOutput(alias: string, runId: string): Promise<Uint8Array> {
  const response = await fetch(readOutputUrl(alias, runId), { cache: "no-store" });
  if (!response.ok) {
    const payload = await response.json().catch(() => null) as { error?: { code?: string; message?: string } } | null;
    throw new BootstrapApiError(response.status, payload?.error?.code ?? null,
      payload?.error?.message ?? `Read Memory download failed with HTTP ${response.status}`);
  }
  return new Uint8Array(await response.arrayBuffer());
}

// ---------------------------------------------------------------- EMode Batch
// Manager-owned Retry / Stop Policy. The Manager decides whether another
// attempt is submitted; every attempt is its own plan, run and PPU Job.
export const PROGRAMMING_STOP_TOKEN = "STOP_QUEUING";
export const MAX_RETRY_LIMIT = 5;
/** Manual Repeat: Cycles per selected Site in one Manual Session (WP-02). */
export const MAX_REPEAT = 10000;

export type StopPolicy = { kind: "never" } | { kind: "failed_sites"; threshold: number };
export type BatchPolicy = {
  repeat: number;
  /** true (default): each next Cycle waits for the operator's Continue. */
  replace_ic_before_next_cycle: boolean;
  retry_limit: number;
  stop_policy: StopPolicy;
};

/**
 * One Site's Manual Repeat accounting. A Cycle is one E/P/V flow on one IC
 * placement; its Retry Attempts never consume another Cycle.
 */
export type ProgrammingBatchCycle = {
  planned: number;
  index: number;
  cycle_id: string | null;
  state: "ACTIVE" | "AWAITING_CONTINUE" | "ENDED";
  disposition: string | null;
  settled: number;
  pass: number;
  fail: number;
  /** Cumulative Retry attempts of this Site over every Cycle. */
  retry_attempts: number;
  /** Cumulative Job attempts of this Site over every Cycle (Batch Statistics v1). */
  attempts?: number;
  remaining: number;
  /** The pause the operator answers; echo it in the Continue. */
  continue_seq: number;
  continued_seq: number;
  wait_reason: string | null;
  last: {
    cycle_index: number;
    cycle_id: string | null;
    outcome: "PASS" | "FAIL";
    reason: string | null;
    attempts: number;
    receipt: {
      run_id: string | null; job_id: string | null; job_state: string | null;
      flash_result: string | null; safe_off: boolean | null;
      safe_off_state?: SafeOffState | null;
      job_binding_confirmed: boolean; reason: string | null;
    } | null;
  } | null;
};
// A Batch spans Sites, so it has outcomes a single run cannot have:
// PARTIAL (some Sites passed) and BLOCKED (nothing was submitted).
export type ProgrammingBatchOutcome = ProgrammingRunOutcome | "PARTIAL" | "STOPPED";

export type ProgrammingBatchAttempt = {
  attempt: number;
  /** The Repeat Cycle this attempt belongs to (absent before WP-02). */
  cycle_index?: number;
  /** The Manager's identity for this attempt: which PPU, Site and try it was. */
  job_key: { batch_id: string; ppu_alias: string; site_id: number; cycle?: number; attempt: number };
  plan_id: string;
  run_id: string | null;
  job_id: string | null;
  job_binding_sha256: string;
  state: string;
  outcome: ProgrammingRunOutcome | null;
  reason: string | null;
  safe_off: boolean | null;
  safe_off_state?: SafeOffState | null;
  /** OUTCOME_UNKNOWN only: an operator acknowledged it. */
  acknowledged?: boolean;
  /** Why a FAIL was or was not followed by another attempt. */
  retry: { eligible: boolean; reason: string; decision: "RETRY" | "NO_RETRY" } | null;
};

/** One PPU and the Sites of it this Batch covers. */
export type ProgrammingBatchTarget = { ppu_alias: string; site_ids: number[] };

/**
 * One Site of one PPU: the unit the Manager schedules, isolates and judges.
 * A Batch outcome is an aggregate of these, never a substitute for them.
 */
export type ProgrammingBatchUnit = {
  ppu_alias: string;
  site_id: number;
  status: string;
  outcome: ProgrammingBatchOutcome | null;
  reason: string | null;
  /** Whose failure it was: the Target, its state, its transaction or shared control. */
  failure_domain: string | null;
  attempts: ProgrammingBatchAttempt[];
  /**
   * Read-only PPU progress of this Site's latest attempt (display only).
   * Lanes run concurrently while the Batch carries one `current_run`.
   * Absent from Managers older than this field.
   */
  progress?: ProgrammingBatchUnitProgress | null;
  /** Manual Repeat accounting; absent from Managers older than WP-02. */
  cycle?: ProgrammingBatchCycle;
};

export type ProgrammingBatchUnitProgress = {
  attempt: number | null;
  run_id: string | null;
  job_id: string | null;
  job_state: string | null;
  stage: string | null;
  stage_states?: Partial<Record<SequenceOperation, string>>;
  stage_events?: ProgrammingStageEvent[];
  job_attempt?: number | null;
  progress_percent: number | null;
};

/** The bytes of a HEX file outside the Flash window; `accepted`: the operator approved this exact plan. */
export type BatchTruncation = {
  plan_sha256: string;
  dropped: Array<{ address: number; length: number }>;
  dropped_bytes: number;
  accepted: boolean;
};

export type ProgrammingBatch = {
  schema: "plasma.manager.programming-batch.v1";
  batch_id: string;
  /** Manager UTC wall clock; absent/null on journals predating Batch timing. */
  created_at?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  /** The Manager-issued token this Batch was admitted with. */
  start_id: string | null;
  targets: ProgrammingBatchTarget[];
  units: ProgrammingBatchUnit[];
  /**
   * A single-Site Batch also carries these. They are a projection of the one
   * record, so read `units` for anything a multi-Site Batch must show.
   */
  ppu_alias?: string;
  site_id?: number;
  icpn: string;
  /** The ordered E/P/V list; null for a Read Memory Batch. */
  operations: SequenceOperation[] | null;
  /** "read" for a Read Memory Batch; absent or null otherwise. */
  operation?: "read" | null;
  source: BundleSource | "range";
  /**
   * The Batch PPUs' enrollment-proven class (built-in Mock PPU, M2). A Batch
   * is never mixed; "mock" counts are never production quantities; absent on
   * records that predate the classification (read as "unknown").
   */
  ppu_class?: "mock" | "physical" | "unknown";
  /** The Completion Policy every Job of this Batch requested. */
  target_finalization?: CompletionPolicy;
  /** The user Profile revision frozen at Batch start; null: built-in Profile. */
  profile?: (ProgrammingProfileReference & { display_name: string; base_route_id: string;
    snapshot: ProfileDocument }) | null;
  /** The customer Route frozen at Batch start; absent: an official Route. */
  customer_route?: { route_id: string; route_sha256: string; qualification: string };
  /** The Project this Batch runs; its resources are frozen in the Manager. */
  project?: { project_id: string; filename: string | null; qualification: string };
  /** Present for Quick Programming (Official Config + Programming Image). */
  quick_programming?: { qualification: string };
  /** The plan the operator approved for a truncated HEX file; absent: none. */
  truncation_approval?: string;
  /** Present when the HEX file holds bytes outside the Flash window. */
  truncation?: BatchTruncation;
  /** What a PASS does not prove, e.g. "VERIFY NOT_PERFORMED"; shown after it. */
  result_note?: string;
  policy: BatchPolicy;
  state: string;
  execution_status: string;
  outcome: ProgrammingBatchOutcome | null;
  reason: string | null;
  /** Reservation release per PPU, separate from the Job outcome; absent when none was held. */
  resource_release?: Record<string, {
    result: "RELEASED" | "NOT_CONFIRMED"; reason: string | null; detail: string | null;
  }>;
  /** One best-effort pre-start observation for each target PPU alias. */
  time_sync?: Record<string, TimeSyncObservation>;
  failure_domain: string | null;
  stop_requested: boolean;
  /**
   * The CURRENT Cycle's attempts of every Site (live detail). Settled Cycles
   * are in the Cycle History; never count Batch attempts from this list.
   */
  attempts: ProgrammingBatchAttempt[];
  /** The run of the latest attempt (same record as a single run). */
  current_run: ProgrammingRun | null;
  /** Site final outcomes, one per Site; `attempts` is the cumulative Batch total. */
  counts: {
    pass: number; fail: number; blocked: number; unknown: number;
    partial?: number; sites: number; attempts: number;
  };
  /** Cycle totals over every Site (Manual Repeat); absent before WP-02. */
  cycles?: {
    planned: number; settled: number; pass: number; fail: number;
    retry_attempts: number; remaining: number; awaiting_continue: number;
    /** Batch Statistics v1: cumulative Job attempts and fully completed Sites. */
    attempts?: number; sites_completed?: number;
  };
  auto_retry: "DISABLED";
};

/** Null when every PPU confirmed the release; Job results are never changed by it. */
export function unreleasedMessage(batch: ProgrammingBatch): string | null {
  const open = Object.entries(batch.resource_release ?? {}).filter(([, entry]) => entry.result !== "RELEASED");
  return open.length ? `Resource release not confirmed — ${open.map(([alias, entry]) =>
    `PPU ${alias}: ${entry.detail ?? entry.reason}`).join("; ")}. Check the PPU state before the next Batch.` : null;
}

export type BatchInput = (
  | { icpn: string; operations: readonly SequenceOperation[]; image: Uint8Array; filename: string }
  | { icpn: string; operations: readonly SequenceOperation[]; bundle: Uint8Array }
  | { icpn: string; operations: readonly ["erase"]; address: number; length: number }
  // The file or the Official Config decides IC settings, operations and Job Retry.
  | { icpn: string; operations: readonly SequenceOperation[]; project: string; filename: string }
  | { icpn: string; operations: readonly SequenceOperation[]; quick: Uint8Array; filename: string }
  // Read Memory (U2): the independent read Job is a one-Site Batch attempt.
  | { icpn: string; operation: "read"; address: number; length: number }
) & {
  alias: string;
  siteIds: readonly number[];
  /** PR-D: optional canonical multi-PPU Target Set; absent for EMode. */
  targets?: readonly ProgrammingBatchTarget[];
  retryLimit: number;
  /** Seconds one Job may take; the default of the Manager when absent. */
  jobTimeoutS?: number;
  stopPolicy: StopPolicy;
  /** Cycles per Site (1..10000); 1 when absent. */
  repeat?: number;
  /** Wait for the operator after each Cycle; true when absent. */
  replaceIc?: boolean;
  /** The selected user Programming Profile revision; absent: built-in. */
  profile?: ProgrammingProfileReference | null;
  /** The confirmed customer Route; absent: the official Route of the IC. */
  route?: CustomerRouteReference | null;
  /** This Job's explicit Completion Policy; NO_RESET when absent. */
  targetFinalization?: CompletionPolicy;
  /** The refused plan the operator approved: program this HEX file without its dropped bytes. */
  truncationApproval?: string;
};

/**
 * Start one Batch over a Target Set. The Batch is Manager-owned, so it is
 * started on the canonical resource rather than under a PPU, and it always
 * carries the Manager-issued start it can be reconciled by.
 */
export async function startProgrammingBatch(
  input: BatchInput, startId: string,
): Promise<ProgrammingBatch> {
  const run = {
    targets: input.targets
      ? input.targets.map(target => ({ ppu_alias: target.ppu_alias, site_ids: [...target.site_ids] }))
      : [{ ppu_alias: input.alias, site_ids: [...input.siteIds] }],
    stop_policy: input.stopPolicy,
    repeat: input.repeat ?? 1, replace_ic_before_next_cycle: input.replaceIc ?? true,
    // Manager-issued: admits at most one Batch and can be reconciled later.
    start_id: startId,
    ...(input.truncationApproval ? { truncation_approval: input.truncationApproval } : {}),
  };
  const common = {
    ...run,
    icpn: input.icpn,
    ...("operation" in input ? { operation: input.operation } : { operations: [...input.operations] }),
    retry_limit: input.retryLimit,
    ...(input.jobTimeoutS == null ? {} : { job_timeout_s: input.jobTimeoutS }),
    // The Manager freezes this exact revision once for the whole Batch.
    ...(input.profile ? { profile: { ...input.profile } } : {}),
    // The Manager refuses the Batch when the file is not the confirmed one any more.
    ...(input.route ? { route_id: input.route.route_id, route_sha256: input.route.route_sha256 } : {}),
    ...(input.targetFinalization && input.targetFinalization !== "NO_RESET"
      ? { target_finalization: input.targetFinalization } : {}),
  };
  const body = "project" in input
    ? { ...run, project_base64: input.project, project_filename: input.filename }
    : "quick" in input
    ? { ...run, quick: true, icpn: input.icpn, image_base64: bytesToBase64(input.quick), image_filename: input.filename }
    : "image" in input
    ? { ...common, image_base64: bytesToBase64(input.image), image_filename: input.filename }
    : "bundle" in input
    ? { ...common, bundle_base64: bytesToBase64(input.bundle) }
    : { ...common, address: input.address, length: input.length };
  const payload = await request<{ ok: true; batch: ProgrammingBatch }>(`${PROGRAMMING}/batches`, {
    method: "POST",
    body: JSON.stringify(body),
  });
  return payload.batch;
}

export async function getProgrammingBatch(batchId: string): Promise<ProgrammingBatch> {
  const payload = await request<{ ok: true; batch: ProgrammingBatch }>(`${PROGRAMMING}/batches/${batchId}`);
  return payload.batch;
}

/**
 * Stop queuing: no further attempt is submitted. Never cancels a submitted Job.
 * A lost or 5xx answer leaves the write uncertain: it is never resent, the
 * Manager Batch journal decides. Only a Batch that reads stop_requested (or is
 * already terminal) is returned; otherwise the original failure is thrown.
 */
export async function stopProgrammingBatch(batchId: string): Promise<ProgrammingBatch> {
  try {
    const payload = await request<{ ok: true; batch: ProgrammingBatch }>(`${PROGRAMMING}/batches/${batchId}/stop`, {
      method: "POST",
      body: JSON.stringify({ stop: PROGRAMMING_STOP_TOKEN }),
    });
    return payload.batch;
  } catch (reason) {
    if (reason instanceof BootstrapApiError && reason.status >= 400 && reason.status < 500) throw reason;
    const current = await getProgrammingBatch(batchId).catch(() => null);
    if (current && (current.stop_requested || current.outcome != null)) return current;
    throw reason;
  }
}

/**
 * Manual Repeat: the operator's Continue of ONE paused Site. It is the
 * existing Start action (IC replaced / FAIL reviewed); the Manager submits the
 * next Cycle through its own gates. `continue_seq` is the pause shown, so a
 * double click or reloaded tab is answered idempotently and never dispatches
 * twice. The operator identity is added by the BFF, never by the Browser.
 */
export async function continueProgrammingBatch(
  batchId: string, unit: { ppu_alias: string; site_id: number; continue_seq: number },
): Promise<{ batch: ProgrammingBatch; duplicate: boolean }> {
  const payload = await request<{ ok: true; batch: ProgrammingBatch; duplicate: boolean }>(
    `${PROGRAMMING}/batches/${batchId}/continue`, {
      method: "POST",
      body: JSON.stringify({
        ppu_alias: unit.ppu_alias, site_id: unit.site_id, continue_seq: unit.continue_seq,
      }),
    });
  return { batch: payload.batch, duplicate: payload.duplicate };
}

// ------------------------------------------------ Start Outcome Reconciliation
// Every Start carries a Manager-issued start ID: a run's `plan_id`, or the ID
// issued here for a Batch. The Manager journals the issue and the admission,
// so a Console that never saw the Start answer can ask what became of it.
export const PROGRAMMING_VOID_TOKEN = "VOID_UNSTARTED_START";

export type StartReconciliationState =
  | "NOT_ACCEPTED"          // proven: never admitted and can no longer be
  | "ACCEPTANCE_PENDING"    // not admitted yet; a delayed request still could be
  | "ACCEPTED_RUNNING"
  | "TERMINAL_CONFIRMED"    // PASS / FAIL / BLOCKED / STOPPED
  | "OUTCOME_UNKNOWN";      // the run is unknown, or nothing can be proven

export type StartReconciliation = {
  schema: "plasma.manager.programming-start-reconciliation.v1";
  start_id: string;
  /** Read off the run, the Target Set or the record; a Batch start has none. */
  ppu_alias: string | null;
  kind: "run" | "batch" | null;
  state: StartReconciliationState;
  reason: string | null;
  outcome: ProgrammingBatchOutcome | null;
  /** What the Manager journalled for this start; null when it has no record. */
  identity: {
    ppu_alias: string | null;
    site_id: number | null;
    targets?: ProgrammingBatchTarget[] | null;
    ppu_id: string | null;
    operation: string | null;
    operations: string[] | null;
    job_binding_sha256: string | null;
  } | null;
  run: ProgrammingRun | null;
  batch: ProgrammingBatch | null;
  /** OUTCOME_UNKNOWN run only: its Manager latch and the run to acknowledge. */
  acknowledged: boolean | null;
  unknown_run_id: string | null;
  expires_in_s: number | null;
  read_only: true;
  auto_retry: "DISABLED";
};

/**
 * Issue the start ID one Batch start must carry. Submits nothing.
 *
 * The Manager issues it under no PPU: the Batch is Manager-owned, and each
 * Target's authority is checked when the Batch is admitted. `alias` is the
 * PPU this Console is acting for; it is NOT sent to the Manager and never
 * reaches the record. The BFF uses it to require this operator's maintenance
 * capability for that PPU, which is the boundary the retired alias-scoped
 * route enforced through its path.
 */
export async function issueBatchStart(alias: string): Promise<string> {
  const payload = await request<{ ok: true; start: { start_id: string } }>(
    `${PROGRAMMING}/starts?ppu_alias=${encodeURIComponent(alias)}`, {
      method: "POST",
      body: JSON.stringify({ kind: "batch" }),
    });
  return payload.start.start_id;
}

/** Read-only. Repeating it never submits, retries or acknowledges anything. */
export async function getStartReconciliation(startId: string): Promise<StartReconciliation> {
  const payload = await request<{ ok: true; reconciliation: StartReconciliation }>(
    `${PROGRAMMING}/starts/${startId}`);
  return payload.reconciliation;
}

/**
 * Operator: a start the Manager never admitted may never be admitted.
 *
 * `alias` is the PPU this Console is acting for, for the BFF capability check
 * only. When the Manager already has a PPU on record for this start, that
 * record decides and this claim cannot widen it.
 */
export async function voidStart(startId: string, alias: string): Promise<StartReconciliation> {
  const payload = await request<{ ok: true; reconciliation: StartReconciliation }>(
    `${PROGRAMMING}/starts/${startId}/void?ppu_alias=${encodeURIComponent(alias)}`, {
      method: "POST",
      body: JSON.stringify({ void: PROGRAMMING_VOID_TOKEN }),
    });
  return payload.reconciliation;
}

// ---------------------------------------------------------------------------
// Controller-local Programming Profiles (Programming Profile v2 Phase 3).
// Browser -> same-origin BFF -> Manager. The Manager validates and persists
// (SQLite Catalog database); the Browser never decides what is executable.

export const COMPLETION_POLICIES = ["NO_RESET", "RESET_HALT", "RESET_RUN"] as const;
export type CompletionPolicy = typeof COMPLETION_POLICIES[number];

export type ProfileRegion = {
  id: string; address: number; size: number; erase_unit: number; program_unit: number;
  operations: string[];
};

/** plasma.programming-profile.v2 (the canonical document the Manager stores). */
export type ProfileDocument = {
  schema: "plasma.programming-profile.v2";
  identity: { profile_id: string; part_number: string; manufacturer_icpn: string };
  provider: { id: string; settings: { swd_clock_hz?: number; programming_pacing_us?: number; busy_check_enable?: boolean;
    program_unit_timeout_ms?: number; erase_unit_timeout_ms?: number; busy_polling_interval_us?: number } };
  memory: { regions: ProfileRegion[] };
  workflows: Record<string, { steps: Array<Record<string, unknown>> }>;
  completion: { permitted: CompletionPolicy[] };
  hardware: { power_source: "external" | "ppu" | "fixture" };
  electrical_evidence?: { manufacturer_baseline_id: string; sha256: string };
};

/** The longest wait for one Flash unit, and the time between two status reads while it is busy. */
export type FlashWaits = { program_unit_timeout_ms: number; erase_unit_timeout_ms: number; busy_poll_us: number };

export type EffectiveProgramming = { pacing_us: number; busy_check: boolean; risks: string[] } & FlashWaits;

export type ParameterState = "CONFIGURABLE" | "READ_ONLY" | "PROVIDER_MANAGED"
  | "NOT_IMPLEMENTED";
export type ProfileParameter = { name: string; state: ParameterState; value?: number; unit?: string;
  minimum?: number; maximum?: number };

/** A whole number a Provider lets the user choose, with the longest time of the IC manufacturer. */
export type WaitRule = {
  unit: string; minimum: number; maximum: number; default: number;
  manufacturer_reference?: { longest_ms: number; conditions: string; source: string };
};

export type PacingRule = {
  type: "integer"; unit: string; minimum: number; maximum: number; default: number;
  /** Bytes of one Flash write. */
  write_bytes: number;
  route_value: number | null;
  /** Of the IC manufacturer; never a limit for the user's value. */
  manufacturer_reference?: { program_time_us: { min: number; typical: number; max: number };
    conditions: string; source: string };
};

export type CapabilityState = "SUPPORTED" | "UNSUPPORTED" | "UNKNOWN";

export type ProfileConstraints = {
  base_route: { route_id: string; platform: string; site_interface: string; provider: string;
    profile: string; driver_abi: string; target_config: string };
  memory: {
    flash_window: { address: number; size: number; erase_unit: number; program_unit: number };
    operations: string[]; max_regions: number; editable: string[];
    backends: Record<string, CapabilityState>;
  };
  // Other settings exist only for the Providers that declare them.
  provider_settings: Record<string, unknown> & { programming_pacing_us?: PacingRule;
    program_unit_timeout_ms?: WaitRule; erase_unit_timeout_ms?: WaitRule; busy_polling_interval_us?: WaitRule;
    swd_clock_hz?: {
    type: "integer"; unit: string; minimum: number; maximum: number; multiple_of: number;
    default: number | null; provider_range: { minimum: number; maximum: number };
    manufacturer_limit: number | null; route_value: number | null; editable: boolean;
  } };
  read_only_settings: Record<string, string>;
  /** Every timing parameter and who decides it; absent: an older Manager. */
  parameters?: ProfileParameter[];
  completion: { policies: CompletionPolicy[]; default: CompletionPolicy; route_permitted: CompletionPolicy[] };
  power_sources: Record<string, CapabilityState>;
};

export type ProfileElectrical = {
  manufacturer: {
    state: "RESOLVED" | "NO_BASELINE" | "UNAVAILABLE";
    manufacturer_baseline_id?: string; sha256?: string; icpn?: string;
    operating_vdd_v?: { min?: number; max?: number } | null;
    programming?: { vdd_programming_v?: { min?: number; max?: number } } | null;
  };
  reference: { manufacturer_baseline_id: string; sha256: string } | null;
  requested: { power_source: string };
  site_hardware: Record<string, { state: CapabilityState; reason: string }>;
  electrical_compatibility: string;
  measurement: string;
};

/** The Job settings of a Config: with the Profile, everything but the Programming Image. */
export type ConfigJob = {
  /** The FPGA Image a Job must find on the PPU; null: a Mock PPU has none. */
  fpga_package_sha256: string | null;
  operations: SequenceOperation[];
  target_finalization: CompletionPolicy;
  /** New Jobs after a definite FAIL; not the WAIT retry inside a Job. */
  retry_limit: number;
  /** Seconds one Job may take; absent: the default of the Controller. */
  job_timeout_s?: number;
};

export type ProgrammingProfileView = {
  kind: "builtin" | "user";
  profile_id: string | null;
  display_name: string;
  exact_icpn: string;
  base_route_id: string;
  revision: number | null;
  snapshot_sha256: string;
  profile: ProfileDocument;
  status: "VALID" | "INVALID";
  errors: string[];
  catalog?: "PRESENT" | "ABSENT" | "UNAVAILABLE";
  constraints: ProfileConstraints | null;
  /** What a Job really runs with, and its risks (codes); null: not set. */
  effective_programming?: EffectiveProgramming | null;
  /** null: saved without Job settings, so no Project can use it yet. */
  job?: ConfigJob | null;
  /** The built-in view that is the Official Config of this IC (read-only). */
  official?: { evidence: { level: string; basis: string; configuration_id: string | null } } | null;
  electrical: ProfileElectrical;
  created_at?: string;
  updated_at?: string;
};

export type ProgrammingProfileList = { builtin: ProgrammingProfileView[]; profiles: ProgrammingProfileView[] };

/** What a Batch names: one exact revision (the Manager re-checks the digest). */
export type ProgrammingProfileReference = { profile_id: string; revision: number; snapshot_sha256: string };

function profileUrl(alias: string | null, id?: string, query?: Record<string, string>): string {
  // A read needs no PPU; a mutation declares the PPU whose capability it holds.
  const params = new URLSearchParams({ ...(alias ? { ppu_alias: alias } : {}), ...(query ?? {}) });
  return `${PROGRAMMING}/profiles${id ? `/${encodeURIComponent(id)}` : ""}?${params.toString()}`;
}

export async function listProgrammingProfiles(alias: string | null, icpn: string): Promise<ProgrammingProfileList> {
  return request<ProgrammingProfileList & { ok: true }>(profileUrl(alias, undefined, { icpn }));
}

export async function createProgrammingProfile(
  alias: string, input: { display_name: string; base_route_id: string; profile: ProfileDocument; job: ConfigJob },
): Promise<ProgrammingProfileView> {
  const payload = await request<{ ok: true; profile: ProgrammingProfileView }>(profileUrl(alias), {
    method: "POST", body: JSON.stringify(input),
  });
  return payload.profile;
}

export async function saveProgrammingProfile(
  alias: string, id: string,
  input: { revision: number; display_name: string; base_route_id: string; profile: ProfileDocument; job: ConfigJob },
): Promise<ProgrammingProfileView> {
  const payload = await request<{ ok: true; profile: ProgrammingProfileView }>(profileUrl(alias, id), {
    method: "PUT", body: JSON.stringify(input),
  });
  return payload.profile;
}

export async function deleteProgrammingProfile(alias: string, id: string, revision: number): Promise<void> {
  await request<{ ok: true }>(profileUrl(alias, id, { revision: String(revision) }), { method: "DELETE" });
}


/** An FPGA Image a Config may name; the PPU still admits every Image itself. */
export type FpgaImageView = {
  fpga_package_sha256: string; image_id: string; version: string; abi_major: number;
  target: { platform: string; board: string; fpga_part: string };
  origin: "official" | "customer" | "project"; status?: "VALID" | "INVALID"; reason?: string;
};

export async function listFpgaImages(): Promise<FpgaImageView[]> {
  return (await request<{ ok: true; fpga_images: FpgaImageView[] }>(`${PROGRAMMING}/fpga-images`)).fpga_images;
}

/** What a Project file is, as the Manager proved it. Nothing here comes from the file unproven. */
export type ProgrammingProjectView = {
  project_id: string;
  icpn: string;
  config: { kind: "official"; route_id: string } | { kind: "customer"; profile_id: string; revision: number; display_name: string };
  qualification: string;
  route: { route_id: string; route_sha256: string };
  job: ConfigJob;
  effective_programming?: EffectiveProgramming | null;
  /** null: a Mock Project. */
  fpga_image: FpgaImageView | null;
  programming_image: { filename: string; sha256: string; size: number };
};
/** The user keeps the file; the Controller keeps none. */
export type ProjectFile = { view: ProgrammingProjectView; base64: string; filename: string };
/** Which settings a new file gets: a saved Config, the official one, or those of a Project. */
export type ProjectConfig = { official: "physical" | "mock" } | { profile_id: string; revision: number }
  | { project_base64: string };

async function projectRequest(alias: string, path: string, body: object) {
  return request<{ ok: true; project: ProgrammingProjectView; project_base64?: string; export_base64?: string }>(
    `${PROGRAMMING}/${path}?ppu_alias=${encodeURIComponent(alias)}`, { method: "POST", body: JSON.stringify(body) });
}

/** A Config and one Programming Image as one file. */
export async function makeProject(alias: string, icpn: string, config: ProjectConfig, image: File): Promise<Omit<ProjectFile, "filename">> {
  const answer = await projectRequest(alias, "projects", { icpn, config,
    image_base64: bytesToBase64(new Uint8Array(await image.arrayBuffer())), image_filename: image.name });
  return { view: answer.project, base64: answer.project_base64! };
}

/** An exported Project: the Project file with its programming engine (#2052, P5). */
export const EXPORT_EXTENSION = ".plasma-export";

/** Opens a Project file, or takes the Project out of an export. */
export async function openProject(alias: string, file: File): Promise<ProjectFile> {
  const base64 = bytesToBase64(new Uint8Array(await file.arrayBuffer()));
  if (file.name.endsWith(EXPORT_EXTENSION)) {
    const answer = await projectRequest(alias, "projects/import", { export_base64: base64 });
    return { view: answer.project, base64: answer.project_base64!, filename: `${file.name.slice(0, -EXPORT_EXTENSION.length)}.plasma` };
  }
  return { view: (await projectRequest(alias, "projects/open", { project_base64: base64 })).project, base64, filename: file.name };
}

export async function exportProject(alias: string, project: ProjectFile): Promise<string> {
  return (await projectRequest(alias, "projects/export", { project_base64: project.base64 })).export_base64!;
}

export async function getControllerProgrammingHistory(date: string, offset = 0, limit = 200): Promise<{
  records: CycleHistoryPage["records"]; next_offset: number; total: number;
}> {
  return request(`${PROGRAMMING}/history?date=${encodeURIComponent(date)}&offset=${offset}&limit=${limit}`);
}

/** The newest records of a day first. The Manager numbers them oldest first and only
 * appends: reading backwards from a number never skips or repeats a record. */
export async function getNewestProgrammingHistory(date: string, limit: number, before?: number) {
  const end = before ?? (await getControllerProgrammingHistory(date, 0, 1)).total;
  const start = Math.max(0, end - limit);
  const records = end ? (await getControllerProgrammingHistory(date, start, end - start)).records : [];
  return { records: [...records].reverse(), before: start, total: end };
}
