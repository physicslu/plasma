// Unified managed Programming (EMode Single PPU and PMode Factory Console).
//
// One formal data path for both product modes:
//   Console -> same-origin BFF -> Manager Registry / Fleet / Programming Routes
//   -> Manager programming plan + run -> PPU Runtime.
// The Browser never talks to a PPU Gateway, never builds a Bundle, never
// retries a write and never decides PASS on its own: PASS needs the Manager
// receipt with verified SAFE_OFF.

import { managerEventRevision, waitForManagerEvents } from "../manager-events";
import { getManagerPpuBootstrap, sha256Hex, type ManagerBootstrapStatus } from "../engineering/ppu-bootstrap-api";
import {
  continueProgrammingBatch,
  getProgrammingBatch,
  getProgrammingRoutes,
  type CustomerRoute,
  getProgrammingRun,
  getReadOutput,
  issueBatchStart,
  SEQUENCE_OPERATIONS,
  startProgrammingBatch,
  voidStart,
  type BatchInput,
  type CompletionPolicy,
  type CustomerRouteReference,
  type ProgrammingProfileReference,
  type ProgrammingBatch,
  type ProgrammingBatchUnit,
  type StopPolicy,
  type ProgrammingOperation,
  type ProgrammingPlan,
  type ProgrammingRoute,
  type ProgrammingRun,
  type ProgrammingSource,
  type ProjectFile,
  type SequenceOperation,
  type StartReconciliation,
} from "../engineering/bundle-programming-api";
import { getManagerFleet, getManagerRegistry, type ManagerRegistryPayload } from "../engineering/ppu-registry-api";
import type { FleetPPUView, FleetSiteView, FleetWebPayload } from "../fleet/fleet-contract";
import {
  batchStatistics, safeOffLabel, SITE_DENIED_BEFORE_HARDWARE, unitCycleTally,
  type BatchStatistics,
} from "./batch-statistics";

export type { ProgrammingBatch, ProgrammingOperation, ProgrammingPlan, ProgrammingRoute, ProgrammingRun, ProgrammingSource, StopPolicy };

// Formal Flash Job policy (initial release). Repeat / Retry / Stop policies of
// the Mock batch runtime have no qualified execution contract here.
export const MANAGED_JOB_POLICY = Object.freeze({ attempts: 1, auto_retry: "DISABLED" as const });
export const MANAGED_POLL_MS = 1000;
export const UNASSIGNED_FACILITY = "unassigned";

export function siteLabel(siteId: number): string {
  return `SITE-${String(siteId).padStart(2, "0")}`;
}

type SourceFileIssue = { label: string; reason: string; messageKey: string; values?: Record<string, string> };

/** The same source limits and operator guidance in EMode and PMode. */
export function sourceFileReadiness(source: ProgrammingSource, file: File | null): SourceFileIssue | null {
  if (!file) return source === "bundle"
    ? { label: "BUNDLE REQUIRED", reason: "Select your canonical Bundle v3 (.zip).", messageKey: "programming.fileMissingBundle" }
    : { label: "IMAGE REQUIRED", reason: "Select a Programming Image (.bin).", messageKey: "programming.fileMissingImage" };
  const limit = source === "bundle" ? 21 * 1024 * 1024 : 1024 * 1024;
  if (file.size <= 0) return { label: "FILE INVALID", reason: "The selected file is empty.", messageKey: "programming.fileEmpty" };
  if (file.size > limit) {
    const values = { limit: String(limit / (1024 * 1024)), size: String(Number((file.size / (1024 * 1024)).toFixed(6))) };
    return { label: "FILE INVALID", reason: `File too large: maximum ${values.limit} MiB (selected ${values.size} MiB).`, messageKey: "programming.fileTooLarge", values };
  }
  return null;
}

export function localizedSourceFileReason(issue: SourceFileIssue, t: (key: string) => string): string {
  const translated = t(issue.messageKey);
  return Object.entries(issue.values ?? {}).reduce((message, [key, value]) => message.replace(`{${key}}`, value), translated === issue.messageKey ? issue.reason : translated);
}

export type ManagedAvailabilityCode =
  | "ready"
  | "manager-unavailable"
  | "not-commissioned"
  | "offline"
  | "stale"
  | "degraded"
  | "identity-conflict"
  | "identity-unknown"
  | "platform-unknown"
  | "unauthorized"
  | "runtime-inactive"
  | "recovery-required"
  | "maintenance"
  | "routes-unavailable"
  | "outcome-unknown";

export type ManagedAvailability = {
  ready: boolean;
  code: ManagedAvailabilityCode;
  /** Short operator label, e.g. "PPU OFFLINE". */
  label: string;
  /** Exact reason shown next to a disabled Start. */
  reason: string;
};

const READY: ManagedAvailability = { ready: true, code: "ready", label: "READY", reason: "" };

function blocked(code: ManagedAvailabilityCode, label: string, reason: string): ManagedAvailability {
  return { ready: false, code, label, reason };
}

/** What the PPU's own operation state forbids. BUSY is normal use; a PPU that
 * reports none is judged as before. Display only: the Manager and the PPU admit. */
function operationBlock(state: string | null | undefined): ManagedAvailability | null {
  if (state === "RECOVERY") {
    return blocked("recovery-required", "RECOVERY REQUIRED",
      "The PPU requires explicit recovery in PPU → Platform before any Programming.");
  }
  if (state === "DEPLOYMENT" || state === "BOOTING") {
    return blocked("maintenance", "PPU MAINTENANCE", `The PPU is in ${state}; Programming is possible once it is finished.`);
  }
  return null;
}

export type ManagedPpu = {
  /** Manager Registry alias: the only routing key the Browser uses. */
  alias: string;
  /** Device-reported PPU ID; never used for routing. */
  ppuId: string | null;
  facilityId: string;
  displayName: string;
  model: string | null;
  /** Gateway reachable with a current observation. Independent from Programming capability. */
  online: boolean;
  siteCount: number;
  sites: FleetSiteView[];
  /** Registry + Fleet level availability (Platform and Routes are judged separately). */
  availability: ManagedAvailability;
  /** Enrollment-proven class from the Manager Fleet (built-in Mock PPU, M2). */
  ppuClass: "mock" | "physical" | "unknown";
  /** Free space for the Job evidence; it blocks nothing here, the PPU admits. */
  storageState: FleetPPUView["storage_state"];
};

export type ManagedFacility = {
  facilityId: string;
  displayName: string;
  ppus: ManagedPpu[];
};

export type ManagedTopology = {
  facilities: ManagedFacility[];
  ppus: ManagedPpu[];
  observedAt: string | null;
};

function fleetAvailability(view: FleetPPUView | null): ManagedAvailability {
  if (!view) {
    return blocked("offline", "PPU NOT OBSERVED", "The Manager Fleet has no observation of this PPU.");
  }
  if (view.transport_state !== "reachable") {
    return blocked("offline", "PPU OFFLINE", "The Manager cannot reach this PPU Gateway.");
  }
  if (view.observation.state !== "current") {
    return blocked("stale", "PPU STALE", "The last PPU observation is stale; wait for a current observation.");
  }
  if (view.identity_conflict) {
    return blocked("identity-conflict", "PPU IDENTITY CONFLICT",
      "Another registered PPU reports the same identity; resolve it in PPU → Registration.");
  }
  if (!view.identity.ppu_id) {
    return blocked("identity-unknown", "PPU IDENTITY UNKNOWN", "The PPU did not report its PPU ID.");
  }
  if (view.execution_state !== "ready" || view.degraded) {
    return blocked("degraded", "PPU DEGRADED", "The PPU Runtime is not ready for execution.");
  }
  return operationBlock(view.operation_state) ?? READY;
}

/**
 * Programming topology from the formal Manager Registry and Fleet only.
 * Only commissioned Registry entries are offered for Programming; pending or
 * disabled entries stay a PPU → Registration concern.
 */
export function buildManagedTopology(
  registry: ManagerRegistryPayload,
  fleet: FleetWebPayload | null,
): ManagedTopology {
  const views = new Map<string, FleetPPUView>();
  for (const view of fleet?.ppus ?? []) if (view.alias) views.set(view.alias, view);
  const ppus: ManagedPpu[] = [];
  for (const entry of registry.ppus) {
    if (!entry.alias || entry.lifecycle !== "commissioned") continue;
    const view = views.get(entry.alias) ?? null;
    ppus.push({
      alias: entry.alias,
      ppuId: view?.identity.ppu_id ?? null,
      facilityId: view?.identity.facility_id ?? UNASSIGNED_FACILITY,
      displayName: view?.identity.display_name ?? entry.alias,
      model: view?.identity.model ?? null,
      online: view?.transport_state === "reachable" && view.observation.state === "current",
      siteCount: view?.topology.site_count ?? 0,
      sites: view?.topology.sites ?? [],
      ppuClass: view?.ppu_class ?? "unknown",
      storageState: view?.storage_state ?? null,
      availability: fleet ? fleetAvailability(view)
        : blocked("manager-unavailable", "FLEET UNAVAILABLE", "The Manager Fleet observation is unavailable."),
    });
  }
  const facilities = new Map<string, ManagedFacility>();
  for (const ppu of ppus) {
    const facility = facilities.get(ppu.facilityId)
      ?? { facilityId: ppu.facilityId, displayName: ppu.facilityId, ppus: [] };
    facility.ppus.push(ppu);
    facilities.set(ppu.facilityId, facility);
  }
  return { facilities: [...facilities.values()], ppus, observedAt: fleet?.observed_at ?? null };
}

export async function loadManagedTopology(): Promise<ManagedTopology> {
  const [registry, fleet] = await Promise.all([
    getManagerRegistry(),
    getManagerFleet().catch(() => null),
  ]);
  return buildManagedTopology(registry, fleet);
}

/**
 * Platform admission as the Manager itself will judge it at plan time. This
 * only reads; it never enrolls, rotates a credential or raises a generation.
 */
export function platformAvailability(status: ManagerBootstrapStatus | null, error: string | null): ManagedAvailability {
  if (error || !status) {
    return blocked("platform-unknown", "PLATFORM UNKNOWN",
      error ?? "The PPU Platform (Bootstrap) status has not been read yet.");
  }
  if (status.pairing.authentication === "UNAVAILABLE") {
    return blocked("platform-unknown", "AUTHENTICATION UNAVAILABLE",
      "The PPU authentication status could not be verified. Check its connection and try again.");
  }
  if (status.pairing.authentication === "REJECTED") {
    return blocked("unauthorized", "CREDENTIAL REJECTED",
      "The PPU rejected this Manager's Controller credential. Complete Local Owner Enrollment in PPU → Platform.");
  }
  if (status.pairing.authentication !== "PROVEN" || status.pairing.paired !== true
      || status.pairing.device_match !== true || status.pairing.device_authenticated !== true) {
    return blocked("unauthorized", "NOT AUTHORIZED",
      "This Manager holds no valid Controller credential for this PPU. Complete Local Owner Enrollment in "
      + "PPU → Platform; nothing is enrolled or rotated automatically.");
  }
  if (status.bootstrap.runtime.state !== "runtime_active") {
    return blocked("runtime-inactive", "RUNTIME NOT ACTIVE",
      `The PPU Runtime is ${status.bootstrap.runtime.state}; deploy or start it in PPU → Platform.`);
  }
  if (status.bootstrap.deployment?.state === "recovery_required") return operationBlock("RECOVERY")!;
  return operationBlock(status.bootstrap.operation?.operation_state) ?? READY;
}

export async function loadPlatformAvailability(alias: string): Promise<ManagedAvailability> {
  try {
    return platformAvailability(await getManagerPpuBootstrap(alias), null);
  } catch (reason) {
    return platformAvailability(null, reason instanceof Error ? reason.message : "PPU Platform status unavailable");
  }
}

export type RoutesState = { routes: ProgrammingRoute[] | null; customerRoutes?: CustomerRoute[]; error: string | null };

export async function loadProgrammingRoutes(alias: string): Promise<RoutesState> {
  try {
    return { ...await getProgrammingRoutes(alias), error: null };
  } catch (reason) {
    return { routes: null, error: reason instanceof Error ? reason.message : "Programming Routes unavailable" };
  }
}

export function routesAvailability(state: RoutesState | null): ManagedAvailability {
  if (!state) return blocked("routes-unavailable", "ROUTES LOADING", "Programming Routes are loading.");
  if (state.error || !state.routes) {
    return blocked("routes-unavailable", "ROUTES UNAVAILABLE", state.error ?? "Programming Routes are unavailable.");
  }
  return READY;
}

/** ICPN capability is profile-owned; physical Site inventory is PPU-owned. */
export function routeSupportsIc(routes: ProgrammingRoute[] | null, icpn: string | null): boolean {
  return Boolean(routes && icpn && routes.some(route => route.icpn === icpn));
}

export const PROGRAMMING_OPERATION_LABELS: Record<
  SequenceOperation | "read",
  { code: string; label: string }
> = {
  program: { code: "P", label: "Program" },
  verify: { code: "V", label: "Verify" },
  erase: { code: "E", label: "Erase" },
  read: { code: "R", label: "Read" },
};

/** E / P / V steps declared by the IC Profile, independent of Site (fixed order). */
export function routeSequenceOperations(
  routes: ProgrammingRoute[] | null,
  icpn: string | null,
  siteId: number | null,
): SequenceOperation[] {
  if (!routes || !icpn || siteId == null) return [];
  const declared = new Set(routes
    .filter(route => route.icpn === icpn)
    .flatMap(route => route.operations));
  return SEQUENCE_OPERATIONS.filter(operation => declared.has(operation));
}

/** The IC/operation Profile chosen by Manager; Site readiness is a separate PPU check. */
export function routeDeclaring(
  routes: ProgrammingRoute[] | null,
  icpn: string | null,
  siteId: number | null,
  operations: readonly string[],
): ProgrammingRoute | null {
  if (!routes || !icpn || siteId == null || !operations.length) return null;
  const matches = routes.filter(route => route.icpn === icpn
    && operations.every(operation => route.operations.includes(operation)));
  return matches.length === 1 ? matches[0] : null;
}

export type SiteCapability = { programmable: boolean; label: string; reason: string };

/** Capability = an IC Profile exists AND the PPU reports a real, idle Site. */
export function siteCapability(
  site: FleetSiteView,
  routes: ProgrammingRoute[] | null,
  icpn: string | null,
): SiteCapability {
  if (!site.enabled) return { programmable: false, label: "DISABLED", reason: "The Site is disabled on the PPU." };
  if (!icpn) return { programmable: false, label: "NO TARGET IC", reason: "Select a Target IC first." };
  if (!routeSupportsIc(routes, icpn)) {
    return {
      programmable: false,
      label: "NO PROFILE",
      reason: `No Programming Profile declares ${icpn}.`,
    };
  }
  if (!routes?.some(route => route.icpn === icpn && route.site_interface === site.interface)) {
    return { programmable: false, label: "INTERFACE INCOMPATIBLE",
      reason: "The PPU Site interface does not match the selected IC Profile's required execution interface." };
  }
  if (site.current_job_id || site.state !== "idle") {
    return { programmable: false, label: site.state.toUpperCase(), reason: "The Site is busy or not idle." };
  }
  return { programmable: true, label: "READY", reason: "" };
}

// ------------------------------------------------------------------ execution

export type ManagedRunRequest = {
  alias: string;
  siteId: number;
  icpn: string;
  source: ProgrammingSource;
  /** Source "project": the open file. It holds the Programming Image and every setting. */
  project?: ProjectFile;
} & (
  // One programming Job with an ordered E / P / V list and its Image or Bundle.
  | { operations: readonly SequenceOperation[]; operation?: undefined; file: File }
  | { operations: readonly SequenceOperation[]; operation?: undefined; file: null; project: ProjectFile }
  // An erase-only list: no Image, an explicit erase range.
  | { operations: readonly ["erase"]; operation?: undefined; file: null; range: { address: number; length: number } }
);

export type LockedInput = { name: string; size: number; sha256: string; source: ProgrammingSource };

export type ManagedRunEvents = {
  onLocked?: (input: LockedInput) => void;
  onPlan?: (plan: ProgrammingPlan) => void;
  onRun?: (run: ProgrammingRun) => void;
  onPollError?: (message: string) => void;
};

/** The Manager refused before any Job existed. Nothing was submitted. */
export class ManagedProgrammingBlocked extends Error {
  constructor(readonly stage: "lock" | "plan" | "start", readonly code: string | null, message: string) {
    super(message);
    this.name = "ManagedProgrammingBlocked";
  }
}

/** What a lost Start was for: enough to reconcile it with the Manager later. */
export type StartIdentity = {
  /** Manager-issued: the run's plan ID, or the Batch start ID. */
  startId: string;
  kind: "run" | "batch";
  /** One Site for a run; every Site the Batch covers on this PPU. */
  siteIds: readonly number[];
  operation: string;
  /** Known for a run (from its plan); a Batch plans inside the Manager. */
  jobBindingSha256: string | null;
};

/** The single start request left the Browser but its outcome is unknown. Never resubmitted. */
export class ManagedStartOutcomeUnknown extends Error {
  constructor(readonly planId: string, message: string, readonly identity: StartIdentity | null = null) {
    super(message);
    this.name = "ManagedStartOutcomeUnknown";
  }
}

export type StartHoldIdentity = {
  alias: string; siteIds: readonly number[]; kind: "READ" | "PROGRAMMING";
  startId: string | null; jobBindingSha256: string | null;
};

export type StartReconciliationDecision =
  /** The hold may be released (the operator's click is the acknowledgement). */
  | { action: "RELEASE"; summary: string }
  /** The Manager run is OUTCOME UNKNOWN: its own acknowledge comes first. */
  | { action: "ACKNOWLEDGE_RUN"; runId: string; summary: string }
  /** Never admitted so far, but a delayed request still could be: void it. */
  | { action: "VOID"; summary: string }
  | { action: "BLOCKED"; summary: string };

/**
 * What the Manager's reconciliation allows for one held Start. Pure.
 *
 * The answer must be about THIS start on THIS PPU, Site and Job Binding;
 * anything else, and anything the Manager cannot prove, keeps the hold.
 */
/**
 * The Sites this start is on record for, ascending, or null when the Manager
 * has none yet. A Batch records its whole Target Set; a run records one Site.
 */
function recordedSites(
  identity: NonNullable<StartReconciliation["identity"]>, alias: string,
): number[] | null {
  const targets = identity.targets;
  if (targets != null) {
    const mine = targets.filter(target => target.ppu_alias === alias);
    if (mine.length === 0) return [];
    return mine.flatMap(target => [...target.site_ids]).sort((left, right) => left - right);
  }
  return identity.site_id == null ? null : [identity.site_id];
}

export function decideStartReconciliation(
  hold: StartHoldIdentity, answer: StartReconciliation,
): StartReconciliationDecision {
  const blocked = (summary: string): StartReconciliationDecision => ({ action: "BLOCKED", summary });
  if (!hold.startId) return blocked("this hold has no Manager start ID to reconcile");
  if (answer.schema !== "plasma.manager.programming-start-reconciliation.v1" || answer.read_only !== true) {
    return blocked("the Manager answer is not a Start reconciliation");
  }
  // A Batch start names no PPU until a Target Set is admitted with it, so a
  // missing alias is not a mismatch; a DIFFERENT alias still is.
  if (answer.start_id !== hold.startId
    || (answer.ppu_alias != null && answer.ppu_alias !== hold.alias)) {
    return blocked("the Manager answered for another start or PPU");
  }
  const identity = answer.identity;
  if (identity) {
    // U2: Read Memory is a Batch too. A READ hold taken before the upgrade
    // named a run Start with its Job Binding, and still reconciles as that run.
    const wantedKind = hold.kind === "READ" && hold.jobBindingSha256 != null ? "run" : "batch";
    // A Batch start not yet admitted records no Operation of its own.
    const admitted = !(answer.state === "ACCEPTANCE_PENDING" || answer.state === "NOT_ACCEPTED");
    const wantedSites = [...hold.siteIds].sort((left, right) => left - right);
    const recorded = recordedSites(identity, hold.alias);
    const sitesKnown = recorded !== null;
    if (answer.kind !== wantedKind
      || (identity.ppu_alias != null && identity.ppu_alias !== hold.alias)
      || (identity.ppu_alias == null && wantedKind !== "batch")
      || (sitesKnown && JSON.stringify(recorded) !== JSON.stringify(wantedSites))
      // Only a Batch that was never admitted has no Site on record yet.
      || (!sitesKnown && !(wantedKind === "batch" && (answer.state === "ACCEPTANCE_PENDING" || answer.state === "NOT_ACCEPTED")))
      || (hold.kind === "READ" && identity.operation !== "read" && (admitted || wantedKind === "run"))
      || (hold.kind === "PROGRAMMING" && identity.operation !== "programming")
      || (hold.jobBindingSha256 != null && identity.job_binding_sha256 !== hold.jobBindingSha256)) {
      return blocked("the Manager record does not match this PPU, Site, Operation or Job Binding");
    }
  } else if (answer.state !== "OUTCOME_UNKNOWN") {
    return blocked("the Manager answer carries no identity");
  }
  const reason = answer.reason ?? "no reason reported";
  switch (answer.state) {
    case "NOT_ACCEPTED":
      return { action: "RELEASE", summary: `the Manager proves the Start was never admitted (${reason}); no Job was submitted` };
    case "ACCEPTANCE_PENDING":
      return { action: "VOID", summary: `the Manager has not admitted this Start, but a delayed request still could be for ${answer.expires_in_s ?? "?"} s` };
    case "ACCEPTED_RUNNING":
      return blocked(`the Manager admitted this Start and it is still running (${answer.run?.run_id ?? answer.batch?.batch_id ?? "?"})`);
    case "TERMINAL_CONFIRMED": {
      const id = answer.run ? `Run ${answer.run.run_id}` : answer.batch ? `Batch ${answer.batch.batch_id}` : null;
      if (!id || !answer.outcome || answer.outcome === "OUTCOME_UNKNOWN") return blocked("the Manager reports no definite result");
      return { action: "RELEASE", summary: `the Manager admitted this Start as ${id} and it ended ${answer.outcome}${answer.reason ? ` (${answer.reason})` : ""}` };
    }
    case "OUTCOME_UNKNOWN":
      if (answer.unknown_run_id && answer.acknowledged === false) {
        return { action: "ACKNOWLEDGE_RUN", runId: answer.unknown_run_id,
          summary: `the Manager admitted this Start; Run ${answer.unknown_run_id} ended OUTCOME UNKNOWN (${reason}) and is not acknowledged` };
      }
      if (answer.unknown_run_id && answer.acknowledged === true) {
        return { action: "RELEASE", summary: `Run ${answer.unknown_run_id} ended OUTCOME UNKNOWN and its reconciliation is acknowledged on the Manager` };
      }
      return blocked(`the Manager cannot prove what became of this Start (${reason})`);
    default:
      return blocked("the Manager reported an unrecognized reconciliation state");
  }
}

function errorParts(reason: unknown): { status: number | null; code: string | null; message: string } {
  const record = reason as { status?: unknown; code?: unknown; message?: unknown } | null;
  return {
    status: typeof record?.status === "number" ? record.status : null,
    code: typeof record?.code === "string" ? record.code : null,
    message: typeof record?.message === "string" && record.message ? record.message : "request failed",
  };
}

export type ManagedReadRequest = { alias: string; siteId: number; icpn: string; address: number; length: number };
export type ManagedReadResult = {
  run: ProgrammingRun;
  /** The verified bytes; null unless the run is PASS and the download re-hashed correctly. */
  data: Uint8Array | null;
  /** Why a PASS run has no usable download. */
  downloadError: string | null;
};

/** A refused Batch leaves its start ID unused; give its place back. The Manager
 * refuses to void an admitted one, and an unreleased one only expires. */
async function releaseRefusedStart(startId: string, alias: string): Promise<void> {
  try { await voidStart(startId, alias); } catch { /* expires by itself */ }
}

/**
 * Read Memory: its own one-Site, one-Cycle Batch (U2), separate from any
 * programming Batch and never counted in its PASS / FAIL / Yield. Manager
 * start -> exactly one Batch request -> observe -> fetch the binary through
 * the Manager and re-hash it against the receipt. Nothing is ever resent.
 */
export async function runManagedRead(
  request: ManagedReadRequest,
  events: ManagedRunEvents = {},
  signal?: AbortSignal,
): Promise<ManagedReadResult> {
  let observed = managerEventRevision();
  let observationFailed = false;
  let startId: string;
  try {
    startId = await issueBatchStart(request.alias);
    if (!/^[0-9a-f]{32}$/.test(startId)) throw new Error("the Manager issued no start ID");
  } catch (reason) {
    const { code, message } = errorParts(reason);
    throw new ManagedProgrammingBlocked("plan", code,
      `The Manager did not issue a start ID (${message}); nothing was started.`);
  }
  const identity: StartIdentity = { startId, kind: "batch", siteIds: [request.siteId],
    operation: "read", jobBindingSha256: null };
  let batch: ProgrammingBatch;
  try {
    batch = await startProgrammingBatch({
      icpn: request.icpn, alias: request.alias, siteIds: [request.siteId], operation: "read",
      address: request.address, length: request.length,
      retryLimit: 0, stopPolicy: { kind: "never" }, repeat: 1, replaceIc: true,
    }, startId);
  } catch (reason) {
    const { status, code, message } = errorParts(reason);
    // A 4xx is a definite refusal: no Batch exists and no Job was submitted.
    if (status != null && status >= 400 && status < 500) {
      await releaseRefusedStart(startId, request.alias);
      throw new ManagedProgrammingBlocked("plan", code, message);
    }
    throw new ManagedStartOutcomeUnknown(startId,
      `The Read Memory start outcome is unknown (${message}). Nothing was resubmitted.`, identity);
  }
  const [target] = batch.targets;
  if (batch.start_id !== startId || batch.operation !== "read" || batch.operations != null
    || batch.icpn !== request.icpn || batch.targets.length !== 1 || target.ppu_alias !== request.alias
    || target.site_ids.length !== 1 || target.site_ids[0] !== request.siteId) {
    throw new ManagedStartOutcomeUnknown(startId,
      "The Manager Batch reply is not exactly this Read Memory request; do not resubmit.", identity);
  }
  let planned = false;
  const observe = (next: ProgrammingBatch) => {
    const run = next.current_run;
    if (!run) return;
    if (!planned && run.plan) {
      const plan = run.plan;
      const range = plan.job_binding.range;
      if (plan.ppu_alias !== request.alias || plan.site_id !== request.siteId || plan.operation !== "read"
        || plan.operations != null || plan.source !== "range" || plan.image_asset != null
        || plan.activation_required !== false || plan.fpga_load !== false
        || plan.route.icpn !== request.icpn
        || range.address !== request.address || range.length !== request.length) {
        throw new ManagedStartOutcomeUnknown(startId,
          "The Manager plan is not exactly this Read Memory request; do not resubmit.", identity);
      }
      planned = true;
      events.onPlan?.(plan);
    }
    events.onRun?.(run);
  };
  observe(batch);
  while (batch.outcome == null) {
    await waitForManagerEvents(["batch", "cycle"], observed, MANAGED_POLL_MS, signal,
      observationFailed ? MANAGED_POLL_MS : undefined);
    observed = managerEventRevision();
    if (signal?.aborted) break;
    try {
      batch = await getProgrammingBatch(batch.batch_id);
      observe(batch);
      observationFailed = false;
    } catch (reason) {
      observationFailed = true;
      if (reason instanceof ManagedStartOutcomeUnknown) throw reason;
      events.onPollError?.(`${errorParts(reason).message}; the Read was NOT resubmitted`);
    }
  }
  const run = batch.current_run;
  if (!run) {
    if (batch.outcome == null) {
      throw new ManagedStartOutcomeUnknown(startId,
        "Observation stopped before the Read Memory Job was visible; do not resubmit.", identity);
    }
    const reason = batch.units[0]?.reason ?? batch.reason ?? "read_not_submitted";
    throw new ManagedProgrammingBlocked("plan", reason,
      `The Read Memory Batch submitted no Job (${reason}); nothing was read.`);
  }
  if (runVerdict(run).verdict !== "PASS") return { run, data: null, downloadError: null };
  const output = run.receipt?.read_output;
  try {
    const data = await getReadOutput(request.alias, run.run_id);
    if (!output || data.length !== output.bytes || await sha256Hex(data) !== output.sha256) {
      return { run, data: null, downloadError: "The downloaded bytes do not match the receipt SHA256." };
    }
    return { run, data, downloadError: null };
  } catch (reason) {
    return { run, data: null, downloadError: errorParts(reason).message };
  }
}

/** Distributes over the request union, so narrowing by `file` still works. */
type WithoutSite<T> = T extends unknown ? Omit<T, "siteId"> : never;

export type ManagedBatchRequest =
  WithoutSite<Extract<ManagedRunRequest, { operations: readonly SequenceOperation[] }>>
  & { siteIds: readonly number[]; targets?: readonly ProgrammingBatchTarget[];
    retryLimit: number; jobTimeoutS?: number; stopPolicy: StopPolicy;
    /** Manual Repeat: Cycles per Site (default 1) and replace-IC pause (default true). */
    repeat?: number; replaceIc?: boolean;
    /** Programming Profile v2: the selected user Profile revision (absent: built-in)
     *  and this Batch's explicit Completion Policy (absent: NO_RESET). */
    profile?: ProgrammingProfileReference | null; targetFinalization?: CompletionPolicy;
    /** The customer Route the operator confirmed (absent: the official Route). */
    route?: CustomerRouteReference | null;
    /** The truncation plan the operator approved after a refused START. */
    truncationApproval?: string };

export type ManagedBatchEvents = {
  onLocked?: (input: LockedInput) => void;
  onBatch?: (batch: ProgrammingBatch) => void;
  /** The Manager has issued this immutable Start; persist it before POST. */
  onStartId?: (startId: string) => void;
  onPollError?: (message: string) => void;
};

/**
 * EMode Start: lock -> exactly one Batch request -> observe. The Manager
 * plans every attempt, submits each Job once and alone decides, by its Retry
 * and Stop Policy contract, whether another attempt follows. The Browser
 * never retries anything: a lost Batch response is OUTCOME UNKNOWN.
 */
export async function runManagedBatch(
  request: ManagedBatchRequest,
  events: ManagedBatchEvents = {},
  signal?: AbortSignal,
): Promise<ProgrammingBatch> {
  let observed = managerEventRevision();
  let observationFailed = false;
  let bytes: Uint8Array | null = null;
  if (request.file !== null) {
    try {
      bytes = new Uint8Array(await request.file.arrayBuffer());
      if (bytes.length === 0) throw new Error("the selected file is empty");
      events.onLocked?.({ name: request.file.name, size: bytes.length, sha256: await sha256Hex(bytes), source: request.source });
    } catch (reason) {
      throw new ManagedProgrammingBlocked("lock", "file_unreadable",
        `The selected ${request.source === "bundle" ? "Bundle" : "Programming Image"} could not be read: ${errorParts(reason).message}`);
    }
  }
  const common = {
    icpn: request.icpn, alias: request.alias, siteIds: [...request.siteIds],
    retryLimit: request.retryLimit, stopPolicy: request.stopPolicy,
    ...(request.jobTimeoutS == null ? {} : { jobTimeoutS: request.jobTimeoutS }),
    repeat: request.repeat ?? 1, replaceIc: request.replaceIc ?? true,
    ...(request.targets ? { targets: request.targets } : {}),
    ...(request.profile ? { profile: request.profile } : {}),
    ...(request.route ? { route: request.route } : {}),
    ...(request.targetFinalization ? { targetFinalization: request.targetFinalization } : {}),
    ...(request.truncationApproval ? { truncationApproval: request.truncationApproval } : {}),
  };
  const input: BatchInput = request.project
    ? { ...common, operations: request.operations, project: request.project.base64, filename: request.project.filename }
    : request.source === "quick" && request.file
    ? { ...common, operations: request.operations, quick: bytes!, filename: request.file.name }
    : request.file === null && "range" in request
    ? { ...common, operations: ["erase"], ...request.range }
    : request.source === "bundle"
      ? { ...common, operations: request.operations, bundle: bytes! }
      : { ...common, operations: request.operations, image: bytes!, filename: request.file!.name };
  // The Manager issues the start ID first, so a lost Batch answer can be
  // reconciled. Issuing it submits nothing: a failure here is a refusal.
  let startId: string;
  try {
    startId = await issueBatchStart(request.alias);
    if (!/^[0-9a-f]{32}$/.test(startId)) throw new Error("the Manager issued no start ID");
    events.onStartId?.(startId);
  } catch (reason) {
    const { code, message } = errorParts(reason);
    throw new ManagedProgrammingBlocked("plan", code,
      `The Manager did not issue a start ID (${message}); nothing was started.`);
  }
  let batch: ProgrammingBatch;
  try {
    batch = await startProgrammingBatch(input, startId);
  } catch (reason) {
    const { status, code, message } = errorParts(reason);
    // A 4xx is a definite refusal: no Batch exists and no Job was submitted.
    if (status != null && status >= 400 && status < 500) {
      await releaseRefusedStart(startId, request.alias);
      throw new ManagedProgrammingBlocked("plan", code, message);
    }
    throw new ManagedStartOutcomeUnknown(startId,
      `The Batch request outcome is unknown (${message}). Nothing was resubmitted.`,
      { startId, kind: "batch", siteIds: [...request.siteIds],
        operation: "programming", jobBindingSha256: null });
  }
  // The Browser never trusts a Batch answer that names a different Target Set.
  // A mismatched answer is held for read-only reconciliation, never resent.
  const expectedTargets = request.targets ?? [{ ppu_alias: request.alias, site_ids: [...request.siteIds] }];
  const canonical = (targets: readonly ProgrammingBatchTarget[]) => JSON.stringify(
    targets.map(target => ({ ppu_alias: target.ppu_alias, site_ids: [...target.site_ids].sort((a, b) => a - b) }))
      .sort((a, b) => a.ppu_alias.localeCompare(b.ppu_alias)));
  if (batch.start_id !== startId || canonical(batch.targets) !== canonical(expectedTargets)
      || batch.customer_route?.route_id !== request.route?.route_id
      || batch.customer_route?.route_sha256 !== request.route?.route_sha256
      || batch.truncation_approval !== request.truncationApproval
      || batch.project?.project_id !== request.project?.view.project_id
      || Boolean(batch.quick_programming) !== (request.source === "quick")
      || batch.icpn !== request.icpn || JSON.stringify(batch.operations) !== JSON.stringify(request.operations)) {
    throw new ManagedStartOutcomeUnknown(startId,
      "The Manager Batch reply does not match the locked Start/Target Set/IC/Route/Operations; do not resubmit.",
      { startId, kind: "batch", siteIds: [...request.siteIds], operation: "programming", jobBindingSha256: null });
  }
  events.onBatch?.(batch);
  while (batch.outcome == null) {
    await waitForManagerEvents(["batch", "cycle"], observed, MANAGED_POLL_MS, signal,
      observationFailed ? MANAGED_POLL_MS : undefined);
    observed = managerEventRevision();
    if (signal?.aborted) return batch;
    try {
      batch = await getProgrammingBatch(batch.batch_id);
      events.onBatch?.(batch);
      observationFailed = false;
    } catch (reason) {
      observationFailed = true;
      events.onPollError?.(`${errorParts(reason).message}; nothing was resubmitted`);
    }
  }
  return batch;
}

/** Sites of a running Manual Session that wait for the operator's Continue. */
export function awaitingUnits(batch: ProgrammingBatch | null): ProgrammingBatchUnit[] {
  if (!batch || batch.outcome != null) return [];
  return batch.units.filter(unit => unit.cycle?.state === "AWAITING_CONTINUE");
}

/** Identity of one operator "IC replaced" mark: valid for exactly one pause. */
export function continueMarkKey(alias: string, siteId: number, continueSeq: number): string {
  return `${alias}:${siteId}:${continueSeq}`;
}

/**
 * Which waiting Sites one START continues. Only Sites the operator marked
 * "IC replaced" for their CURRENT pause; a Session of one Site is
 * unambiguous, so START alone continues it. A waiting Site that is not
 * marked is never treated as replaced.
 */
export function sitesToContinue<T extends { alias: string; siteId: number; continueSeq: number }>(
  waiting: readonly T[], sessionSites: number, marked: ReadonlySet<string>,
): T[] {
  if (sessionSites === 1) return [...waiting];
  return waiting.filter(site => marked.has(continueMarkKey(site.alias, site.siteId, site.continueSeq)));
}

/**
 * The existing Start, pressed while Sites wait: one Continue per Site the
 * operator marked as replaced, each echoing the pause it answers. The
 * Browser schedules nothing; a refused or lost Continue is reported and
 * never retried here.
 */
export async function continueAwaitingSites(
  batch: ProgrammingBatch, marked: ReadonlySet<string>,
): Promise<{ batch: ProgrammingBatch; continued: ProgrammingBatchUnit[]; errors: string[] }> {
  let latest = batch;
  const continued: ProgrammingBatchUnit[] = [];
  const errors: string[] = [];
  const chosen = sitesToContinue(
    awaitingUnits(batch).map(unit => ({ unit, alias: unit.ppu_alias, siteId: unit.site_id,
      continueSeq: unit.cycle!.continue_seq })),
    batch.units.length, marked);
  for (const { unit } of chosen) {
    try {
      const answer = await continueProgrammingBatch(batch.batch_id, {
        ppu_alias: unit.ppu_alias, site_id: unit.site_id, continue_seq: unit.cycle!.continue_seq,
      });
      latest = answer.batch;
      if (!answer.duplicate) continued.push(unit);
    } catch (reason) {
      errors.push(`${unit.ppu_alias} Site ${unit.site_id}: ${errorParts(reason).message}`);
    }
  }
  return { batch: latest, continued, errors };
}

/** One Site's Cycle progress for display; null before WP-02 Managers. */
export function unitCycleLabel(unit: ProgrammingBatchUnit): string | null {
  const cycle = unit.cycle;
  if (!cycle || cycle.planned <= 1) return null;
  const state = cycle.state === "AWAITING_CONTINUE"
    ? (cycle.wait_reason === "REPLACE_IC" ? "REPLACE IC · press Start"
      : cycle.wait_reason === "FAIL_REVIEW" ? "FAIL · replace IC · press Start"
      : cycle.wait_reason === SITE_DENIED_BEFORE_HARDWARE
        ? "BLOCKED · denied before hardware · not counted · press Start to re-run admission"
      : `WAITING · ${cycle.wait_reason ?? ""} · press Start`)
    : cycle.state === "ENDED" ? (cycle.disposition ?? "ENDED") : "RUNNING";
  return `Cycle ${Math.min(cycle.index, cycle.planned)}/${cycle.planned} · PASS ${cycle.pass} · FAIL ${cycle.fail}`
    + ` · Retry ${cycle.retry_attempts} · Remaining ${cycle.remaining} · ${state}`;
}

/** The system's own FAIL evidence for a paused Site (no operator free text). */
export function unitFailDetail(unit: ProgrammingBatchUnit): string | null {
  const last = unit.cycle?.last;
  if (!last || last.outcome !== "FAIL") return null;
  const receipt = last.receipt;
  return [`Cycle ${last.cycle_index} FAIL`, last.reason, receipt?.job_id ? `Job ${receipt.job_id}` : null,
    receipt?.job_state ? `state ${receipt.job_state}` : null,
    receipt?.flash_result ? `result ${receipt.flash_result}` : null,
    `SAFE_OFF ${safeOffLabel(receipt?.safe_off_state, receipt?.safe_off)}`,
    `${last.attempts} attempt${last.attempts === 1 ? "" : "s"}`].filter(Boolean).join(" · ");
}

export type BatchVerdict = RunVerdict | "PARTIAL" | "STOPPED";

/**
 * One Site's verdict.
 *
 * PASS needs that Site's own Manager outcome AND the evidence the Manager
 * publishes for its last attempt: a PASS attempt, SAFE_OFF verified and a
 * confirmed Job Binding. The Batch carries one `current_run` while its Site
 * lanes run concurrently, so the caller may hold THIS Site's run either from
 * that field or read by run_id (`loadAttemptRun`); when it holds it, the
 * receipt must pass `runVerdict` for exactly the requested list on exactly
 * this PPU and Site as well. A Site that has moved out of the current run is
 * judged on the Manager's record of it - never downgraded for being past.
 */
export function batchSiteVerdict(
  batch: ProgrammingBatch, unit: ProgrammingBatchUnit, run: ProgrammingRun | null,
): { verdict: BatchVerdict; reason: string | null } {
  if (unit.outcome == null) return { verdict: "RUNNING", reason: null };
  if (unit.outcome !== "PASS") return { verdict: unit.outcome, reason: unit.reason };
  return attemptVerdict(batch, unit, run);
}

/**
 * The verdict of one Site's LAST attempt (Run Outcome), whatever the Site
 * lane is doing: a Repeat lane stays open (RUNNING / AWAITING_CONTINUE) after
 * a Cycle's run has passed. A PASS attempt passes only with the evidence
 * `batchSiteVerdict` requires of a PASS Site - the same checks, not a copy.
 */
export function attemptVerdict(
  batch: ProgrammingBatch, unit: ProgrammingBatchUnit, run: ProgrammingRun | null,
): { verdict: RunVerdict; reason: string | null } {
  const attempt = unit.attempts[unit.attempts.length - 1];
  if (!attempt) return { verdict: "FAIL", reason: "ATTEMPT_RECORD_MISSING" };
  if (attempt.outcome == null) return { verdict: "RUNNING", reason: null };
  // U9: the Manager judged the receipt (SAFE_OFF, Binding, Resources,
  // readback, operations); its outcome is the verdict. The Browser checks only
  // that the record it shows is THIS Site of THIS PPU in THIS Batch, so no
  // other Site's evidence is ever displayed as this one's.
  const key = attempt.job_key;
  if (key == null || key.ppu_alias !== unit.ppu_alias || key.site_id !== unit.site_id
      || key.batch_id !== batch.batch_id
      || (run != null && (run.ppu_alias !== unit.ppu_alias || run.site_id !== unit.site_id))) {
    return { verdict: "FAIL", reason: "ATTEMPT_IDENTITY_MISMATCH" };
  }
  return { verdict: attempt.outcome, reason: attempt.reason };
}

/**
 * Batch Statistics v1 of a Manager Batch - the one projection both Consoles
 * show. Cycles come from each Site's Manager counters (a one-Cycle Site from
 * its verified verdict); Job / Retry attempts are the Manager's cumulative
 * totals, never the current Cycle's attempt list.
 */
export function managedBatchStatistics(batch: ProgrammingBatch): BatchStatistics {
  // U9: the Manager's own Cycle counters, never a second tally in the Browser.
  const tally = { settled: 0, pass: 0, fail: 0 };
  for (const unit of batch.units) {
    const site = unitCycleTally(unit.cycle, unit.outcome ?? "RUNNING");
    tally.settled += site.settled;
    tally.pass += site.pass;
    tally.fail += site.fail;
  }
  return batchStatistics({
    mock: batch.ppu_class === "mock",
    sites: batch.units.length,
    repeat: batch.policy.repeat,
    replaceIc: batch.policy.replace_ic_before_next_cycle ?? true,
    tally: batch.cycles ? { settled: batch.cycles.settled, pass: batch.cycles.pass, fail: batch.cycles.fail } : tally,
    jobAttempts: batch.cycles?.attempts ?? batch.counts.attempts,
    retryAttempts: batch.cycles?.retry_attempts
      ?? batch.units.reduce((total, unit) => total + Math.max(0, unit.attempts.length - 1), 0),
    sitesCompleted: batch.cycles?.sites_completed
      ?? batch.units.filter(unit => unit.outcome != null).length,
  });
}

/**
 * The run the Browser holds for one Site, or none.
 *
 * It is the run of THAT Site's last attempt, matched by run_id: the Batch
 * carries one run record at a time, so another Site's run is never read as
 * this Site's evidence.
 */
export function runOfUnit(batch: ProgrammingBatch, unit: ProgrammingBatchUnit): ProgrammingRun | null {
  const run = batch.current_run;
  const attempt = unit.attempts[unit.attempts.length - 1];
  if (!run || !attempt || attempt.run_id == null || run.run_id !== attempt.run_id) return null;
  return run.ppu_alias === unit.ppu_alias && run.site_id === unit.site_id ? run : null;
}

/**
 * The Manager run of one attempt of one Site, for the Log and the Site verdict.
 *
 * The Manager runs the Sites of one PPU in concurrent lanes but a Batch
 * carries only one `current_run`, so a Site whose run is not that one is read
 * from the Manager by its run_id. The run counts only when it is exactly that
 * run on that PPU and Site; anything else is null, never another Site's evidence.
 */
export async function loadAttemptRun(
  batch: ProgrammingBatch, alias: string, siteId: number, runId: string | null | undefined,
  fetchRun: (alias: string, runId: string) => Promise<ProgrammingRun> = getProgrammingRun,
): Promise<ProgrammingRun | null> {
  if (!runId) return null;
  const held = batch.current_run;
  const run = held && held.run_id === runId ? held : await fetchRun(alias, runId);
  return run.run_id === runId && run.ppu_alias === alias && run.site_id === siteId ? run : null;
}

export type RunVerdict = "RUNNING" | "PASS" | "FAIL" | "BLOCKED" | "OUTCOME_UNKNOWN";

/**
 * UI verdict of one run: the Manager's outcome. The Manager accepts a PASS
 * only with its full receipt proof (single submission, verified SAFE_OFF,
 * confirmed Job Binding / Resources, readback, operations, Read output);
 * U9 removed the Browser's second copy of those checks.
 */
export function runVerdict(run: ProgrammingRun): { verdict: RunVerdict; reason: string | null } {
  if (run.outcome == null) return { verdict: "RUNNING", reason: null };
  return { verdict: run.outcome, reason: run.reason };
}

/** Real Manager / PPU progress only; null when the PPU has not reported any. */
export function runProgressPercent(run: ProgrammingRun): number | null {
  const value = run.job?.progress_percent;
  return typeof value === "number" && Number.isFinite(value) ? Math.max(0, Math.min(100, value)) : null;
}

/**
 * This Site's own PPU progress, never another Site's.
 *
 * Prefers the Manager's per-unit projection of the Site's latest attempt;
 * falls back to the Batch's `current_run` when it is this Site's run (older
 * Managers). null when neither reports any progress for that attempt.
 */
export function unitProgressPercent(batch: ProgrammingBatch, unit: ProgrammingBatchUnit): number | null {
  const own = ownUnitProgress(unit);
  if (own) {
    const value = own.progress_percent;
    if (typeof value === "number" && Number.isFinite(value)) return Math.max(0, Math.min(100, value));
  }
  const held = runOfUnit(batch, unit);
  return held ? runProgressPercent(held) : null;
}

/** The running stage of this Site's latest attempt; null once it has an outcome. */
export function unitStageLabel(batch: ProgrammingBatch, unit: ProgrammingBatchUnit): string | null {
  const last = unit.attempts[unit.attempts.length - 1];
  if (!last || last.outcome != null) return null;
  const own = ownUnitProgress(unit);
  const stage = own?.stage ?? own?.job_state;
  if (stage) return String(stage).toUpperCase();
  const held = runOfUnit(batch, unit);
  return held && held.outcome == null ? runStageLabel(held) : null;
}

export type StageStatus = { name: "erase" | "program" | "verify"; state: "pending" | "running" | "completed" | "failed" };

/** Each Site uses only its latest attempt; a terminal PASS comes from its judged Receipt. */
export function unitStageStatuses(batch: ProgrammingBatch, unit: ProgrammingBatchUnit): StageStatus[] {
  const own = ownUnitProgress(unit);
  const held = runOfUnit(batch, unit);
  const job = own ?? held?.job;
  const jobId = own?.job_id ?? held?.job?.job_id;
  const jobAttempt = own?.job_attempt ?? held?.job?.attempt;
  const events = job?.stage_events ?? [];
  const states: Partial<Record<StageStatus["name"], string>> = {};
  let session: string | null = null;
  let sequence = 0;
  for (const event of events) {
    if (event.attempt !== jobAttempt) continue; // PPU retries have separate Sessions.
    if (event.job_id !== jobId || event.site_id !== unit.site_id
        || !(batch.operations ?? []).includes(event.stage)
        || !event.session_id || (session !== null && session !== event.session_id)
        || event.sequence !== sequence + 1) break;
    session = event.session_id;
    sequence = event.sequence;
    const previous = states[event.stage];
    if ((event.state === "started" && previous == null)
        || (event.state !== "started" && previous === "started")) {
      states[event.stage] = event.state;
    } else break;
  }
  // Old Manager/PPU snapshots have no event list; their terminal Receipt is
  // still authoritative and no in-flight stage is invented.
  const verdict = batchSiteVerdict(batch, unit, held).verdict;
  // A Read Memory Batch (operations null) has no E/P/V stage rows.
  return (batch.operations ?? []).map(name => {
    const event = states[name];
    const state = verdict === "PASS" ? "completed"
      : event === "completed" ? "completed"
      : event === "failed" ? "failed"
      : event === "started" ? "running" : "pending";
    return { name, state };
  });
}

function ownUnitProgress(unit: ProgrammingBatchUnit) {
  const last = unit.attempts[unit.attempts.length - 1];
  const own = unit.progress;
  if (!last || !own || own.attempt !== last.attempt) return null;
  return last.run_id == null || own.run_id === last.run_id ? own : null;
}

export function runStageLabel(run: ProgrammingRun): string {
  if (run.outcome != null) return run.outcome.replace("_", " ");
  const last = run.steps[run.steps.length - 1];
  if (run.job?.stage) return String(run.job.stage).toUpperCase();
  return (last?.step ?? run.state).toUpperCase();
}

const BLOCK_GUIDANCE: Record<string, string> = {
  ppu_not_enabled: "The PPU is not commissioned; complete Validate & Enable in PPU → Registration.",
  bootstrap_pairing_required: "This Manager holds no valid Controller credential for this PPU (PPU → Platform → Local Owner Enrollment).",
  bootstrap_authentication_rejected: "The PPU rejected this Manager's Controller credential. Complete Local Owner Enrollment in PPU → Platform.",
  bootstrap_authentication_unavailable: "The PPU authentication status could not be verified. Check its connection and try again.",
  bootstrap_authentication_invalid: "The PPU authentication evidence is invalid. Programming was blocked.",
  ppu_runtime_not_active: "The PPU Runtime is not active.",
  programmer_identity_not_reported: "The PPU software does not report which programming engine it runs. Update the PPU to the version of this Controller.",
  programmer_identity_unavailable: "The PPU did not report its installed programming engines. Wait until its update or start has ended and try again.",
  programmer_not_installed: "The programming engine that this Profile needs is not ready on the PPU.",
  programmer_version_mismatch: "The PPU has another version of the programming engine than this Controller trusts. Update both to the same release.",
  programmer_identity_mismatch: "The programming engine on the PPU differs from the released one. Nothing was started.",
  ppu_recovery_required: "The PPU Active Asset Set requires explicit recovery (PPU → Platform).",
  programming_route_not_found: "No Programming Route declares this IC on this Site.",
  operation_not_in_profile: "No Programming Profile for this IC and Site declares the selected Operations.",
  operations_invalid: "The selected Operations are not a supported combination.",
  resource_activation_requires_image: "The PPU does not hold these Programming Resources yet. Run a Job with a Programming Image (Program) first; an Erase-only or Read Job cannot activate Resources.",
  job_binding_invalid: "The address range is outside the Flash range of the Programming Profile.",
  pacing_exceeds_job_time: "The Programming Pacing is too long for this Image: writing it cannot end within the time of one Job. Lower the pacing, use a smaller Image or set a longer Job Timeout.",
  bundle_resource_not_qualified: "The Bundle's Programming Resources differ from the qualified Programming Route for this IC and Site. A Bundle declaration cannot replace hardware qualification.",
  image_format_unsupported: "This Image format cannot be programmed here: a physical PPU takes raw binary and Intel HEX, a Mock PPU raw binary only. S19 and ELF files are not supported; nothing was started.",
  bundle_incompatible: "The Bundle is not an admissible canonical Bundle v3 for this IC and Site.",
  programming_outcome_unknown_unresolved: "An earlier run on this PPU ended OUTCOME UNKNOWN. Reconcile and acknowledge it before programming again.",
  programming_run_in_progress: "Another programming run is in progress on this PPU.",
  programming_batch_in_progress: "Another programming Batch is in progress on this PPU.",
  programming_continue_stale: "That Site is no longer waiting for this Continue; the view was refreshed and nothing was started.",
  programming_batch_stopping: "Stop Queuing was requested; nothing was started.",
  ppu_resource_identity_unknown: "The PPU Resource identity could not be read; nothing was changed.",
  ppu_runtime_resource_identity_unsupported: "The PPU Runtime does not report a verified Resource identity.",
  maintenance_authorization_required: "This Control Station session is not authorized for PPU writes.",
};

/** Exact, operator-facing reason for a refused plan or start; keeps the Manager detail. */
export function describeBlocked(error: ManagedProgrammingBlocked): string {
  const guidance = error.code ? BLOCK_GUIDANCE[error.code] : undefined;
  const code = error.code ? `${error.code}: ` : "";
  return guidance ? `${code}${guidance} (${error.message})` : `${code}${error.message}`;
}
