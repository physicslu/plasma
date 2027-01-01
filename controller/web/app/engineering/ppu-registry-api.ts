import type { FleetWebPayload } from "../fleet/fleet-contract";

export type RegistryLifecycle = "pending" | "commissioned" | "disabled";

export type ManagerRegistryEntry = {
  endpoint: string;
  alias: string | null;
  lifecycle: RegistryLifecycle;
  registered_at: string;
  updated_at: string;
};

export type ManagerRegistryPayload = {
  ok: true;
  service: string;
  contract_version: string;
  mutable: boolean;
  storage: "file" | "config";
  ppus: ManagerRegistryEntry[];
};

export type PPUSiteDesired = {
  enabled: boolean;
  interface: string;
};

export type PPUSiteActual = {
  enabled: boolean;
  interface: string | null;
  target: string | null;
  state: string | null;
  current_job_id: string | null;
};

export type PPUSiteReconciliation =
  | "in_sync"
  | "restart_required"
  | "actual_unavailable"
  | "disabled_runtime_binding_unobservable";

export type PPUSiteConfigurationView = {
  site_id: number;
  desired_revision: string;
  desired: PPUSiteDesired;
  actual: PPUSiteActual | null;
  reconciliation: PPUSiteReconciliation;
};

export type PPUSiteConfigurationPayload = {
  ok: true;
  rest_contract_version: string;
  site_configuration: {
    source: "canonical_ppu_config";
    runtime_apply_supported: boolean;
    desired_runtime_revision?: string;
    reconciliation: "in_sync" | "restart_required" | "actual_unavailable" | "partially_observable";
    sites: PPUSiteConfigurationView[];
  };
};

export type PPURuntimeActivationPayload = {
  ok: true;
  rest_contract_version: string;
  runtime_activation: {
    supported: boolean;
    state: "in_sync" | "partially_observable" | "activation_required" | string;
    desired_runtime_revision: string;
    ppu_id: string | null;
    restarted?: boolean;
    reconciliation?: string;
    site_configuration?: PPUSiteConfigurationPayload["site_configuration"];
  };
};

type RegistryMutationPayload = {
  ok: true;
  entry: ManagerRegistryEntry;
  registry: ManagerRegistryPayload;
};

type RegistryRemovePayload = {
  ok: true;
  removed: ManagerRegistryEntry;
  registry: ManagerRegistryPayload;
};

/** What removing a PPU leaves open (#1871). */
export type PpuOpenItems = { pending_acks: number; unknown_runs: number };

type ErrorPayload = {
  open_items?: PpuOpenItems | null;
  error?: {
    code?: string;
    error_code?: number;
    error_type?: string;
    message?: string;
  };
};

export class ManagerApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly openItems: PpuOpenItems | null;

  constructor(status: number, code: string | null, message: string, openItems: PpuOpenItems | null = null) {
    super(code ? `${code}: ${message}` : message);
    this.name = "ManagerApiError";
    this.status = status;
    this.code = code;
    this.openItems = openItems;
  }
}

function requestError(status: number, payload: ErrorPayload | null): Error {
  const message = payload?.error?.message ?? `Request failed with HTTP ${status}`;
  const code = payload?.error?.code ?? payload?.error?.error_type ?? null;
  return new ManagerApiError(status, code, message, payload?.open_items ?? null);
}

async function jsonRequest<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, {
    cache: "no-store",
    ...init,
    headers: {
      Accept: "application/json",
      ...(init?.body ? { "Content-Type": "application/json" } : {}),
      ...(init?.headers ?? {}),
    },
  });
  const payload = await response.json().catch(() => null) as (T & ErrorPayload) | null;
  if (!response.ok || payload == null) throw requestError(response.status, payload);
  return payload;
}

export function getManagerRegistry(): Promise<ManagerRegistryPayload> {
  return jsonRequest<ManagerRegistryPayload>("/api/manager/registry");
}

export function getManagerFleet(): Promise<FleetWebPayload> {
  return jsonRequest<FleetWebPayload>("/api/fleet");
}

export function addManagerPpu(alias: string, endpoint: string): Promise<RegistryMutationPayload> {
  return jsonRequest<RegistryMutationPayload>("/api/manager/registry", {
    method: "POST",
    body: JSON.stringify({ alias, endpoint }),
  });
}

export function setManagerPpuLifecycle(
  alias: string,
  lifecycle: Exclude<RegistryLifecycle, "pending">,
): Promise<RegistryMutationPayload> {
  return jsonRequest<RegistryMutationPayload>(`/api/manager/registry/${encodeURIComponent(alias)}`, {
    method: "PATCH",
    body: JSON.stringify({ lifecycle }),
  });
}

/** Refused once with `ppu_open_items` while results of this PPU are open; `confirmed` removes it anyway. */
export function removeManagerPpu(alias: string, confirmed = false): Promise<RegistryRemovePayload> {
  return jsonRequest<RegistryRemovePayload>(
    `/api/manager/registry/${encodeURIComponent(alias)}${confirmed ? "?open_items=confirmed" : ""}`, {
      method: "DELETE",
    });
}

/** A removed PPU whose results it never confirmed (#1871). */
export type RemovedPpuAcks = PpuOpenItems & { ppu_alias: string };

export async function getRemovedPpuAcks(): Promise<RemovedPpuAcks[]> {
  return (await jsonRequest<{ removed_ppus: RemovedPpuAcks[] }>("/api/manager/programming/removed-ppu-acks")).removed_ppus;
}

/** Recorded as CLOSED_WITHOUT_ACK, never as confirmed. Nothing is sent to a PPU. */
export function closeRemovedPpuAcks(alias: string, reason: string): Promise<{ ok: true; closed: string[] }> {
  return jsonRequest(`/api/manager/programming/removed-ppu-acks?ppu_alias=${encodeURIComponent(alias)}`, {
    method: "POST",
    body: JSON.stringify({ ppu_alias: alias, reason, close: "PPU_REMOVED_FOR_GOOD" }),
  });
}

const inFlightSites = new Map<string, Promise<PPUSiteConfigurationPayload>>();

/** The Sites page observes one PPU from two cards; simultaneous reads are one request. */
export function getManagerPpuSites(alias: string): Promise<PPUSiteConfigurationPayload> {
  const existing = inFlightSites.get(alias);
  if (existing) return existing;
  const request = jsonRequest<PPUSiteConfigurationPayload>(`/api/manager/registry/${encodeURIComponent(alias)}/sites`)
    .finally(() => {
      if (inFlightSites.get(alias) === request) inFlightSites.delete(alias);
    });
  inFlightSites.set(alias, request);
  return request;
}

/** A read that began before a write must never answer the read that follows it. */
function forgetSitesRead<T>(alias: string, write: Promise<T>): Promise<T> {
  return write.finally(() => { inFlightSites.delete(alias); });
}

export function saveManagerPpuSite(
  alias: string,
  siteId: number,
  desired: PPUSiteDesired,
  expectedRevision: string,
): Promise<PPUSiteConfigurationPayload> {
  if (!Number.isInteger(siteId) || siteId < 1) {
    return Promise.reject(new Error("Site ID must be a positive 1-based integer"));
  }
  if (!/^sha256:[0-9a-f]{64}$/.test(expectedRevision)) {
    return Promise.reject(new Error("Site desired revision is invalid"));
  }
  return forgetSitesRead(alias, jsonRequest<PPUSiteConfigurationPayload>(
    `/api/manager/registry/${encodeURIComponent(alias)}/sites/${siteId}`,
    {
      method: "POST",
      headers: {
        "Idempotency-Key": `site-desired-${siteId}-${crypto.randomUUID()}`,
        "If-Match": `"${expectedRevision}"`,
      },
      body: JSON.stringify(desired),
    },
  ));
}

export function activateManagerPpuSiteDesired(
  alias: string,
  expectedRevision: string,
  expectedPpuId: string,
): Promise<PPURuntimeActivationPayload> {
  if (!/^sha256:[0-9a-f]{64}$/.test(expectedRevision)) {
    return Promise.reject(new Error("Site Desired runtime revision is invalid"));
  }
  if (!expectedPpuId.trim()) {
    return Promise.reject(new Error("PPU identity is required for runtime activation"));
  }
  return forgetSitesRead(alias, jsonRequest<PPURuntimeActivationPayload>(
    `/api/manager/registry/${encodeURIComponent(alias)}/sites/activation`,
    {
      method: "POST",
      headers: {
        "Idempotency-Key": `site-runtime-activation-${crypto.randomUUID()}`,
      },
      body: JSON.stringify({
        action: "activate",
        expected_revision: expectedRevision,
        expected_ppu_id: expectedPpuId,
      }),
    },
  ));
}
