import type { FleetPPUView } from "../fleet/fleet-contract";
import type { ManagerRegistryEntry } from "./ppu-registry-api";
import type { Translate } from "../i18n";

const english: Translate = (key, values = {}) => Object.entries(values)
  .reduce((text, [name, value]) => text.replaceAll(`{${name}}`, String(value)), key);

export type PpuStateTone = "healthy" | "warning" | "danger" | "muted" | "info";

export type PpuDimensionState = {
  label: string;
  reason: string;
  tone: PpuStateTone;
};

export type PpuValidationPrerequisite = {
  key: "observation" | "transport" | "execution" | "identity" | "degraded";
  label: string;
  passed: boolean;
  detail: string;
};

export function lifecycleState(entry: ManagerRegistryEntry): PpuDimensionState {
  if (entry.lifecycle === "commissioned") {
    return {
      label: "Registered",
      reason: "Registry admission is complete and the PPU may be used for managed operations.",
      tone: "healthy",
    };
  }
  if (entry.lifecycle === "disabled") {
    return {
      label: "Registered / Disabled",
      reason: "The PPU remains registered but is disabled for managed operations.",
      tone: "muted",
    };
  }
  return {
    label: "Not Registered",
    reason: "Registry admission is not complete. Validation prerequisites must pass before enablement.",
    tone: "warning",
  };
}

export function connectivityState(fleetView: FleetPPUView | null): PpuDimensionState {
  if (!fleetView || fleetView.transport_state === "unknown") {
    return {
      label: "Unknown",
      reason: "Transport reachability is not currently observable.",
      tone: "muted",
    };
  }
  if (fleetView.transport_state === "unreachable") {
    return {
      label: "Offline",
      reason: "The Manager cannot reach the PPU transport endpoint.",
      tone: "danger",
    };
  }
  return {
    label: "Online",
    reason: "The PPU transport endpoint is reachable.",
    tone: "healthy",
  };
}

export function healthState(fleetView: FleetPPUView | null, t: Translate = english): PpuDimensionState {
  if (!fleetView) {
    return {
      label: "Unknown",
      reason: "No Fleet health observation is available.",
      tone: "muted",
    };
  }
  if (fleetView.identity_conflict) {
    return {
      label: "Error",
      reason: "A canonical PPU identity conflict was detected.",
      tone: "danger",
    };
  }
  if (fleetView.degraded) {
    if (fleetView.execution_state !== "ready") {
      return {
        label: "Degraded",
        reason: t("Execution service is {state}; the PPU is not fully ready.", { state: fleetView.execution_state }),
        tone: "warning",
      };
    }
    return {
      label: "Degraded",
      reason: "The Fleet observation reports one or more degraded PPU conditions.",
      tone: "warning",
    };
  }
  if (fleetView.operation_state === "RECOVERY") {
    return {
      label: "Recovery Required",
      reason: "The PPU requires an explicit Force Deployment under Update; it admits no Programming.",
      tone: "danger",
    };
  }
  if (fleetView.operation_state === "DEPLOYMENT" || fleetView.operation_state === "BOOTING") {
    return {
      label: "Maintenance",
      reason: t("The PPU is in {state}; it admits no Programming until this is finished.", { state: fleetView.operation_state }),
      tone: "warning",
    };
  }
  return {
    label: "Healthy",
    reason: "No degraded health condition is reported.",
    tone: "healthy",
  };
}

/** Beside the health, so that neither hides the other; null: nothing to tell. */
export function storageWarning(fleetView: FleetPPUView | null): PpuDimensionState | null {
  switch (fleetView?.storage_state) {
    case "FULL": return {
      label: "Storage Full",
      reason: "The PPU storage is almost full (less than 1 GiB free). The PPU refuses new Jobs until space is free.",
      tone: "danger",
    };
    case "LOW": return {
      label: "Storage Low",
      reason: "The PPU storage is low (less than 5 GiB free). Below 1 GiB the PPU refuses new Jobs.",
      tone: "warning",
    };
    case "UNKNOWN": return {
      label: "Storage Unknown",
      reason: "The PPU cannot tell how much storage is free.",
      tone: "muted",
    };
    default: return null;
  }
}

function observationDetail(fleetView: FleetPPUView | null, t: Translate): string {
  if (!fleetView) return "No Fleet observation is available.";
  if (fleetView.observation.state === "current") return "Observation data is current.";
  if (fleetView.observation.state === "stale") {
    if (fleetView.observation.stale_age_s !== null) {
      const ageSeconds = Math.max(0, Math.round(fleetView.observation.stale_age_s));
      return t("Observation data is stale ({age}s old).", { age: ageSeconds });
    }
    return "Observation data is stale.";
  }
  return "Observation freshness is unknown.";
}

export function validationPrerequisites(fleetView: FleetPPUView | null, t: Translate = english): PpuValidationPrerequisite[] {
  return [
    {
      key: "observation",
      label: "Observation current",
      passed: fleetView?.observation.state === "current",
      detail: observationDetail(fleetView, t),
    },
    {
      key: "transport",
      label: "Transport reachable",
      passed: fleetView?.transport_state === "reachable",
      detail: !fleetView
        ? "No transport observation is available."
        : fleetView.transport_state === "reachable"
          ? "Transport layer is reachable."
          : t("Transport state is {state}.", { state: fleetView.transport_state }),
    },
    {
      key: "execution",
      label: "Execution ready",
      passed: fleetView?.execution_state === "ready",
      detail: !fleetView
        ? "No execution observation is available."
        : fleetView.execution_state === "ready"
          ? "Execution service is ready."
          : t("Execution service is {state}.", { state: fleetView.execution_state }),
    },
    {
      key: "identity",
      label: "No identity conflict",
      passed: Boolean(fleetView && !fleetView.identity_conflict),
      detail: !fleetView
        ? "Canonical PPU identity is not currently observable."
        : fleetView.identity_conflict
          ? "A conflicting canonical PPU identity was detected."
          : "No canonical PPU identity conflict is reported.",
    },
    {
      key: "degraded",
      label: "Not degraded",
      passed: Boolean(fleetView && !fleetView.degraded),
      detail: !fleetView
        ? "PPU health is not currently observable."
        : fleetView.degraded
          ? "The Fleet observation reports a degraded condition."
          : "No degraded condition is reported.",
    },
  ];
}

// --- DEP-B: Register readiness and Update submission reconciliation ----------
//
// Projections of authoritative backend state only (Manager registry, MACed
// Bootstrap status and Platform Inventory). The browser never holds
// transaction authority, credentials or a resend decision of its own.

export type RegisterInput = {
  lifecycle: "pending" | "commissioned" | "disabled" | string;
  paired: boolean;
  deviceAuthenticated: boolean;
  inventory: {
    state?: string;
    components?: { id: string; installed: boolean; integrity: string; running: boolean | string }[];
    compatibility?: { check: string; result: string }[];
  } | null | undefined;
  recoveryRequired: boolean;
  deploymentInFlight: boolean;
};

export type RegisterStep = {
  key: string;
  label: string;
  state: "done" | "todo" | "blocked";
  detail: string;
};

export type RegisterPlan = {
  steps: RegisterStep[];
  next: "enroll" | "register" | "registered" | "blocked";
  reason: string;
};

export function registerPlan(input: RegisterInput, t: Translate = english): RegisterPlan {
  const identity: RegisterStep = input.paired && input.deviceAuthenticated
    ? { key: "identity", label: "Device identity", state: "done", detail: "Paired; status MAC-authenticated by this PPU." }
    : { key: "identity", label: "Device identity", state: "todo", detail: "Enroll this Control Station by physical presence at the PPU." };
  const inventory = input.inventory;
  const runtimeItem = inventory?.components?.find(item => item.id === "runtime-release");
  let runtime: RegisterStep;
  if (identity.state !== "done") {
    runtime = { key: "runtime", label: "Runtime", state: "todo", detail: "Observed after enrollment." };
  } else if (!inventory || inventory.state === "UNAVAILABLE" || !runtimeItem) {
    runtime = { key: "runtime", label: "Runtime", state: "blocked", detail: "Platform Inventory unavailable; readiness cannot be proven." };
  } else if (!runtimeItem.installed) {
    runtime = { key: "runtime", label: "Runtime", state: "blocked", detail: "Runtime not installed. Use Update with the PPU Release package." };
  } else if (runtimeItem.integrity !== "VERIFIED") {
    runtime = { key: "runtime", label: "Runtime", state: "blocked", detail: t("Runtime integrity {state}. Update repairs the installed release.", { state: runtimeItem.integrity }) };
  } else if (runtimeItem.running !== true) {
    runtime = { key: "runtime", label: "Runtime", state: "blocked", detail: t("Runtime services are not running ({state}).", { state: String(runtimeItem.running) }) };
  } else {
    runtime = { key: "runtime", label: "Runtime", state: "done", detail: "Installed, integrity verified and running." };
  }
  const failed = (inventory?.compatibility ?? []).filter(item => item.result === "FAIL").map(item => item.check);
  const compatibility: RegisterStep = identity.state !== "done"
    ? { key: "compatibility", label: "Compatibility", state: "todo", detail: "Observed after enrollment." }
    : failed.length
      ? { key: "compatibility", label: "Compatibility", state: "blocked", detail: t("Incompatible: {checks}.", { checks: failed.join(", ") }) }
      : { key: "compatibility", label: "Compatibility", state: "done", detail: "No failed compatibility check." };
  const registration: RegisterStep = input.lifecycle === "commissioned"
    ? { key: "registration", label: "Programming Registration", state: "done", detail: "Registered for managed programming operations." }
    : { key: "registration", label: "Programming Registration", state: "todo", detail: "Manager validates live readiness before registration." };
  const steps = [identity, runtime, compatibility, registration];
  if (input.deploymentInFlight) return { steps, next: "blocked", reason: "A Platform transaction is in progress." };
  // Pairing comes before recovery: only a paired Console can repair the PPU.
  if (identity.state !== "done") return { steps, next: "enroll", reason: identity.detail };
  if (input.recoveryRequired) return { steps, next: "blocked", reason: "Recovery required; resolve it before registering." };
  const blocked = steps.find(step => step.state === "blocked");
  if (blocked) return { steps, next: "blocked", reason: blocked.detail };
  if (registration.state !== "done") return { steps, next: "register", reason: "Ready to register; no reinstall is needed." };
  return { steps, next: "registered", reason: "Registered. Physical Site/IC qualification is a separate state." };
}

/** A PPU without the Bootstrap route cannot be paired: the Fleet observation decides, and the Manager checks again. */
export function fleetRegisterPlan(lifecycle: string, fleetView: FleetPPUView | null, t: Translate = english): RegisterPlan {
  const checks = validationPrerequisites(fleetView, t);
  const steps: RegisterStep[] = checks.map(item => ({
    key: item.key, label: item.label, state: item.passed ? "done" : "blocked", detail: item.detail,
  }));
  if (lifecycle === "commissioned") return { steps, next: "registered", reason: "Registered." };
  const failed = checks.filter(item => !item.passed).map(item => t(item.label));
  return failed.length
    ? { steps, next: "blocked", reason: t("Failing prerequisites: {checks}.", { checks: failed.join(", ") }) }
    : { steps, next: "register", reason: "Ready to register." };
}

/**
 * Register opens by itself while there is something to do: the PPU is not
 * registered, or its status shows that it must be paired again. An unread status
 * is not a reason to open it.
 */
export function registerNeedsOperator(lifecycle: string, plan: RegisterPlan, statusKnown: boolean): boolean {
  return lifecycle !== "commissioned" || (statusKnown && plan.next === "enroll");
}

export type PendingSubmission = { uploadId: string; failedAtMs: number };

// A lost POST /deployments response is an UNKNOWN outcome. Only the PPU's
// own deployment record resolves it; never resend before it does.
export const SUBMISSION_SETTLE_MS = 10_000;

export function reconcileSubmission(
  pending: PendingSubmission,
  deployment: { upload_id?: string; state: string; transaction_id: string } | null,
  observedAtMs: number,
): { outcome: "unknown" | "accepted" | "not_accepted"; transactionId: string | null } {
  if (deployment && deployment.upload_id === pending.uploadId) {
    return { outcome: "accepted", transactionId: deployment.transaction_id };
  }
  const settled = observedAtMs - pending.failedAtMs >= SUBMISSION_SETTLE_MS;
  const idle = !deployment || (deployment.state !== "queued" && deployment.state !== "running");
  return { outcome: settled && idle ? "not_accepted" : "unknown", transactionId: null };
}
