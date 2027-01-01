"use client";

import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { getManagerEventsStatus, observeManagerEvents, subscribeManagerEventsStatus } from "../manager-events";
import { beginBatchExecutionActivity } from "../batch-execution-activity";
import type { DeviceSearchResult } from "../device-catalog-api";
import { useI18n } from "../i18n";
import { useJobSetting } from "../workspace-session";
import { factoryTopologyForClass } from "../fleet/managed-factory-backend";
import { BatchSummary } from "../operator-ui/batch-summary";
import { OperatorPanelHeader } from "../operator-ui/operator-panel";
import { ProgrammingJobPanel } from "../operator-ui/programming-job-panel";
import { ProgrammingBatchReceiptLookup } from "../operator-ui/programming-run-view";
import { PROGRAMMING_SOURCE_ACCEPT } from "../operator-ui/programming-source-selector";
import { ProjectFiles, runSetup, SetupSummary, setupRows, type OpenProject } from "../operator-ui/programming-project";
import { saveFilePicker, writeFile } from "../operator-ui/save-file";
import { recordConsoleEvent, type ConsoleEvent } from "../operator-ui/production-log-api";
import { batchStatistics, statisticsKpis, statisticsMeta } from "../programming/batch-statistics";
import {
  awaitingUnits,
  batchSiteVerdict,
  continueAwaitingSites,
  continueMarkKey,
  sitesToContinue,
  managedBatchStatistics,
  runOfUnit,
  describeBlocked,
  loadManagedTopology,
  loadPlatformAvailability,
  loadProgrammingRoutes,
  MANAGED_JOB_POLICY,
  decideStartReconciliation,
  ManagedProgrammingBlocked,
  ManagedStartOutcomeUnknown,
  platformAvailability,
  routeDeclaring,
  routesAvailability,
  routeSequenceOperations,
  routeSupportsIc,
  runManagedBatch,
  runManagedRead,
  unitStageStatuses,
  unitStageLabel,
  unitCycleLabel,
  unitFailDetail,
  runStageLabel,
  runVerdict,
  siteCapability,
  siteLabel,
  sourceFileReadiness, localizedSourceFileReason,
  type LockedInput,
  type ManagedAvailability,
  type ManagedBatchRequest,
  type ManagedTopology,
  type ProgrammingBatch,
  type ProgrammingRun,
  type ProgrammingSource,
  type RoutesState,
  type StartIdentity,
} from "../programming/managed-programming";
import {
  acknowledgeProgrammingRun,
  getStartReconciliation,
  voidStart,
  MAX_REPEAT,
  MAX_RETRY_LIMIT,
  normalizeOperations,
  operationsTakeImage,
  SEQUENCE_OPERATIONS,
  stopProgrammingBatch,
  unreleasedMessage,
  type SequenceOperation,
  type StopPolicy,
} from "./bundle-programming-api";
import EngineeringLogPanel, {
  engineeringLogCategoryLabel,
  type EngineeringLogCategory,
  type EngineeringLogEntry,
} from "./engineering-log-panel";
import {
  ProgrammingProfileSelector, type ProfileSelection,
} from "./programming-profile-editor";
import type { CompletionPolicy, ProgrammingProfileView } from "./bundle-programming-api";
import "./programming-workspace-base.css";
import "./programming-workspace-v2.css";

// EMode Single PPU Programming on the formal backend.
// Console -> BFF -> Manager Registry / Fleet / Programming Routes -> Manager
// programming plan + run. This component imports no PPU Gateway client: the
// Browser cannot submit, retry or cancel a Job on a PPU directly.

const TOPOLOGY_POLL_MS = 3000;
const PLATFORM_RETRY_MS = 5000;
const MAX_LOG_ENTRIES = 1000;
// Catalog Level is not a programming gate; the Programming Route decides.
const PICKER_LEVELS: Array<1 | 2 | 3> = [1, 2, 3];
// Three basic Operations, freely combined; the order is always E -> P -> V and
// the whole selection runs as ONE programming Job. Read is not one of them.
const OPERATION_LABELS: Record<SequenceOperation, { code: string; label: string }> = {
  erase: { code: "E", label: "Erase" },
  program: { code: "P", label: "Program" },
  verify: { code: "V", label: "Verify" },
};
const ALL_OPERATIONS: Record<SequenceOperation, boolean> = { erase: true, program: true, verify: true };

type ConnectionState = "connecting" | "online" | "offline";
type Phase = "idle" | "locking" | "planning" | "starting" | "running";
type ReadPhase = "idle" | "choosing" | "planning" | "running" | "saving";
// One line per Site: the evidence (Job, SHA256, SAFE_OFF) lives in the Log.
type SiteRead = {
  status: "PASS" | "FAIL" | "BLOCKED" | "OUTCOME UNKNOWN" | "SAVE FAILED";
  detail: string;
  /** Verified bytes offered as a Browser download (no Save File Picker, or the write failed). */
  download: { url: string; filename: string } | null;
};
type Readiness = { ready: boolean; label: string; reason: string };
type RunContext = { alias: string; siteIds: number[]; startedAt: number; finishedAt: number | null };

// A Start request whose answer was lost (timeout, 5xx, dropped connection): the
// Manager may or may not have submitted a Job. The Manager stays the authority
// (one-shot plan, journal, one active run per PPU, OUTCOME UNKNOWN latch); this
// hold only keeps THIS Console from sending another write to the PPU until the
// operator reconciles it. It is stored so a reload cannot drop it.
const START_HOLD_KEY = "plasma.emode.start-outcome-unknown.v1";
// The hold is UX recovery only: it remembers WHICH Manager start to ask about.
// Whether that start ran, and how it ended, is the Manager's journal alone.
type StartHold = {
  alias: string;
  /** Every Site the lost Start was for. A READ holds exactly one. */
  siteIds: number[];
  /** Written by releases before PR-C, when a Batch was one Site. */
  siteId?: number;
  kind: "READ" | "PROGRAMMING"; detail: string; at: string;
  /** Manager-issued start ID (run plan ID / Batch start ID); null: not reconcilable. */
  startId: string | null;
  jobBindingSha256: string | null;
};

/** A hold stored before this release holds one Site; it still blocks. */
function holdSites(hold: StartHold): number[] {
  if (Array.isArray(hold.siteIds) && hold.siteIds.length) return hold.siteIds;
  return hold.siteId == null ? [] : [hold.siteId];
}
type HoldStep = { startId: string; action: "ACKNOWLEDGE_RUN" | "VOID" };
let heldStarts: Record<string, StartHold> = {};

function readStartHolds(): Record<string, StartHold> {
  try {
    const parsed: unknown = JSON.parse(window.localStorage.getItem(START_HOLD_KEY) ?? "{}");
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      heldStarts = { ...heldStarts, ...(parsed as Record<string, StartHold>) };
    }
  } catch {
    // Storage unavailable: the hold still lives for this page.
  }
  return heldStarts;
}

function writeStartHolds(next: Record<string, StartHold>) {
  heldStarts = next;
  try {
    if (Object.keys(next).length) window.localStorage.setItem(START_HOLD_KEY, JSON.stringify(next));
    else window.localStorage.removeItem(START_HOLD_KEY);
  } catch {
    // Storage unavailable: the hold still lives for this page.
  }
}

function formatElapsed(milliseconds: number | null): string {
  if (milliseconds === null || milliseconds < 0) return "00:00:00";
  const total = Math.floor(milliseconds / 1000);
  return [Math.floor(total / 3600), Math.floor((total % 3600) / 60), total % 60]
    .map(value => String(value).padStart(2, "0")).join(":");
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB (${bytes} B)`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MiB (${bytes} B)`;
}

/** Format shown next to the picked file; only what the Browser exposes (never a local path). */
function fileFormat(file: File, source: ProgrammingSource): string {
  const extension = /\.([A-Za-z0-9]{1,8})$/.exec(file.name)?.[1]?.toLowerCase();
  if (source === "bundle") return extension === "zip" ? "Canonical Bundle v3 (.zip)" : `Bundle (.${extension ?? "?"})`;
  return extension === "bin" ? "Raw binary (.bin)" : extension === "hex" ? "Intel HEX (.hex)" : `Binary image (.${extension ?? "no extension"})`;
}

/** Wall-clock time of a user action (Start); never read while rendering. */
function wallClock(): number {
  return Date.now();
}

function notReady(label: string, reason: string): Readiness {
  return { ready: false, label, reason };
}

function fromAvailability(availability: ManagedAvailability): Readiness | null {
  return availability.ready ? null : notReady(availability.label, availability.reason);
}

export default function ManagedProgrammingWorkspace() {
  const { locale, t } = useI18n();
  const liveUpdates = useSyncExternalStore(subscribeManagerEventsStatus, getManagerEventsStatus, () => "polling" as const);

  const [connection, setConnection] = useState<ConnectionState>("connecting");
  const [topology, setTopology] = useState<ManagedTopology | null>(null);
  const [topologyError, setTopologyError] = useState<string | null>(null);
  const [selectedAlias, setSelectedAlias] = useJobSetting<string | null>("emode.alias", null);
  const [routesByAlias, setRoutesByAlias] = useState<Record<string, RoutesState>>({});
  const [platform, setPlatform] = useState<{ alias: string; availability: ManagedAvailability; checkedAt: string } | null>(null);
  const [platformRequest, setPlatformRequest] = useState(0);

  const [targetDevice, setTargetDevice] = useJobSetting<DeviceSearchResult | null>("emode.targetDevice", null);
  // An IC of the Controller's local list; it has no Catalog facts, only its ICPN.
  const [customerIc, setCustomerIc] = useJobSetting<string | null>("emode.customerIc", null);
  const [source, setSource] = useJobSetting<ProgrammingSource>("emode.source", "image");
  // The open Project file (#2052). Null with source "project": a new one is being made.
  const [openedProject, setOpenedProject] = useJobSetting<OpenProject | null>("emode.project", null);
  const [file, setFile] = useJobSetting<File | null>("emode.file", null);
  // EMode covers many Sites of ONE PPU: the Manager runs them as one Batch in
  // concurrent per-Site lanes (bounded by the PPU job limit) and judges each
  // Site on its own.
  const [chosenSiteIds, setChosenSiteIds] = useJobSetting<number[]>("emode.siteIds", []);
  const [checkedOperations, setCheckedOperations] = useJobSetting("emode.operations", ALL_OPERATIONS);

  const [phase, setPhase] = useState<Phase>("idle");
  const [locked, setLocked] = useState<LockedInput | null>(null);
  const [run, setRun] = useState<ProgrammingRun | null>(null);
  // Batch Policy: Manager-owned Repeat (Cycles per Site), Retry and Stop Policy.
  const [repeatCount, setRepeatCount] = useJobSetting("emode.repeatCount", "1");
  const [replaceIc, setReplaceIc] = useJobSetting("emode.replaceIc", true);
  // Manual Repeat: Sites the operator marked "IC replaced", per pause.
  const [replacedMarks, setReplacedMarks] = useState<ReadonlySet<string>>(new Set());
  const [retryLimit, setRetryLimit] = useJobSetting("emode.retryLimit", 0);
  const [stopPolicy, setStopPolicy] = useJobSetting<StopPolicy>("emode.stopPolicy", { kind: "never" });
  // Programming Profile v2: the selected saved Profile (or built-in) and this
  // Batch's explicit Completion Policy (NO_RESET unless chosen).
  const [profileSelection, setProfileSelection] = useJobSetting<ProfileSelection | null>("emode.profile", null);
  const [finalization, setFinalization] = useJobSetting<CompletionPolicy>("emode.finalization", "NO_RESET");
  const [profileViews, setProfileViews] = useState<ProgrammingProfileView[]>([]);
  const [batch, setBatch] = useState<ProgrammingBatch | null>(null);
  const [stopping, setStopping] = useState(false);
  const [runContext, setRunContext] = useState<RunContext | null>(null);
  const [blockedMessage, setBlockedMessage] = useState<string | null>(null);
  const [startUnknown, setStartUnknown] = useState<string | null>(null);
  const [unresolved, setUnresolved] = useState<ProgrammingRun | null>(null);
  const [acknowledging, setAcknowledging] = useState(false);
  // null until the stored holds are read: nothing may start before that.
  const [startHolds, setStartHolds] = useState<Record<string, StartHold> | null>(null);
  const [releasingHold, setReleasingHold] = useState(false);
  // The explicit second operator step the Manager's last answer asked for.
  const [holdStep, setHoldStep] = useState<HoldStep | null>(null);
  const [statusNote, setStatusNote] = useState<string | null>(null);

  // READ: an independent Job per Site row, never part of the Batch above.
  const [readPhase, setReadPhase] = useState<ReadPhase>("idle");
  const [readSiteId, setReadSiteId] = useState<number | null>(null);
  const [siteReads, setSiteReads] = useState<Record<number, SiteRead>>({});

  const [logs, setLogs] = useState<EngineeringLogEntry[]>([]);
  const [clock, setClock] = useState(() => Date.now());
  const [setupCollapsed, setSetupCollapsed] = useState(false);
  const [jobCollapsed, setJobCollapsed] = useState(false);
  const [operationView, setOperationView] = useState(false);

  const startLock = useRef(false);
  const continueLock = useRef(false);
  const readUrls = useRef(new Map<number, string>());
  const logSequence = useRef(0);
  const abortRef = useRef<AbortController | null>(null);

  const appendLog = useCallback((message: string, error = false, category: EngineeringLogCategory = "SYS") => {
    const time = new Date().toLocaleTimeString("en-GB", { hour12: false });
    setLogs(current => [
      { id: ++logSequence.current, at: Date.now(), text: `${time}  [${engineeringLogCategoryLabel(category)}] ${message}`, error, category },
      ...current,
    ].slice(0, MAX_LOG_ENTRIES));
  }, []);

  useEffect(() => {
    const timer = window.setInterval(() => setClock(Date.now()), 500);
    return () => window.clearInterval(timer);
  }, []);

  useEffect(() => () => {
    abortRef.current?.abort();
    for (const url of readUrls.current.values()) URL.revokeObjectURL(url);
  }, []);

  useEffect(() => {
    const timer = window.setTimeout(() => setStartHolds(readStartHolds()), 0);
    // A hold taken in another tab of this Browser blocks this tab too.
    const onStorage = (event: StorageEvent) => {
      if (event.key === null || event.key === START_HOLD_KEY) setStartHolds({ ...readStartHolds() });
    };
    window.addEventListener("storage", onStorage);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("storage", onStorage);
    };
  }, []);

  // Registry + Fleet: the only topology source.
  useEffect(() => {
    const controller = new AbortController();
    let stopped = false;
    let announced = false;
    async function refresh() {
      try {
        const next = factoryTopologyForClass(await loadManagedTopology(), "physical");
        if (stopped) return;
        setTopology(next);
        setTopologyError(null);
        setConnection("online");
        if (!announced) {
          announced = true;
          const sites = next.ppus.reduce((total, ppu) => total + ppu.siteCount, 0);
          appendLog(`[MANAGER] Registry · ${next.facilities.length} Facilities · ${next.ppus.length} PPUs · ${sites} Sites`, false, "NET");
        }
      } catch (reason) {
        if (stopped) return;
        const message = reason instanceof Error ? reason.message : "Manager Registry unavailable";
        setTopologyError(message);
        setConnection("offline");
        if (announced || logSequence.current === 0) appendLog(`[MANAGER] Registry unavailable · ${message}`, true, "NET");
        announced = false;
        throw reason;
      }
    }
    void observeManagerEvents(["fleet"], TOPOLOGY_POLL_MS, refresh, controller.signal);
    return () => {
      stopped = true;
      controller.abort();
    };
  }, [appendLog]);

  // Programming Routes and Platform admission of the scoped PPU (reads only).
  const programmingAlias = topology?.ppus.some(item => item.alias === selectedAlias) ? selectedAlias : null;
  useEffect(() => {
    if (!programmingAlias) return;
    const alias = programmingAlias;
    let stopped = false;
    void loadProgrammingRoutes(alias).then(state => {
      if (!stopped) setRoutesByAlias(current => ({ ...current, [alias]: state }));
    });
    return () => { stopped = true; };
  }, [programmingAlias]);

  // The Platform status makes the PPU verify every installed Bundle, so it is
  // read for a selection, a changed Fleet state, a Recheck and after a run.
  // Only an unreadable or passing (maintenance) status is retried.
  // The Manager and PPU judge every Start themselves; this is display only.
  const fleetState = topology?.ppus.find(item => item.alias === programmingAlias)?.availability.code ?? null;
  useEffect(() => {
    if (!programmingAlias) return;
    const alias = programmingAlias;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function refresh() {
      const availability = await loadPlatformAvailability(alias);
      if (stopped) return;
      setPlatform({ alias, availability, checkedAt: new Date().toLocaleTimeString() });
      if (["platform-unknown", "maintenance"].includes(availability.code)) timer = setTimeout(refresh, PLATFORM_RETRY_MS);
    }
    void refresh();
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
    };
  }, [programmingAlias, fleetState, platformRequest]);

  const ppu = topology?.ppus.find(item => item.alias === selectedAlias) ?? null;
  const facility = topology?.facilities.find(item => item.facilityId === ppu?.facilityId) ?? null;
  const routesState = selectedAlias ? routesByAlias[selectedAlias] ?? null : null;
  const routes = routesState?.routes ?? null;
  const platformState = platform && platform.alias === selectedAlias
    ? platform.availability
    : platformAvailability(null, null);
  const project = source === "project" ? openedProject : null;
  const icpn = project?.view.icpn ?? targetDevice?.icpn ?? targetDevice?.identifier ?? customerIc ?? null;
  // One place decides Config, Route and fixed Job settings for every source.
  const setup = useMemo(() => runSetup({ source, project, file, views: profileViews,
    selection: profileSelection, state: routesState }), [source, project, file, profileViews, profileSelection, routesState]);
  const runRoutes = setup.routes;
  const startHold = ppu && startHolds ? startHolds[ppu.alias] ?? null : null;
  const reading = readPhase !== "idle";
  // One Site, one Job: a Batch run and a READ Job lock each other out.
  const active = phase !== "idle" || reading;
  const programmingRunning = phase === "running";
  // Never carry a stale selection to a different PPU after a class change.
  // An active transaction keeps its identity; its observation is not cancelled.
  useEffect(() => {
    if (!topology || active || startLock.current) return;
    if (selectedAlias && topology.ppus.some(item => item.alias === selectedAlias)) return;
    const next = topology.ppus[0]?.alias ?? null;
    if (selectedAlias === next) return;
    const timer = window.setTimeout(() => {
      if (startLock.current || continueLock.current) return;
      setChosenSiteIds([]);
      setSelectedAlias(next);
      // A settled projection belongs to its original PPU, never the fallback.
      setBatch(null);
      setRun(null);
      setRunContext(null);
      setLocked(null);
      for (const url of readUrls.current.values()) URL.revokeObjectURL(url);
      readUrls.current = new Map();
      setSiteReads({});
    }, 0);
    return () => window.clearTimeout(timer);
  }, [topology, selectedAlias, active, setChosenSiteIds, setSelectedAlias]);

  async function requirePhysicalPpus(aliases: readonly string[]) {
    const fresh = factoryTopologyForClass(await loadManagedTopology(), "physical");
    setTopology(fresh);
    if (!aliases.length || !aliases.every(alias => fresh.ppus.some(item => item.alias === alias))) {
      throw new ManagedProgrammingBlocked("plan", "PPU_CLASS_CHANGED", "PPU class or enrollment changed; operation refused. Nothing was submitted.");
    }
    return fresh;
  }
  useEffect(() => {
    if (!programmingRunning) return;
    const timer = window.setTimeout(() => setOperationView(true), 0);
    return () => window.clearTimeout(timer);
  }, [programmingRunning]);
  // The global mode-switch guard: an EMode Batch or READ holds the same
  // execution lease as a PMode Batch until its Manager answer is terminal.
  useEffect(() => (active ? beginBatchExecutionActivity() : undefined), [active]);

  const capabilities = useMemo(
    () => new Map((ppu?.sites ?? []).map(site => [site.site_id, siteCapability(site, runRoutes, icpn)] as const)),
    [ppu, runRoutes, icpn],
  );
  // Selection is the operator's Target Set, not the current Fleet readiness
  // projection. A stale busy Site after a terminal Batch must block the next
  // Start instead of silently shrinking the request to the ready subset.
  const siteIds = useMemo(
    () => [...chosenSiteIds].sort((left, right) => left - right),
    [chosenSiteIds],
  );
  const unavailableSiteIds = siteIds.filter(id => !capabilities.get(id)?.programmable);
  // Only Operations a committed Route Profile declares can be selected, and a
  // Batch is one list for every Site in it: an Operation only SOME Sites
  // declare is not offered, because the Manager would refuse that Site alone.
  const selectedProfile = setup.profile;
  // The selected Profile may permit fewer operations than its Route declares.
  const profileOperationsKey = selectedProfile?.view.profile.memory.regions[0]?.operations.join(",") ?? null;
  const routeOperations = useMemo(() => {
    if (!siteIds.length) return routeSequenceOperations(runRoutes, icpn, null);
    return siteIds
      .map(id => routeSequenceOperations(runRoutes, icpn, id))
      .reduce((shared, declared) => shared.filter(item => declared.includes(item)));
  }, [runRoutes, icpn, siteIds]);
  const declaredOperations = profileOperationsKey == null ? routeOperations
    : routeOperations.filter(item => profileOperationsKey.split(",").includes(item));
  // Fixed by the Project or Config: never what the checkboxes said before.
  const wanted = (item: SequenceOperation) => setup.job ? setup.job.operations.includes(item) : checkedOperations[item];
  const selectedOperations = setup.job?.operations ?? SEQUENCE_OPERATIONS.filter(
    item => wanted(item) && declaredOperations.includes(item));
  const runRetryLimit = setup.job?.retry_limit ?? retryLimit;
  const runFinalization = setup.job?.target_finalization ?? finalization;
  const operations = normalizeOperations(selectedOperations);
  const needsImage = operations != null && operationsTakeImage(operations);
  // One IC Profile may serve multiple PPU-reported Sites; each has an independent Job.
  const jobRoutes = operations ? siteIds.map(id => routeDeclaring(runRoutes, icpn, id, operations)) : [];
  const jobRoute = jobRoutes.length && jobRoutes.every(route => route != null) ? jobRoutes[0] : null;
  // Erase carries ONE range for the whole Batch, so every selected Site must
  // declare the same Flash range; otherwise the range would be wrong for one.
  const rangesAgree = jobRoute != null && jobRoutes.every(
    route => route?.flash_base === jobRoute.flash_base && route?.flash_size === jobRoute.flash_size);

  // What a Batch run and a READ Job both need of the PPU, before any Site.
  const ppuBlock: Readiness | null = (() => {
    if (phase !== "idle") return notReady("RUNNING", "A programming run is in progress; this selection is locked.");
    if (reading) return notReady("READING", "A READ Job is in progress on this PPU.");
    if (connection !== "online" || !topology) {
      return notReady("MANAGER OFFLINE", topologyError ?? "Connecting to the Manager Registry.");
    }
    if (!ppu) return notReady("NO PPU", "No commissioned PPU is registered. Register one in PPU → Registration.");
    if (!startHolds) return notReady("CHECKING", "Checking for an unreconciled Start request.");
    if (startHold) {
      return notReady("OUTCOME UNKNOWN",
        `A ${startHold.kind} Start request on this PPU has an unknown outcome. Nothing is submitted to this PPU until it is reconciled and acknowledged.`);
    }
    const unavailable = fromAvailability(ppu.availability) ?? fromAvailability(platformState)
      ?? fromAvailability(routesAvailability(routesState));
    if (unavailable) return unavailable;
    if (unresolved && unresolved.ppu_alias === ppu.alias && !unresolved.acknowledged) {
      return notReady("OUTCOME UNKNOWN",
        "The previous run on this PPU ended OUTCOME UNKNOWN. Reconcile the PPU and acknowledge it; nothing is resubmitted.");
    }
    if (!icpn) return source === "project" && setup.block ? notReady(setup.block.label, setup.block.reason)
      : notReady("NO TARGET", "Select a Target IC.");
    return null;
  })();
  const baseBlock = ppuBlock
    ?? (setup.block ? notReady(setup.block.label, setup.block.reason) : null)
    ?? (!routeSupportsIc(runRoutes, icpn) ? notReady("NO ROUTE",
      `No Programming Route declares ${icpn}; this IC cannot be programmed on a managed PPU yet.`) : null)
    ?? (!siteIds.length ? notReady("NO SITE", `Select at least one Site qualified for ${icpn}.`)
      : unavailableSiteIds.length ? notReady("SITE NOT READY",
        `${unavailableSiteIds.map(siteLabel).join(", ")}: wait for the Manager Fleet to report ready, or explicitly deselect unavailable Sites. Nothing is submitted to a subset.`) : null);

  const readiness: Readiness = (() => {
    if (baseBlock) return baseBlock;
    if (!declaredOperations.length) {
      return notReady("OPERATIONS UNAVAILABLE",
        `No Programming Route declares Erase, Program or Verify for ${icpn} on this Site.`);
    }
    if (!selectedOperations.length) return notReady("NO OP", "Select at least one of Erase, Program and Verify.");
    if (!operations) {
      return notReady("OPERATIONS INVALID",
        "Erase + Verify without Program is not supported: Verify compares the IC with the Programming Image, "
        + "which an erased IC can never equal. Add Program, or run Erase alone (it proves the range blank).");
    }
    if (!jobRoute) {
      const missing = siteIds.filter((_id, index) => jobRoutes[index] == null).map(siteLabel).join(", ");
      return notReady("NO ROUTE",
        `No single Programming Route declares ${operations.join(" + ")} for ${icpn} on ${missing || "this Site"}.`);
    }
    if (!needsImage && !rangesAgree) {
      return notReady("RANGE DIFFERS",
        "The selected Sites declare different Flash ranges. An Erase Batch carries one range for every "
        + "Site, so run them as separate Batches.");
    }
    if (!needsImage || project) return { ready: true, label: "BATCH READY", reason: "" };
    const sourceBlock = sourceFileReadiness(source, file);
    if (sourceBlock) return notReady(sourceBlock.label, localizedSourceFileReason(sourceBlock, t));
    return { ready: true, label: "BATCH READY", reason: "" };
  })();

  /** Why READ is unavailable on this Site right now; null when it can start. */
  function readBlockReason(id: number): string | null {
    if (ppuBlock) return ppuBlock.reason;
    const capability = capabilities.get(id);
    return capability?.programmable ? null : capability?.reason ?? "The Site is not available.";
  }

  function dropSiteRead(id: number) {
    const url = readUrls.current.get(id);
    if (url) URL.revokeObjectURL(url);
    readUrls.current.delete(id);
    setSiteReads(current => {
      const next = { ...current };
      delete next[id];
      return next;
    });
  }

  function clearReadState() {
    for (const url of readUrls.current.values()) URL.revokeObjectURL(url);
    readUrls.current = new Map();
    setSiteReads({});
  }

  function holdStart(alias: string, sites: number[], kind: StartHold["kind"], detail: string, identity: StartIdentity | null) {
    const next = { ...readStartHolds(), [alias]: {
      alias, siteIds: [...sites], kind, detail, at: new Date().toISOString(),
      startId: identity?.startId ?? null, jobBindingSha256: identity?.jobBindingSha256 ?? null,
    } };
    writeStartHolds(next);
    setStartHolds(next);
    setHoldStep(null);
  }

  // Operator reconciliation of a lost Start answer, decided by the Manager.
  // Every click asks the Manager (read-only) what became of that exact start.
  // The hold is released only when the Manager proves the start was never
  // admitted, or names the run / Batch it became with a definite result or an
  // acknowledged OUTCOME UNKNOWN, AND the Site is idle with no Job. A Site
  // being idle is never enough. The two writes (acknowledge the Manager run,
  // void an unstarted start) are separate explicit operator clicks and are
  // only sent when the fresh answer still asks for them.
  async function reconcileStartHold(step: "RECONCILE" | HoldStep["action"]) {
    if (!startHold || releasingHold || active) return;
    const hold = startHold;
    const label = `${hold.kind} Start ${hold.startId ?? "without a Manager start ID"} on PPU ${hold.alias}`;
    const keep = (why: string) => {
      setStatusNote(`The Start hold on PPU ${hold.alias} was kept: ${why}.`);
      appendLog(`[RECONCILE] HOLD KEPT · ${label} · ${why}`, true, "USR");
    };
    setReleasingHold(true);
    try {
      if (!hold.startId) {
        setHoldStep(null);
        keep("it was recorded without a Manager start ID, so the Manager cannot reconcile it");
        return;
      }
      const held = { ...hold, siteIds: holdSites(hold) };
      let answer = await getStartReconciliation(hold.startId);
      let decision = decideStartReconciliation(held, answer);
      if (step === "ACKNOWLEDGE_RUN" && decision.action === "ACKNOWLEDGE_RUN") {
        const runId = decision.runId;
        await requirePhysicalPpus([hold.alias]);
        const acknowledged = await acknowledgeProgrammingRun(hold.alias, runId);
        setUnresolved(current => current?.run_id === runId && acknowledged.acknowledged ? null : current);
        answer = await getStartReconciliation(hold.startId);
        decision = decideStartReconciliation(held, answer);
      } else if (step === "VOID" && decision.action === "VOID") {
        await requirePhysicalPpus([hold.alias]);
        answer = await voidStart(hold.startId, hold.alias);
        appendLog(`[VOID] ${label} was voided on the Manager before admission; it can never start`, false, "USR");
        decision = decideStartReconciliation(held, answer);
      }
      setHoldStep(decision.action === "ACKNOWLEDGE_RUN" || decision.action === "VOID"
        ? { startId: hold.startId, action: decision.action } : null);
      if (decision.action !== "RELEASE") {
        keep(decision.summary);
        return;
      }
      const fresh = await requirePhysicalPpus([hold.alias]);
      const target = fresh.ppus.find(item => item.alias === hold.alias);
      // EVERY Site the lost Start was for must read idle. One busy Site is
      // enough to keep the hold: the Manager may still be on it.
      const siteRefusal = holdSites(held).map(id => {
        const site = target?.sites.find(item => item.site_id === id);
        if (!site || !site.enabled) return `${siteLabel(id)} is not reported enabled by the PPU`;
        if (site.current_job_id || site.state !== "idle") {
          return `${siteLabel(id)} is ${site.state.toUpperCase()}${site.current_job_id ? ` (Job ${site.current_job_id})` : ""}`;
        }
        return null;
      }).find(reason => reason != null) ?? null;
      const refusal = !target ? "the PPU is not in the Manager Registry"
        : !target.availability.ready ? `${target.availability.label} — ${target.availability.reason}`
        : siteRefusal;
      if (refusal) {
        keep(`${decision.summary}, but ${refusal}`);
        return;
      }
      const next = { ...readStartHolds() };
      delete next[hold.alias];
      writeStartHolds(next);
      setStartHolds(next);
      setStatusNote(null);
      appendLog(`[RECONCILE] ${label} reconciled with the Manager · ${decision.summary} · ${holdSites(held).map(siteLabel).join(", ") || "no Site recorded"} idle, no Job (Manager Fleet)`, false, "USR");
    } catch (reason) {
      keep(`the Manager could not be asked (${reason instanceof Error ? reason.message : "request failed"})`);
    } finally {
      setReleasingHold(false);
    }
  }

  function clearRunState() {
    setLocked(null);
    setBatch(null);
    setRun(null);
    setRunContext(null);
    setBlockedMessage(null);
    setStartUnknown(null);
    setStatusNote(null);
  }

  function recordSelection(alias: string | null, event: ConsoleEvent, detail: string,
    category: EngineeringLogCategory = "USR", error = false) {
    recordConsoleEvent(alias, "EMode", event, detail,
      () => appendLog(`${detail} · [NOT SAVED]`, error, category));
  }

  function selectAlias(alias: string | null) {
    if (active || alias === selectedAlias || (alias && !topology?.ppus.some(item => item.alias === alias))) return;
    setSelectedAlias(alias);
    setChosenSiteIds([]);
    clearRunState();
    clearReadState();
    if (alias) recordSelection(alias, "TARGET_SELECTED", `[TARGET] SELECT · PPU ${alias}`);
  }

  function selectFacility(facilityId: string) {
    const next = topology?.facilities.find(item => item.facilityId === facilityId);
    selectAlias(next?.ppus[0]?.alias ?? null);
  }

  function selectTargetDevice(device: DeviceSearchResult | null) {
    if (active) return;
    setTargetDevice(device);
    // A Config belongs to one exact IC.
    if ((device?.icpn ?? device?.identifier ?? null) !== icpn) setProfileSelection(null);
    clearRunState();
    clearReadState();
    if (device) recordSelection(programmingAlias, "IC_SELECTED",
      `[TARGET IC] SELECT · ${device.vendor} / ${device.icpn ?? device.identifier}`);
  }

  // Switching the Programming Source only clears local state. It never plans,
  // deploys, flashes or creates a Job.
  function changeSource(next: ProgrammingSource) {
    if (active || next === source) return;
    setSource(next);
    setFile(null);
    clearRunState();
    setOpenedProject(null);
    recordSelection(programmingAlias, "SOURCE_SELECTED",
      `[SOURCE] ${next.toUpperCase()} · previous file and plan cleared`);
  }

  function selectFile(next: File | null) {
    if (active) return;
    setFile(next);
    clearRunState();
    recordSelection(programmingAlias, "IMAGE_SELECTED",
      next ? `[IMG] SELECT ${source.toUpperCase()} · ${next.name} · ${next.size} B` : "[IMG] CLEAR");
  }

  function toggleOperation(item: SequenceOperation) {
    if (active) return;
    const next = { ...checkedOperations, [item]: !checkedOperations[item] };
    setCheckedOperations(next);
    clearRunState();
    const list = SEQUENCE_OPERATIONS.filter(name => next[name] && declaredOperations.includes(name));
    recordSelection(programmingAlias, "OPERATIONS_SELECTED",
      `[OPS] ${list.length ? list.map(name => name.toUpperCase()).join(" → ") : "none"}`);
  }

  function updateSiteSelection(next: number[]) {
    if (active) return;
    setChosenSiteIds(next);
    clearRunState();
    // A Batch over fewer Sites than before can no longer reach the old
    // threshold, so the Stop Policy falls back to the Batch's Site count.
    setStopPolicy(current => (current.kind === "failed_sites" && current.threshold > next.length
      ? (next.length ? { kind: "failed_sites", threshold: next.length } : { kind: "never" })
      : current));
    recordSelection(programmingAlias, "SITES_SELECTED",
      `[SITE] SELECTION · ${next.length ? next.map(siteLabel).join(", ") : "none"}`);
  }

  function toggleSite(id: number) {
    if (active || (!chosenSiteIds.includes(id) && !capabilities.get(id)?.programmable)) return;
    updateSiteSelection(chosenSiteIds.includes(id)
      ? chosenSiteIds.filter(item => item !== id)
      : [...chosenSiteIds, id].sort((left, right) => left - right));
  }

  // Manual Repeat: Start pressed while Sites wait continues ONLY the Sites
  // the operator marked "IC replaced" (a one-Site Session needs no mark).
  // The Manager submits each next Cycle through its own gates.
  async function continueSites() {
    if (!batch || continueLock.current) return;
    continueLock.current = true;
    try {
      if (batch.ppu_class !== "physical") throw new Error("The Batch is not a physical PPU Batch; Continue refused.");
      await requirePhysicalPpus(batch.units.map(unit => unit.ppu_alias));
      const result = await continueAwaitingSites(batch, replacedMarks);
      setBatch(result.batch);
      if (result.continued.length) {
        appendLog(`[CONTINUE] ${result.continued.map(unit => `${siteLabel(unit.site_id)} after Cycle ${unit.cycle?.last?.cycle_index ?? "—"} ${unit.cycle?.last?.outcome ?? ""}`).join(", ")} · operator replaced IC`, false, "USR");
      }
      for (const error of result.errors) appendLog(`[CONTINUE] REFUSED · ${error} · nothing was started`, true, "USR");
      setReplacedMarks(new Set());
    } catch (reason) {
      const message = reason instanceof Error ? reason.message : "Fleet unavailable";
      setStatusNote(message);
      appendLog(`[CONTINUE] REFUSED · ${message}`, true, "USR");
    } finally {
      continueLock.current = false;
    }
  }

  async function start(truncationApproval?: string) {
    if (awaitingUnits(batch).length) {
      await continueSites();
      return;
    }
    // Double-click protection: the lock is taken synchronously, before any await.
    if (startLock.current || !readiness.ready || !ppu || !siteIds.length || !icpn || !operations || !jobRoute
      || (needsImage && !file && !project) || repeatValue == null) return;
    // Only a SAVED Profile revision is ever sent; the Manager freezes it.
    const profileFields = { profile: selectedProfile?.reference ?? null, targetFinalization: runFinalization, route: setup.route };
    // Erase only addresses the selected Profile's Region (built-in: the Route window).
    const eraseRange = selectedProfile
      ? { address: selectedProfile.region.address, length: selectedProfile.region.size }
      : { address: jobRoute.flash_base, length: jobRoute.flash_size };
    startLock.current = true;
    const policy = { retryLimit: runRetryLimit, jobTimeoutS: setup.job?.job_timeout_s, stopPolicy, repeat: repeatValue, replaceIc };
    const started = [...siteIds];
    const request: ManagedBatchRequest = project
      ? { alias: ppu.alias, siteIds: started, icpn, operations, source, file: null, project, ...policy, route: setup.route }
      : needsImage && file
      ? { alias: ppu.alias, siteIds: started, icpn, operations, source, file, ...policy, ...profileFields }
      // Erase only: no Programming Image; the whole Flash range of the Profile.
      : {
        alias: ppu.alias, siteIds: started, icpn, operations: ["erase"], source, file: null,
        range: eraseRange, ...policy, ...profileFields,
      };
    if (truncationApproval) request.truncationApproval = truncationApproval;
    const context: RunContext = { alias: ppu.alias, siteIds: started, startedAt: wallClock(), finishedAt: null };
    const abort = new AbortController();
    abortRef.current = abort;
    clearRunState();
    setRunContext(context);
    setPhase("locking");
    try {
      await requirePhysicalPpus([request.alias]);
      const final = await runManagedBatch(request, {
        onLocked: input => {
          setLocked(input);
          setPhase("planning");
        },
        onBatch: next => {
          setBatch(next);
          setRun(next.current_run);
          setPhase(next.attempts.length ? "running" : "starting");
          setStatusNote(null);
        },
        onPollError: message => setStatusNote(message),
      }, abort.signal);
      // D1: the Batch, its attempts, Cycles and results reach this Log as the
      // Manager's own event lines; the Console composes no production line.
      if (final.outcome === "OUTCOME_UNKNOWN" && final.current_run) setUnresolved(final.current_run);
    } catch (reason) {
      if (reason instanceof ManagedProgrammingBlocked) {
        const message = describeBlocked(reason);
        setBlockedMessage(message);
        appendLog(`[BLOCKED] ${reason.stage.toUpperCase()} · ${message} · no Job was submitted`, true);
      } else if (reason instanceof ManagedStartOutcomeUnknown) {
        setStartUnknown(reason.message);
        holdStart(context.alias, context.siteIds, "PROGRAMMING", reason.message, reason.identity);
        appendLog(`[OUTCOME UNKNOWN] ${reason.message}`, true);
      } else {
        const message = reason instanceof Error ? reason.message : "Programming failed";
        setBlockedMessage(message);
        appendLog(`[ERROR] ${message}`, true);
      }
    } finally {
      setRunContext(current => current ? { ...current, finishedAt: Date.now() } : current);
      setPhase("idle");
      setPlatformRequest(current => current + 1);
      startLock.current = false;
    }
  }

  // Stop queuing: no further attempt is submitted. A submitted Job is never
  // cancelled, its lease never released and the PPU never reset by this.
  async function stopQueuing() {
    if (!batch || batch.outcome != null || batch.stop_requested || stopping) return;
    setStopping(true);
    try {
      const next = await stopProgrammingBatch(batch.batch_id);
      setBatch(next);
      appendLog(`[STOP QUEUING] Batch ${next.batch_id} · no further attempt will be submitted · the running Job is not cancelled`, false, "USR");
    } catch (reason) {
      setStatusNote(`Stop queuing failed: ${reason instanceof Error ? reason.message : "request failed"}`);
    } finally {
      setStopping(false);
    }
  }

  // READ on one Site row: choose the destination first, then one independent
  // Job over the whole Flash range of the Programming Route. Cancelling the
  // Save File Picker submits nothing.
  async function readSite(id: number) {
    const route = routeDeclaring(routes, icpn, id, ["read"]);
    // Same synchronous lock as Start: a double click never submits twice.
    if (startLock.current || readBlockReason(id) != null || !ppu || !icpn || !route) return;
    startLock.current = true;
    const alias = ppu.alias;
    const address = route.flash_base;
    const length = route.flash_size;
    const label = siteLabel(id);
    const suggestedName = `read-${icpn}-${alias}-site${id}.bin`.replace(/[^A-Za-z0-9._-]/g, "_");
    const finish = (status: SiteRead["status"], detail: string, download: SiteRead["download"] = null) => {
      if (download) readUrls.current.set(id, download.url);
      setSiteReads(current => ({ ...current, [id]: { status, detail, download } }));
    };
    const offerDownload = (data: Uint8Array, filename: string) => ({
      url: URL.createObjectURL(new Blob([data.slice().buffer], { type: "application/octet-stream" })),
      filename,
    });
    dropSiteRead(id);
    setReadSiteId(id);
    setReadPhase("choosing");
    try {
      let handle: FileSystemFileHandle | null = null;
      const picker = saveFilePicker();
      if (picker) {
        try {
          handle = await picker({
            suggestedName,
            types: [{ description: "Binary image", accept: { "application/octet-stream": [".bin"] } }],
          });
        } catch (reason) {
          if ((reason as { name?: string } | null)?.name === "AbortError") {
            appendLog(`[READ] CANCELLED · ${label} · no file was chosen · no Job was submitted`, false, "USR");
            return;
          }
          const detail = reason instanceof Error ? reason.message : "unknown error";
          if ((reason as { name?: string } | null)?.name !== "SecurityError") {
            // Permission denied (or any other refusal): the destination was not granted, so nothing is read.
            finish("BLOCKED", `The Save File Picker was refused: ${detail}. No Job was submitted.`);
            appendLog(`[READ] BLOCKED · ${label} · the Save File Picker was refused (${detail}) · no Job was submitted`, true);
            return;
          }
          appendLog(`[READ] ${label} · this Browser blocks the Save File Picker here (${detail}) · the verified binary will be offered as a download`, true);
        }
      } else {
        appendLog(`[READ] ${label} · this Browser has no Save File Picker · the verified binary will be offered as a download`, false, "SYS");
      }
      const abort = new AbortController();
      abortRef.current = abort;
      setReadPhase("planning");
      await requirePhysicalPpus([alias]);
      const result = await runManagedRead({ alias, siteId: id, icpn, address, length }, {
        onRun: next => setReadPhase(next.outcome == null ? "running" : "saving"),
        onPollError: message => setStatusNote(message),
      }, abort.signal);
      const { verdict, reason } = runVerdict(result.run);
      const output = result.run.receipt?.read_output ?? null;
      // The READ Run's result is the Manager's RUN.RESULT line; only this
      // Browser's own check of the downloaded bytes is noted here.
      if (result.downloadError) appendLog(`[READ] ${label} · binary rejected: ${result.downloadError}`, true);
      if (result.run.outcome === "OUTCOME_UNKNOWN") setUnresolved(result.run);
      if (verdict !== "PASS") {
        finish(verdict === "RUNNING" ? "FAIL" : verdict === "OUTCOME_UNKNOWN" ? "OUTCOME UNKNOWN" : verdict,
          reason ?? "The READ Job did not pass.");
        if (handle) appendLog(`[READ] ${label} · nothing was written to ${handle.name}`, true);
        return;
      }
      if (!result.data) {
        // PASS without bytes that re-hash to the receipt SHA256 is not a usable READ.
        finish("FAIL", result.downloadError ?? "No verified binary is available.");
        if (handle) appendLog(`[READ] ${label} · nothing was written to ${handle.name}`, true);
        return;
      }
      const filename = output?.filename ?? suggestedName;
      if (!handle) {
        finish("PASS", "SHA256 verified. Use SAVE to download the binary.", offerDownload(result.data, filename));
        appendLog(`[READ] ${label} · ${result.data.length} B verified · offered as Browser download ${filename}`, false, "DAT");
        return;
      }
      try {
        await writeFile(handle, new Blob([result.data.slice().buffer], { type: "application/octet-stream" }));
        finish("PASS", `SHA256 verified; saved to ${handle.name}.`);
        recordSelection(alias, "READ_SAVED",
          `[READ] SAVED · ${label} · ${handle.name} · ${result.data.length} B · SHA256 ${output?.sha256 ?? "—"}`, "DAT");
      } catch (reason) {
        const message = reason instanceof Error ? reason.message : "write failed";
        finish("SAVE FAILED", `The verified binary could not be written to ${handle.name}: ${message}. Use SAVE to download it.`,
          offerDownload(result.data, filename));
        appendLog(`[READ] SAVE FAILED · ${label} · ${handle.name} · ${message} · the verified binary is offered as a download instead`, true);
      }
    } catch (reason) {
      const blocked = reason instanceof ManagedProgrammingBlocked;
      const unknown = reason instanceof ManagedStartOutcomeUnknown;
      const message = blocked ? `Not started — ${describeBlocked(reason)}`
        : unknown ? `OUTCOME UNKNOWN — ${reason.message} Check the PPU before reading again.`
        : reason instanceof Error ? reason.message : "READ failed";
      finish(blocked ? "BLOCKED" : unknown ? "OUTCOME UNKNOWN" : "FAIL", message);
      // A lost Start answer is not a FAIL: hold every further Start on this PPU.
      if (unknown) holdStart(alias, [id], "READ", reason.message, reason.identity);
      appendLog(`[READ] ${label} · ${message}`, true);
    } finally {
      setReadPhase("idle");
      setReadSiteId(null);
      startLock.current = false;
    }
  }

  async function acknowledge() {
    if (!unresolved || acknowledging) return;
    setAcknowledging(true);
    try {
      await requirePhysicalPpus([unresolved.ppu_alias]);
      const next = await acknowledgeProgrammingRun(unresolved.ppu_alias, unresolved.run_id);
      setUnresolved(next.acknowledged ? null : next);
      setRun(current => current?.run_id === next.run_id ? next : current);
    } catch (reason) {
      setStatusNote(reason instanceof Error ? reason.message : "Acknowledge failed");
    } finally {
      setAcknowledging(false);
    }
  }

  const elapsed = runContext ? (runContext.finishedAt ?? clock) - runContext.startedAt : null;
  const sourceLabel = source === "bundle" ? "Bundle" : "Image";
  const imageName = file?.name
    ?? (source === "bundle" ? t("programming.chooseBundle") : t("programming.chooseImage"));
  const imageHint = locked
    ? `Locked ${locked.source} · ${locked.size} B · SHA256 ${locked.sha256}`
    : operations && !needsImage
      ? t("programming.eraseHint")
    : source === "bundle"
      ? t("programming.bundleHint")
      : t("programming.imageHint");
  const repeatParsed = /^\d+$/.test(repeatCount.trim()) ? Number(repeatCount.trim()) : NaN;
  const repeatValue = Number.isSafeInteger(repeatParsed) && repeatParsed >= 1 && repeatParsed <= MAX_REPEAT
    ? repeatParsed : null;
  // Batch Statistics v1, shared with PMode: Replace IC is IC-oriented with
  // YIELD; Same-IC Debug is Cycle-oriented with a Cycle PASS rate, no YIELD.
  const statistics = batch
    ? managedBatchStatistics(batch)
    : batchStatistics({
      sites: runContext?.siteIds.length ?? siteIds.length,
      repeat: repeatValue ?? 1,
      replaceIc,
    });
  const kpis = statisticsKpis(statistics, formatElapsed(elapsed));
  const waiting = awaitingUnits(batch);
  const continuing = batch?.ppu_class === "physical" && ppu ? sitesToContinue(
    waiting.map(unit => ({ unit, alias: unit.ppu_alias, siteId: unit.site_id, continueSeq: unit.cycle!.continue_seq })),
    batch.units.length, replacedMarks).map(item => item.unit) : [];
  const policyNote = locale === "zh-TW"
    ? `每次 Attempt 為獨立 Job（attempts = ${MANAGED_JOB_POLICY.attempts} · auto retry ${MANAGED_JOB_POLICY.auto_retry}）。Retry：僅在明確 FAIL、SAFE_OFF 已驗證且 Site 已釋放時，由 Manager 以新的 Plan／Job 重試；OUTCOME UNKNOWN 永不重送。Stop Policy 與 STOP QUEUING 只停止尚未提交的 Attempt，不取消執行中的 Job。Repeat：每個 Site 的 Cycle 數（1–10000，FAIL 也計入一個 Cycle，Retry 不另計）；每個 Cycle 結束後更換 IC 並按 START 繼續。`
    : `Each attempt is its own Job (attempts = ${MANAGED_JOB_POLICY.attempts} · auto retry ${MANAGED_JOB_POLICY.auto_retry}). Retry: the Manager submits a new Plan / Job only after a definite FAIL with SAFE_OFF verified and the Site released; OUTCOME UNKNOWN is never resubmitted. Stop Policy and STOP QUEUING only stop attempts that are not submitted yet; a running Job is never cancelled. Repeat: Cycles per Site (1–10000; a FAIL settles one Cycle, Retries never add one); after each Cycle replace the IC and press START to continue.`;
  const fileDetails = file ? `${formatBytes(file.size)} · ${fileFormat(file, source)}` : null;
  const phaseLabel = waiting.length ? "WAITING · REPLACE IC" : phase === "locking" ? "LOCKING" : phase === "planning" ? "PLANNING"
    : phase === "starting" ? "STARTING" : run && run.outcome == null ? runStageLabel(run) : readiness.label;

  return (
    <section className="engineeringProgramming engineeringProgrammingV2" data-programming-backend="manager" data-manager-observation={liveUpdates}>
      <main className="productionProgrammingV2">
        <header className="productionProgrammingHeader engineeringProgrammingV2Header">
          <h1>{t("programming.singlePpu")}</h1>
          <div className={`engineeringGateway ${connection}`} role="status" aria-label="Programming Backend">
            <span className="onlineDot" />
            <output data-testid="managed-backend">
              Manager Registry · {connection === "online" ? "ONLINE" : connection === "offline" ? "OFFLINE" : "CONNECTING"}
              {ppu ? ` · PPU ${ppu.alias}` : ""}
            </output>
            <b>EMode</b>
          </div>
        </header>

        <BatchSummary
          items={kpis}
          ariaLabel="Engineering Batch Summary"
          title={t("programming.batchSummary")}
          meta={`${runContext ? "Current Run" : "Run Preview"} · ${statisticsMeta(statistics)} · ${statistics.sites} ${t("programming.lanes")}`}
          actions={<>
            {batch && !active && batch.outcome != null && <ProgrammingBatchReceiptLookup key={batch.batch_id} batchId={batch.batch_id} />}
            <button type="button" className="programmingOperationViewToggle" aria-pressed={operationView} onClick={() => {
              if (operationView) { setSetupCollapsed(false); setJobCollapsed(false); }
              setOperationView(current => !current);
            }}>{t(operationView ? "programming.setupView" : "programming.operationView")}</button>
          </>}
        />
        <div className={`productionProgrammingWorkflow ${operationView ? "programmingOperationWorkflow" : ""}`}>
          <section className={`productionProgrammingCard targetingCard ${setupCollapsed ? "is-collapsed" : ""} ${operationView ? "programmingOperationSetupHidden" : ""}`}>
            <OperatorPanelHeader
              number={1}
              title={t("programming.systemSetup")}
              actions={(
                <button
                  type="button"
                  className="engineeringPanelToggle"
                  aria-label={`${setupCollapsed ? "Expand" : "Collapse"} System Setup`}
                  aria-expanded={!setupCollapsed}
                  onClick={() => setSetupCollapsed(current => !current)}
                >{t(setupCollapsed ? "pmode.showSelection" : "pmode.hideSelection")}{setupCollapsed ? " ⌄" : " ⌃"}</button>
              )}
            />
            <div className="cardBody" hidden={setupCollapsed}>
              <h2>{t("programming.topology")}</h2>
              <label className="workflowField">
                <span>{t("programming.selectFacility")}:</span>
                <select
                  aria-label="Engineering Facility"
                  value={facility?.facilityId ?? ""}
                  disabled={!topology || active}
                  onChange={event => selectFacility(event.target.value)}
                >
                  {(topology?.facilities ?? []).map(item => <option key={item.facilityId} value={item.facilityId}>{item.displayName}</option>)}
                </select>
              </label>
              <label className="workflowField">
                <span>{t("programming.selectPpu")}:</span>
                <select
                  aria-label="Engineering PPU"
                  value={ppu?.alias ?? ""}
                  disabled={!facility || active}
                  onChange={event => selectAlias(event.target.value)}
                >
                  {(facility?.ppus ?? []).map(item => (
                    <option key={item.alias} value={item.alias}>
                      {item.alias} — {item.ppuId ?? "PPU ID unknown"} — {item.siteCount} Sites — {item.availability.label}
                    </option>
                  ))}
                </select>
              </label>
              <button type="button" className="programmingOperationViewToggle targetingSelectAll" title={t("programming.selectEligibleHint")} disabled={active || !ppu || !ppu.sites.some(site => capabilities.get(site.site_id)?.programmable)} onClick={() => updateSiteSelection((ppu?.sites ?? []).filter(site => siteIds.includes(site.site_id) || capabilities.get(site.site_id)?.programmable).map(site => site.site_id))}>{t("programming.selectAllSites")}</button>
              <div className="topologyFoot" aria-label="Selected Engineering PPU">
                <b>{facility?.displayName ?? "No Facility"} / {ppu?.displayName ?? "No PPU"}</b>
                {' · '}Manager Alias: {ppu?.alias ?? "—"}{' · '}PPU ID: {ppu?.ppuId ?? "—"}{' · '}{ppu?.siteCount ?? 0} Sites
                {' · '}{ppu ? (ppu.online ? "PPU ONLINE" : "PPU OFFLINE") : "—"}
                {' · '}System Topology: {topology?.facilities.length ?? 0} Facilities | {topology?.ppus.length ?? 0} PPUs
                {' | '}{(topology?.ppus ?? []).reduce((total, item) => total + item.siteCount, 0)} Sites
                {' · '}Platform {platformState.label}, last checked {platform?.alias === selectedAlias ? platform?.checkedAt : "—"}{' '}
                <button type="button" className="programmingOperationViewToggle" disabled={!programmingAlias || active} onClick={() => setPlatformRequest(current => current + 1)}>Recheck</button>
              </div>
            </div>
          </section>

          <div className="productionProgrammingRight">
            <ProgrammingJobPanel
              mode="engineering"
              title={t("pmode.programmingJob")}
              collapsed={operationView || jobCollapsed}
              onToggleCollapsed={() => { if (operationView) { setOperationView(false); setJobCollapsed(false); } else setJobCollapsed(current => !current); }}
              expandLabel={locale === "zh-TW" ? "展開" : "Show"}
              collapseLabel={locale === "zh-TW" ? "收合" : "Hide"}
              targetDevice={targetDevice}
              onTargetChange={selectTargetDevice}
              targetDisabled={active}
              targetPlaceholder={t("programming.targetSearch")}
              targetLabel={t("pmode.targetIc")}
              targetLevels={PICKER_LEVELS}
              fixedIcpn={project?.view.icpn}
              customerIc={{ value: customerIc, onChange: value => {
                if (active) return;
                setCustomerIc(value);
                if (value !== icpn) setProfileSelection(null);
                clearRunState();
                clearReadState();
              } }}
              profile={(<>
                <div hidden={source === "quick" || project != null}>
                  <ProgrammingProfileSelector
                    mode="engineering"
                    alias={ppu?.alias ?? null}
                    icpn={icpn}
                    customerRoutes={routesState?.customerRoutes ?? []}
                    disabled={active}
                    selection={profileSelection}
                    onSelect={next => { setProfileSelection(next); clearRunState(); }}
                    finalization={source === "project" || setup.job ? null : finalization}
                    onFinalization={setFinalization}
                    onProfiles={setProfileViews}
                  />
                </div>
                <SetupSummary setup={setup} project={project} />
              </>)}
              project={source !== "project" ? null : (
                <ProjectFiles
                  alias={ppu?.alias ?? null}
                  disabled={active}
                  project={project}
                  onProject={next => { setOpenedProject(next); setFile(null); clearRunState(); }}
                  file={file}
                  icpn={icpn}
                  config={{
                    // The Official Config by its class; a Customer Config by its saved revision.
                    value: !icpn || !selectedProfile?.view.job ? null
                      : selectedProfile.reference ? { profile_id: selectedProfile.reference.profile_id, revision: selectedProfile.reference.revision }
                      : selectedProfile.view.official ? { official: "physical" } : null,
                    reason: !icpn ? "Select a Target IC." : "Select the Official Config, or a Config that is saved with its Job Settings.",
                  }}
                />
              )}
              imageLabel={t("programming.source")}
              source={{ value: source, disabled: active, onChange: changeSource }}
              image={{
                name: imageName,
                title: imageName,
                source: file ? `user_${source}` : "none",
                hint: imageHint,
                details: fileDetails,
                browseLabel: file ? t("programming.changeFile") : t("pmode.browse"),
                browseDisabled: active,
                inputDisabled: active,
                inputAriaLabel: `Engineering Programming ${sourceLabel} file`,
                accept: PROGRAMMING_SOURCE_ACCEPT[source],
                onFileChange: next => selectFile(next),
              }}
              operationsLabel={t("pmode.operations")}
              operations={SEQUENCE_OPERATIONS.map(item => ({
                key: item,
                code: OPERATION_LABELS[item].code,
                label: t(`programming.${item}`),
                // An Operation no Route declares stays unchecked and disabled: never a fake capability.
                checked: wanted(item) && (declaredOperations.includes(item) || !siteIds.length),
                disabled: active || setup.job != null || (siteIds.length > 0 && !declaredOperations.includes(item)),
                ariaLabel: `Engineering operation ${item}`,
                onChange: () => toggleOperation(item),
              }))}
              policyLabel={t("pmode.batchPolicy")}
              policy={{
                repeatLabel: t("pmode.repeat"),
                repeatValue: repeatCount,
                repeatDisabled: active,
                repeatAriaLabel: "Repeat Count",
                onRepeatChange: setRepeatCount,
                replaceIc: {
                  label: t("programming.replaceIc"),
                  checked: replaceIc,
                  disabled: active,
                  ariaLabel: "Replace IC before next Cycle",
                  onChange: setReplaceIc,
                },
                retryLabel: t("pmode.retry"),
                retryValue: String(runRetryLimit),
                retryDisabled: active || setup.job != null,
                retryMax: MAX_RETRY_LIMIT,
                retryAriaLabel: "Site Retry Limit",
                onRetryChange: value => {
                  const parsed = Number.parseInt(value, 10);
                  setRetryLimit(Number.isFinite(parsed) ? Math.min(MAX_RETRY_LIMIT, Math.max(0, parsed)) : 0);
                },
                stopLabel: t("pmode.stopPolicy"),
                stopValue: stopPolicy.kind === "never" ? "never" : String(stopPolicy.threshold),
                stopDisabled: active,
                stopAriaLabel: "Engineering Stop Policy",
                // A threshold no Batch could reach is not a policy: the list
                // stops at the number of Sites this Batch actually covers.
                stopOptions: [
                  { value: "never", label: t("pmode.never") },
                  ...siteIds.map((_id, index) => ({
                    value: String(index + 1),
                    label: `${index + 1} failed Site${index === 0 ? "" : "s"}`,
                  })),
                ],
                onStopChange: value => {
                  const threshold = Number.parseInt(value, 10);
                  setStopPolicy(Number.isFinite(threshold) && threshold >= 1 && threshold <= siteIds.length
                    ? { kind: "failed_sites", threshold }
                    : { kind: "never" });
                },
                note: policyNote,
              }}
              startLabel={waiting.length
                ? continuing.length ? `START · CONTINUE ${continuing.map(unit => siteLabel(unit.site_id)).join(", ")}`
                  : "START · MARK THE REPLACED SITE(S)"
                : t("pmode.start")}
              startDisabled={waiting.length ? !continuing.length : !readiness.ready || repeatValue == null}
              startConfirmation={waiting.length ? null : {
                identity: JSON.stringify({ alias: ppu?.alias, siteIds, icpn, operations, source, repeat: repeatValue, retry: runRetryLimit, jobTimeout: setup.job?.job_timeout_s, stop: stopPolicy, replaceIc, project: project?.view.project_id, profile: selectedProfile?.reference, route: setup.route?.route_sha256, finalization: runFinalization, eraseRange: jobRoute ? [jobRoute.flash_base, jobRoute.flash_size] : null }),
                file: needsImage ? file : null,
                rows: [
                  [t("programming.targets"), `${ppu?.alias ?? "—"} · ${siteIds.length} Sites: ${siteIds.join(", ")}`],
                  [t("pmode.targetIc"), icpn ?? "—"],
                  [t("programming.file"), project ? project.view.programming_image.filename : needsImage ? file?.name ?? "—" : t("programming.noFile")],
                  [t("pmode.operations"), operations?.join(" → ").toUpperCase() ?? "—"],
                  [t("pmode.repeat"), String(repeatValue ?? 1)], [t("pmode.retry"), String(runRetryLimit)],
                  [t("pmode.stopPolicy"), stopPolicy.kind === "never" ? t("pmode.never") : String(stopPolicy.threshold)],
                  [t("programming.replaceIc"), replaceIc ? "YES" : "NO"],
                  ...setupRows(setup, project, operations, locale),
                  [t("programming.finalization"), runFinalization],
                ],
              }}
              onStart={start}
              truncation={active ? null : batch?.truncation}
              statusLabel={t("pmode.batchStatus")}
              statusValue={phaseLabel}
              statusClassName={`readiness-${readiness.ready ? "batch-ready" : phase !== "idle" ? "running" : "programming-unavailable"}`}
              abortLabel={batch?.stop_requested && batch.outcome == null ? t("programming.stopRequested") : t("programming.stopQueuing")}
              abortDisabled={!batch || batch.outcome != null || batch.stop_requested || stopping}
              onAbort={stopQueuing}
            />

            {!readiness.ready && phase === "idle" && (
              <div className="engineeringBoundaryNote warning" role="status" data-testid="managed-readiness">
                <b>{readiness.label}</b><span>{readiness.reason}</span>
                {!active && ppu && unavailableSiteIds.length > 0 && (
                  <button type="button" onClick={() => updateSiteSelection(siteIds.filter(id => capabilities.get(id)?.programmable))}>
                    {t("programming.deselectUnavailable")}
                  </button>
                )}
              </div>
            )}
            {blockedMessage && (
              <div className="warning engineeringOperationWarning" role="alert" data-testid="managed-blocked">
                <span>Not started — no Job was submitted. {blockedMessage}</span>
              </div>
            )}
            {batch && unreleasedMessage(batch) && (
              <div className="warning engineeringOperationWarning" role="alert" data-testid="managed-release-unconfirmed">
                <span>{unreleasedMessage(batch)}</span>
              </div>
            )}
            {startUnknown && (
              <div className="warning engineeringOperationWarning" role="alert" data-testid="managed-start-unknown">
                <span>OUTCOME UNKNOWN — {startUnknown} Check the PPU before programming again.</span>
              </div>
            )}
            {startHold && (
              <div className="warning engineeringOperationWarning" role="alert" data-testid="managed-start-hold">
                <span>
                  OUTCOME UNKNOWN — the {startHold.kind} Start request on PPU {startHold.alias} · {holdSites(startHold).map(siteLabel).join(", ") || "no Site recorded"} got
                  no answer ({startHold.detail}) It may or may not have reached the PPU. Nothing is submitted to this PPU
                  until the Manager reconciles Start {startHold.startId ?? "(no Manager start ID recorded)"}.
                </span>
                <button type="button" className="engineeringAcknowledge" disabled={releasingHold || active} onClick={() => void reconcileStartHold("RECONCILE")}>
                  Reconcile Start with Manager
                </button>
                {holdStep && holdStep.startId === startHold.startId && (
                  <button type="button" className="engineeringAcknowledge" data-testid="managed-start-hold-step"
                    disabled={releasingHold || active} onClick={() => void reconcileStartHold(holdStep.action)}>
                    {holdStep.action === "VOID" ? "Void the unstarted Start" : "Acknowledge Run reconciliation"}
                  </button>
                )}
              </div>
            )}
            {startHolds && topology && Object.keys(startHolds).some(alias => !topology.ppus.some(item => item.alias === alias)) && (
              <div className="warning engineeringOperationWarning" role="alert" data-testid="foreign-start-hold">
                {locale === "zh-TW" ? "其他 PPU 類別的未解決 Start 仍保留；本頁不會提交或解除該交易。" : "An unresolved Start outside this console’s physical scope remains recorded. No submission or release from this console."}
              </div>
            )}
            {statusNote && <div className="warning engineeringOperationWarning" role="status" data-testid="managed-status-note">{statusNote}</div>}
          </div>
        </div>

        {unresolved && !unresolved.acknowledged && (
          <div className="warning engineeringOperationWarning" role="alert" data-testid="managed-unresolved">
            <span>
              Run {unresolved.run_id} on PPU {unresolved.ppu_alias} ended OUTCOME UNKNOWN. Nothing was resubmitted.
              Reconcile the PPU through the normal recovery procedure, then acknowledge.
            </span>
            <button type="button" className="engineeringAcknowledge" disabled={acknowledging || !topology?.ppus.some(item => item.alias === unresolved.ppu_alias)} onClick={() => void acknowledge()}>Acknowledge reconciliation</button>
          </div>
        )}

        <section className="productionProgrammingCard liveSiteStatus overviewCard" aria-label="Engineering Site status">
          <OperatorPanelHeader
            number={3}
            title="LIVE SITE STATUS"
            meta={`${ppu?.displayName ?? "Selected PPU"} · ${ppu?.sites.length ?? 0} Sites · Selected ${siteIds.length} · parallel Site lanes · ${liveUpdates === "live" ? "Manager Fleet SSE" : `Manager Fleet polling ${TOPOLOGY_POLL_MS / 1000} s`}`}
          />
          <div className="channelTableWrap engineeringV2TableWrap" role="region" aria-label="Engineering Site selection">
            <table className="channelTable">
              <thead>
                <tr><th>SELECT</th><th>SITE</th><th>TARGET IC</th><th>STATE</th><th>STAGES</th><th>RESULT</th><th>READ</th><th>PROGRAMMING CAPABILITY</th></tr>
              </thead>
              <tbody className="targetSitesSection">
                {(ppu?.sites ?? []).map(site => {
                  const capability = capabilities.get(site.site_id);
                  const selected = siteIds.includes(site.site_id);
                  const unit = batch?.units.find(item => item.site_id === site.site_id
                    && item.ppu_alias === (ppu?.alias ?? "")) ?? null;
                  // Each Site's own PPU progress (lanes run concurrently; the
                  // Batch's current_run is only one Site).
                  const ownBatch = batch != null && unit != null && runContext?.alias === ppu?.alias;
                  const stages = ownBatch ? unitStageStatuses(batch, unit)
                    : selected ? selectedOperations.map(name => ({ name, state: "pending" as const })) : [];
                  const stage = ownBatch ? unitStageLabel(batch, unit) : null;
                  // The Site result is that Site's own verdict, never the
                  // Batch aggregate and never an intermediate attempt.
                  const rowVerdict = batch && unit
                    ? batchSiteVerdict(batch, unit, runOfUnit(batch, unit)).verdict : null;
                  const state = stage ?? (site.enabled ? site.state.toUpperCase() : "DISABLED");
                  const cycleLabel = ownBatch ? unitCycleLabel(unit) : null;
                  const failDetail = ownBatch ? unitFailDetail(unit) : null;
                  const waitingMark = ownBatch && batch.units.length > 1 && unit.cycle?.state === "AWAITING_CONTINUE"
                    && batch.outcome == null ? continueMarkKey(unit.ppu_alias, unit.site_id, unit.cycle.continue_seq) : null;
                  // READ uses the IC Profile's operations and the PPU Site's current readiness.
                  const canRead = routeDeclaring(routes, icpn, site.site_id, ["read"]) != null;
                  const readBlocked = canRead ? readBlockReason(site.site_id) : null;
                  const readingHere = readSiteId === site.site_id && readPhase !== "idle" && readPhase !== "choosing";
                  const siteRead = siteReads[site.site_id] ?? null;
                  return (
                    <tr key={site.site_id} data-site-selected={selected ? "true" : "false"} data-site-enabled={site.enabled ? "true" : "false"}
                      data-site-programmable={capability?.programmable ? "true" : "false"}>
                      <td className="engineeringBatchSelectCell">
                        {waitingMark ? (
                          // While THIS Site waits, its checkbox is the operator's
                          // "IC replaced" mark for this pause only.
                          <input
                            type="checkbox"
                            aria-label={`SITE ${site.site_id} IC replaced`}
                            data-site-replaced={site.site_id}
                            checked={replacedMarks.has(waitingMark)}
                            onChange={() => setReplacedMarks(current => {
                              const next = new Set(current);
                              if (next.has(waitingMark)) next.delete(waitingMark); else next.add(waitingMark);
                              return next;
                            })}
                          />
                        ) : (
                          <input
                            type="checkbox"
                            aria-label={`Select SITE ${site.site_id} for programming`}
                            checked={selected}
                            disabled={active || (!selected && !capability?.programmable)}
                            onChange={() => toggleSite(site.site_id)}
                          />
                        )}
                      </td>
                      <td><b>{siteLabel(site.site_id)}</b></td>
                      <td><b>{icpn ?? site.target ?? "—"}</b><small>{site.interface ?? "—"}</small></td>
                      <td><span className="state">{state}</span>{cycleLabel && <small data-site-cycle={site.site_id}>{cycleLabel}</small>}</td>
                      <td><div className="engineeringStageList" aria-label={`SITE ${site.site_id} programming stages`}>
                        {stages.map(item => <span key={item.name} className="engineeringStage" data-stage={item.name} data-state={item.state} aria-label={`${item.name} ${item.state}`}><i aria-hidden="true" />{item.name.toUpperCase()}</span>)}
                      </div></td>
                      <td><b className="engineeringResult" data-result={rowVerdict ?? "—"}>{rowVerdict == null || rowVerdict === "RUNNING" ? "—" : rowVerdict.replace("_", " ") + (rowVerdict === "PASS" && batch?.result_note ? ` — ${batch.result_note}` : "")}</b>{failDetail && <small data-site-fail-detail={site.site_id}>{failDetail}</small>}</td>
                      <td className="siteReadCell" data-testid={`site-read-${site.site_id}`}>
                        {canRead ? (
                          <button
                            type="button"
                            className="siteReadButton"
                            aria-label={`Read SITE ${site.site_id} Flash`}
                            title={readBlocked ?? "Read the whole Flash to a file (independent Job)"}
                            disabled={readBlocked != null}
                            onClick={() => void readSite(site.site_id)}
                          >{readingHere ? "READING" : "READ"}</button>
                        ) : <b>—</b>}
                        {siteRead && !readingHere && (
                          <b className="siteReadStatus" role="status" aria-label={`SITE ${site.site_id} Read status`}
                            data-read-status={siteRead.status} title={siteRead.detail}>{siteRead.status}</b>
                        )}
                        {siteRead?.download && !readingHere && (
                          <a className="siteReadDownload" href={siteRead.download.url} download={siteRead.download.filename}
                            aria-label={`Save SITE ${site.site_id} Read binary`}>SAVE</a>
                        )}
                      </td>
                      <td><b>{capability?.label ?? "—"}</b>{capability?.reason && <small>{capability.reason}</small>}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>

        <EngineeringLogPanel logs={logs}
          onClear={() => setLogs([])} alias={programmingAlias} />
      </main>
    </section>
  );
}
