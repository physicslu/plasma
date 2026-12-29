import { requireManagerRegistryContractVersion } from "../../../../manager-contract";
import { relayManagerBootstrapRequest } from "../../../../../../../controller/bff/src/bootstrap-bff";
import { hasMaintenanceCapability, maintenanceCapabilityRequired } from "../../../../../../../controller/bff/src/maintenance-capability.mjs";
import {
  relayManagerNetworkCommissioningRequest,
  relayManagerPpuAliasRequest,
  relayManagerRegistryRequest,
} from "../../../../../../../controller/bff/src/manager-bff";

const REGISTRY_BROWSER_PREFIX = "/api/manager/registry";

type RegistryBrowserPath = {
  alias: string;
  resource: "entry" | "network" | "network-commissioning" | "sites" | "site" | "site-activation" | "diagnostics" | "bootstrap";
  siteId?: number;
  bootstrapAction?: string;
  diagnostic?: string;
};

function registryPath(request: Request): RegistryBrowserPath | null {
  const url = new URL(request.url);
  if (!url.pathname.startsWith(`${REGISTRY_BROWSER_PREFIX}/`)) return null;
  const encoded = url.pathname.slice(REGISTRY_BROWSER_PREFIX.length + 1);
  if (!encoded) return null;
  const parts = encoded.split("/");
  let alias: string;
  try {
    alias = decodeURIComponent(parts[0] ?? "");
  } catch {
    return null;
  }
  if (!alias || alias.includes("/") || alias.includes("\\")) return null;
  if (parts.length === 1) return { alias, resource: "entry" };
  if (parts[1] === "bootstrap") {
    if (parts.length > 6 || parts.some(part => !part)) return null;
    return {
      alias,
      resource: "bootstrap",
      bootstrapAction: parts.slice(2).join("/"),
    };
  }
  if (parts.length > 3) return null;
  if (parts.length === 2 && parts[1] === "network") return { alias, resource: "network" };
  if (parts.length === 2 && parts[1] === "network-commissioning") return { alias, resource: "network-commissioning" };
  if (parts.length === 3 && parts[1] === "diagnostics" && (parts[2] === "loopback" || parts[2] === "openocd-control-plane")) {
    return { alias, resource: "diagnostics", diagnostic: parts[2] };
  }
  if (parts.length === 2 && parts[1] === "sites") return { alias, resource: "sites" };
  if (parts.length === 3 && parts[1] === "sites" && parts[2] === "activation") {
    return { alias, resource: "site-activation" };
  }
  if (parts.length === 3 && parts[1] === "sites" && /^[1-9][0-9]*$/.test(parts[2] ?? "")) {
    return { alias, resource: "site", siteId: Number(parts[2]) };
  }
  return null;
}

function managerContractMismatch(): Response {
  return Response.json(
    {
      ok: false,
      error: {
        code: "manager_contract_mismatch",
        message: "Manager contract version is unsupported by this Control Station",
      },
    },
    { status: 502, headers: { "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" } },
  );
}

function fixedLifecycleRegistry(): boolean {
  const policy = (process.env.PLASMA_MANAGER_REGISTRY_POLICY ?? "mutable").trim();
  if (policy === "mutable") return false;
  if (policy === "fixed-lifecycle") return true;
  throw new Error("PLASMA_MANAGER_REGISTRY_POLICY is unsupported");
}

function fixedRegistryMutationRejected(message: string): Response {
  return Response.json(
    { ok: false, error: { code: "fixed_registry_policy", message } },
    { status: 403, headers: { "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" } },
  );
}

async function enforceFixedEntryPolicy(request: Request, alias: string): Promise<Response | null> {
  if (!fixedLifecycleRegistry()) return null;
  const fixedAlias = (process.env.PLASMA_MANAGER_PPU_ALIAS ?? "").trim();
  if (!fixedAlias || alias !== fixedAlias) {
    return fixedRegistryMutationRejected("This Control Station may mutate lifecycle only for its canonical PPU alias");
  }
  if (request.method === "DELETE") {
    return fixedRegistryMutationRejected("This Control Station owns a fixed PPU target; registry removal is disabled");
  }
  if (request.method !== "PATCH") return null;
  if (!hasMaintenanceCapability(request, alias)) {
    return maintenanceCapabilityRequired();
  }

  let payload: unknown;
  try {
    payload = await request.clone().json();
  } catch {
    return Response.json(
      { ok: false, error: { code: "invalid_request", message: "Registry lifecycle request must be JSON" } },
      { status: 400, headers: { "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" } },
    );
  }
  if (
    payload == null
    || Array.isArray(payload)
    || typeof payload !== "object"
    || Object.keys(payload).length !== 1
    || !("lifecycle" in payload)
  ) {
    return fixedRegistryMutationRejected("Fixed-target registry mutation is limited to one lifecycle field");
  }
  const lifecycle = (payload as { lifecycle?: unknown }).lifecycle;
  if (lifecycle !== "disabled" && lifecycle !== "commissioned") {
    return fixedRegistryMutationRejected("Fixed-target lifecycle must be disabled or commissioned");
  }
  return null;
}

async function relayEntry(request: Request): Promise<Response> {
  const parsed = registryPath(request);
  if (!parsed || parsed.resource !== "entry") {
    return Response.json(
      { ok: false, error: { code: "invalid_alias", message: "PPU registry alias is invalid" } },
      { status: 400, headers: { "Cache-Control": "no-store" } },
    );
  }
  try {
    const policyResponse = await enforceFixedEntryPolicy(request, parsed.alias);
    if (policyResponse) return policyResponse;
  } catch {
    return Response.json(
      { ok: false, error: { code: "manager_bff_misconfigured", message: "Manager registry policy is invalid" } },
      { status: 503, headers: { "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" } },
    );
  }
  const response = await relayManagerRegistryRequest(request, parsed.alias);
  if (!response.ok) return response;
  const payload: unknown = await response.json().catch(() => null);
  try {
    requireManagerRegistryContractVersion(payload);
  } catch {
    return managerContractMismatch();
  }
  return Response.json(payload, {
    status: response.status,
    headers: { "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" },
  });
}

async function relayResource(request: Request): Promise<Response> {
  const parsed = registryPath(request);
  if (!parsed || parsed.resource === "entry") {
    return Response.json(
      { ok: false, error: { code: "invalid_registry_resource", message: "PPU registry resource is invalid" } },
      { status: 400, headers: { "Cache-Control": "no-store" } },
    );
  }
  if (parsed.resource === "bootstrap") {
    return await relayManagerBootstrapRequest(request, parsed.alias, parsed.bootstrapAction ?? "");
  }
  if (parsed.resource === "network") {
    return await relayManagerPpuAliasRequest(request, parsed.alias, "/api/settings/ppu-network");
  }
  if (parsed.resource === "network-commissioning") {
    return await relayManagerNetworkCommissioningRequest(request, parsed.alias);
  }
  if (parsed.resource === "diagnostics") {
    if (request.method !== "POST") {
      return Response.json(
        { ok: false, error: { code: "method_not_allowed", message: "A PPU diagnostic supports POST only" } },
        { status: 405, headers: { "Cache-Control": "no-store" } },
      );
    }
    return await relayManagerPpuAliasRequest(request, parsed.alias, `/api/engineering/diagnostics/${parsed.diagnostic}`);
  }
  if (parsed.resource === "sites") {
    if (request.method !== "GET") {
      return Response.json(
        { ok: false, error: { code: "method_not_allowed", message: "Site collection supports GET only" } },
        { status: 405, headers: { "Cache-Control": "no-store" } },
      );
    }
    return await relayManagerPpuAliasRequest(request, parsed.alias, "/api/settings/sites");
  }
  if (parsed.resource === "site-activation") {
    if (request.method !== "POST") {
      return Response.json(
        { ok: false, error: { code: "method_not_allowed", message: "Site runtime activation supports POST only" } },
        { status: 405, headers: { "Cache-Control": "no-store" } },
      );
    }
    return await relayManagerPpuAliasRequest(request, parsed.alias, "/api/settings/sites/activation");
  }
  if (request.method !== "POST" || parsed.siteId == null) {
    return Response.json(
      { ok: false, error: { code: "method_not_allowed", message: "Site desired configuration supports POST only" } },
      { status: 405, headers: { "Cache-Control": "no-store" } },
    );
  }
  return await relayManagerPpuAliasRequest(request, parsed.alias, `/api/settings/sites/${parsed.siteId}`);
}

export async function GET(request: Request): Promise<Response> {
  return await relayResource(request);
}

export async function POST(request: Request): Promise<Response> {
  return await relayResource(request);
}

export async function PATCH(request: Request): Promise<Response> {
  return await relayEntry(request);
}

export async function DELETE(request: Request): Promise<Response> {
  return await relayEntry(request);
}
