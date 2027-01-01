import { createHmac, randomBytes, timingSafeEqual } from "node:crypto";

const DEFAULT_MANAGER_API_URL = "http://127.0.0.1:18180";
export const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1"]);
const MAX_MANAGED_REQUEST_BYTES = 29 * 1024 * 1024;
const MANAGER_TIMEOUT_MS = 130_000;
const MANAGER_SELECTION_TIMEOUT_MS = 5_000;
const MANAGED_PPU_SELECTION_COOKIE = "plasma-manager-ppu-alias";
const MANAGED_BINARY_GET_PATHS = [
  /^\/api\/jobs\/[^/]+\/files\/[^/]+$/,
  /^\/api\/engineering\/targets\/[^/]+\/[^/]+\/api\/jobs\/[^/]+\/files\/[^/]+$/,
];

type RelayResponseContract = "passthrough" | "managed-ppu";

type RegistrySelectionPayload = {
  ppus?: Array<{
    alias?: unknown;
    lifecycle?: unknown;
  }>;
};

export function json(status: number, payload: object): Response {
  return Response.json(payload, {
    status,
    headers: {
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

/**
 * The Control Station is Manager-managed only (U10): there is no standalone
 * direct-Gateway mode. `PLASMA_CONTROL_STATION_MODE` may be unset or
 * "managed"; any other value is a misconfiguration.
 */
export function managerRoutingRequired(): true {
  const mode = (process.env.PLASMA_CONTROL_STATION_MODE ?? "").trim();
  if (mode && mode !== "managed") {
    throw new Error("PLASMA_CONTROL_STATION_MODE must be managed when configured");
  }
  return true;
}

export function managerApiBase(): string {
  const configured = process.env.PLASMA_MANAGER_API_URL ?? DEFAULT_MANAGER_API_URL;
  const url = new URL(configured);
  if (url.protocol !== "http:") {
    throw new Error("PLASMA_MANAGER_API_URL must use http:// on the local management host");
  }
  if (!LOOPBACK_HOSTS.has(url.hostname)) {
    throw new Error("PLASMA_MANAGER_API_URL must remain loopback-only");
  }
  if (url.username || url.password || url.search || url.hash) {
    throw new Error("PLASMA_MANAGER_API_URL must not contain credentials, query, or fragment");
  }
  if (url.pathname !== "/") {
    throw new Error("PLASMA_MANAGER_API_URL must identify the Manager root");
  }
  return url.toString().replace(/\/$/, "");
}

export function validPpuAlias(alias: string): boolean {
  const normalized = alias.trim();
  return Boolean(normalized && normalized.length <= 128 && !normalized.includes("/") && !normalized.includes("\\"));
}

export function managerPpuAlias(): string {
  const alias = (process.env.PLASMA_MANAGER_PPU_ALIAS ?? "").trim();
  if (!validPpuAlias(alias)) {
    throw new Error("PLASMA_MANAGER_PPU_ALIAS must identify one enrolled PPU alias");
  }
  return alias;
}

function requestPpuAlias(request: Request): string | null {
  const cookie = request.headers.get("Cookie") ?? "";
  for (const field of cookie.split(";")) {
    const [name, ...valueParts] = field.trim().split("=");
    if (name !== MANAGED_PPU_SELECTION_COOKIE) continue;
    try {
      const alias = decodeURIComponent(valueParts.join("=")).trim();
      return validPpuAlias(alias) ? alias : null;
    } catch {
      return null;
    }
  }
  return null;
}

async function commissionedManagerPpuAliases(): Promise<string[]> {
  const response = await fetch(`${managerApiBase()}/api/registry`, {
    headers: { Accept: "application/json" },
    cache: "no-store",
    signal: AbortSignal.timeout(MANAGER_SELECTION_TIMEOUT_MS),
  });
  if (!response.ok) throw new Error("Manager registry is unavailable");
  const payload = await response.json() as RegistrySelectionPayload;
  const aliases = (Array.isArray(payload.ppus) ? payload.ppus : [])
    .filter(entry => entry?.lifecycle === "commissioned")
    .map(entry => typeof entry.alias === "string" ? entry.alias.trim() : "")
    .filter(alias => validPpuAlias(alias));
  return Array.from(new Set(aliases));
}

export async function managerPpuAliasIsCommissioned(alias: string): Promise<boolean> {
  const normalized = alias.trim();
  if (!validPpuAlias(normalized)) return false;
  const aliases = await commissionedManagerPpuAliases();
  return aliases.includes(normalized);
}

export async function resolveManagerPpuAlias(request: Request): Promise<string> {
  const browserSelection = requestPpuAlias(request);
  if (browserSelection) return browserSelection;

  try {
    return managerPpuAlias();
  } catch {
    // Legacy deployment selection is optional. A single commissioned Manager
    // registry entry is an unambiguous bootstrap target.
  }

  const commissionedAliases = await commissionedManagerPpuAliases();
  if (commissionedAliases.length === 1) return commissionedAliases[0];
  throw new Error("Managed PPU selection is unavailable");
}

export function managerPpuSelectionCookie(alias: string): string {
  const normalized = alias.trim();
  if (!validPpuAlias(normalized)) throw new Error("PPU registry alias is invalid");
  return `${MANAGED_PPU_SELECTION_COOKIE}=${encodeURIComponent(normalized)}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000`;
}

function forwardedHeaders(request: Request): Headers {
  const headers = new Headers();
  for (const name of ["Accept", "Authorization", "Content-Type", "Idempotency-Key", "If-Match"]) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  return headers;
}

function responseHeaders(response: Response): Headers {
  const headers = new Headers({
    "Cache-Control": response.headers.get("Cache-Control") ?? "no-store",
    "X-Content-Type-Options": "nosniff",
  });
  for (const name of ["Content-Type", "Content-Disposition"]) {
    const value = response.headers.get(name);
    if (value) headers.set(name, value);
  }
  return headers;
}

function responseMediaType(response: Response): string {
  return (response.headers.get("Content-Type") ?? "")
    .split(";", 1)[0]
    .trim()
    .toLowerCase();
}

function isJsonResponse(response: Response): boolean {
  const mediaType = responseMediaType(response);
  return mediaType === "application/json" || mediaType.endsWith("+json");
}

function managedPpuAllowsBinary(request: Request, targetPath: string): boolean {
  return request.method === "GET" && MANAGED_BINARY_GET_PATHS.some(pattern => pattern.test(targetPath));
}

function isManagedBinaryResponse(response: Response): boolean {
  if (response.headers.get("Content-Disposition")) return true;
  return responseMediaType(response) === "application/octet-stream";
}

function managedPpuResponse(response: Response, payload: ArrayBuffer, allowBinary: boolean): Response {
  if (isJsonResponse(response) || (allowBinary && isManagedBinaryResponse(response)) || response.status === 204) {
    return new Response(payload, {
      status: response.status,
      headers: responseHeaders(response),
    });
  }

  const browserStatus = response.status >= 400 ? response.status : 502;
  return json(browserStatus, {
    ok: false,
    error: {
      code: "managed_upstream_non_json",
      message: "Managed PPU returned a non-JSON response for a JSON API route",
      upstream_status: response.status,
    },
  });
}

export async function readManagedBody(request: Request, limit = MAX_MANAGED_REQUEST_BYTES) {
  const declared = request.headers.get("content-length");
  if (!request.body) return undefined;
  if (declared !== null && (!/^\d+$/.test(declared) || Number(declared) > limit)) {
    void request.body.cancel().catch(() => {});
    return undefined;
  }

  const reader = request.body.getReader();
  let buffer = new Uint8Array(0);
  let used = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return used ? buffer.subarray(0, used) : undefined;
      if (value.byteLength > limit - used) {
        void reader.cancel().catch(() => {});
        return undefined;
      }
      const next = used + value.byteLength;
      // Geometric growth retains no list of incoming chunks; the buffer is capped.
      if (next > buffer.byteLength) {
        const grown = new Uint8Array(Math.min(limit, Math.max(next, 2 * buffer.byteLength)));
        grown.set(buffer);
        buffer = grown;
      }
      buffer.set(value, used);
      used = next;
    }
  } finally {
    reader.releaseLock();
  }
}

export async function relayManagerRequest(
  request: Request,
  target: string,
  bodyAllowed: boolean,
  requireManagedMode = false,
  responseContract: RelayResponseContract = "passthrough",
  allowBinaryResponse = false,
  catalogWriter = false,
): Promise<Response> {
  let managerBase: string;
  try {
    if (requireManagedMode) managerRoutingRequired();
    managerBase = managerApiBase();
  } catch {
    return json(503, {
      ok: false,
      error: { code: "manager_bff_misconfigured", message: "Manager command path is unavailable" },
    });
  }

  let body: Awaited<ReturnType<typeof readManagedBody>>;
  if (bodyAllowed) {
    try {
      body = await readManagedBody(request);
    } catch {
      return json(400, {
        ok: false,
        error: { code: "managed_request_invalid", message: "Manager request body could not be read" },
      });
    }
    if (!body) {
      return json(413, {
        ok: false,
        error: { code: "managed_request_too_large", message: "Manager request body exceeds relay limit" },
      });
    }
  }

  try {
    const headers = forwardedHeaders(request);
    headers.delete("X-Plasma-Catalog-Publisher");
    if (catalogWriter) {
      const publisherToken = process.env.PLASMA_CATALOG_PUBLISH_TOKEN;
      if (!publisherToken) return json(503, { ok: false, error: { message: "Catalog publisher is not configured" } });
      headers.set("X-Plasma-Catalog-Publisher", publisherToken);
    }
    const response = await fetch(`${managerBase}${target}`, {
      method: request.method,
      headers,
      body,
      cache: "no-store",
      signal: AbortSignal.timeout(MANAGER_TIMEOUT_MS),
    });
    const payload = await response.arrayBuffer();
    if (responseContract === "managed-ppu") {
      return managedPpuResponse(response, payload, allowBinaryResponse);
    }
    return new Response(payload, {
      status: response.status,
      headers: responseHeaders(response),
    });
  } catch {
    return json(503, {
      ok: false,
      error: { code: "manager_unavailable", message: "Manager command path is unavailable" },
    });
  }
}

export async function relayManagerPpuRequest(request: Request, targetPath: string): Promise<Response> {
  if (!targetPath.startsWith("/api/")) {
    return json(404, {
      ok: false,
      error: { code: "managed_route_not_allowed", message: "Managed PPU path must remain under /api" },
    });
  }

  const incoming = new URL(request.url);
  let ppuAlias: string;
  try {
    if (targetPath === "/api/mock/runtime" && incoming.searchParams.get("scope") === "mock-fleet") {
      // Never let a physical PPU cookie choose the shared Mock settings owner.
      const response = await fetch(`${managerApiBase()}/api/fleet`, {
        cache: "no-store", signal: AbortSignal.timeout(MANAGER_SELECTION_TIMEOUT_MS),
      });
      if (!response.ok) throw new Error("Manager Mock Fleet unavailable");
      const fleet = await response.json() as { ppus?: Array<{alias?: string; ppu_class?: string}> };
      const aliases = (fleet.ppus ?? []).filter(ppu => ppu.ppu_class === "mock")
        .map(ppu => ppu.alias ?? "").filter(validPpuAlias);
      const configured = process.env.PLASMA_MANAGER_MOCK_SETTINGS_ALIAS?.trim();
      const selected = configured || (await resolveManagerPpuAlias(request).catch(() => ""));
      const owner = configured ? configured : aliases.includes(selected) ? selected : aliases.sort()[0];
      if (!owner || !aliases.includes(owner)) {
        throw new Error("No enrollment-proven Mock settings owner");
      }
      ppuAlias = owner;
      incoming.searchParams.delete("scope");
    } else {
      ppuAlias = await resolveManagerPpuAlias(request);
    }
  } catch {
    return json(503, {
      ok: false,
      error: { code: "manager_bff_misconfigured", message: "Manager PPU selection is unavailable" },
    });
  }

  const target = `/api/ppus/${encodeURIComponent(ppuAlias)}/gateway${targetPath}${incoming.search}`;
  const bodyAllowed = request.method !== "GET" && request.method !== "HEAD";
  return await relayManagerRequest(
    request,
    target,
    bodyAllowed,
    false,
    "managed-ppu",
    managedPpuAllowsBinary(request, targetPath),
  );
}

export async function relayManagerPpuAliasRequest(
  request: Request,
  alias: string,
  targetPath: string,
): Promise<Response> {
  const normalizedAlias = alias.trim();
  if (!validPpuAlias(normalizedAlias)) {
    return json(400, {
      ok: false,
      error: { code: "invalid_alias", message: "PPU registry alias is invalid" },
    });
  }
  if (!targetPath.startsWith("/api/")) {
    return json(404, {
      ok: false,
      error: { code: "managed_route_not_allowed", message: "Managed PPU path must remain under /api" },
    });
  }
  const incoming = new URL(request.url);
  const target = `/api/ppus/${encodeURIComponent(normalizedAlias)}/gateway${targetPath}${incoming.search}`;
  const bodyAllowed = request.method !== "GET" && request.method !== "HEAD";
  return await relayManagerRequest(
    request,
    target,
    bodyAllowed,
    true,
    "managed-ppu",
    managedPpuAllowsBinary(request, targetPath),
  );
}

/**
 * OPF S5 / PR-C2: the Device Selector is owned by Plasma Manager and answered
 * from Catalog data the Manager owns. It is never relayed to a PPU Gateway.
 * Manager errors (400 / 503 DEVICE_SELECTOR_UNAVAILABLE) pass through
 * unchanged; the BFF never substitutes an empty result.
 */
export async function relayManagerDeviceSearchRequest(request: Request): Promise<Response> {
  if (request.method !== "GET") {
    return json(405, {
      ok: false,
      error: { code: "method_not_allowed", message: "Device Selector is read-only" },
    });
  }
  const incoming = new URL(request.url);
  return await relayManagerRequest(request, `/api/devices/search${incoming.search}`, false);
}

export async function relayManagerCatalogManagementRequest(request: Request, action: string): Promise<Response> {
  if (!/^(official|search|export|diff|validate|validate-official|local|delete-local|link-local-official|stage|publish|rollback|evidence)?$/.test(action)) {
    return json(404, { ok: false, error: { message: "unknown Catalog action" } });
  }
  if (request.method !== "GET" && request.method !== "POST") {
    return json(405, { ok: false, error: { message: "Catalog method is not allowed" } });
  }
  const write = request.method === "POST";
  if (write && !["validate", "validate-official", "local", "delete-local", "link-local-official", "stage", "publish", "rollback", "evidence"].includes(action)) {
    return json(405, { ok: false, error: { message: "Catalog write action is not allowed" } });
  }
  const incoming = new URL(request.url);
  if (write) {
    const origin = request.headers.get("Origin");
    if ((origin && origin !== incoming.origin) || request.headers.get("Sec-Fetch-Site") === "cross-site") {
      return json(403, { ok: false, error: { message: "Catalog writes require same-origin Console access" } });
    }
  }
  return await relayManagerRequest(request, `/api/catalog/management${action ? `/${action}` : ""}${incoming.search}`, write, true, "passthrough", false, write);
}

/** Start, stop or read the built-in Mock fleet; writes are same-origin only. */
export async function relayManagerMockFleetRequest(request: Request, action = ""): Promise<Response> {
  if (action !== "" && action !== "start" && action !== "stop") {
    return json(404, { ok: false, error: { message: "unknown Mock fleet action" } });
  }
  const write = action !== "";
  if (request.method !== (write ? "POST" : "GET")) {
    return json(405, { ok: false, error: { message: "Mock fleet method is not allowed" } });
  }
  const origin = request.headers.get("Origin");
  if (write && ((origin && origin !== new URL(request.url).origin)
      || request.headers.get("Sec-Fetch-Site") === "cross-site")) {
    return json(403, { ok: false, error: { message: "Mock fleet control requires same-origin Console access" } });
  }
  return await relayManagerRequest(request, `/api/mock-fleet${write ? `/${action}` : ""}`, write, true);
}

export async function relayManagerRegistryRequest(request: Request, alias?: string): Promise<Response> {
  if (!["GET", "POST", "PATCH", "DELETE"].includes(request.method)) {
    return json(405, {
      ok: false,
      error: { code: "method_not_allowed", message: "Manager registry BFF method is not allowed" },
    });
  }
  if (alias && !validPpuAlias(alias)) {
    return json(400, {
      ok: false,
      error: { code: "invalid_alias", message: "PPU registry alias is invalid" },
    });
  }
  // The only query forwarded: the operator saw what the removal leaves open (#1871).
  const confirmed = alias && request.method === "DELETE"
    && new URL(request.url).searchParams.get("open_items") === "confirmed" ? "?open_items=confirmed" : "";
  const suffix = alias ? `/${encodeURIComponent(alias)}${confirmed}` : "";
  const bodyAllowed = request.method === "POST" || request.method === "PATCH";
  return await relayManagerRequest(request, `/api/registry${suffix}`, bodyAllowed, true);
}

export async function relayManagerNetworkCommissioningRequest(
  request: Request,
  alias: string,
): Promise<Response> {
  const normalizedAlias = alias.trim();
  if (!validPpuAlias(normalizedAlias)) {
    return json(400, {
      ok: false,
      error: { code: "invalid_alias", message: "PPU registry alias is invalid" },
    });
  }
  if (!["GET", "POST"].includes(request.method)) {
    return json(405, {
      ok: false,
      error: { code: "method_not_allowed", message: "Network commissioning supports GET and POST only" },
    });
  }
  const target = `/api/registry/${encodeURIComponent(normalizedAlias)}/network-commissioning`;
  return await relayManagerRequest(request, target, request.method === "POST", true);
}

const SSE_COOKIE = "plasma-manager-events";
const SSE_SESSION_SECONDS = 900;
const SSE_TOKEN_PATTERN = /^[A-Za-z0-9_-]{32,128}$/;
const SSE_HEADERS = {
  "Cache-Control": "no-store, no-transform",
  "X-Content-Type-Options": "nosniff",
  "X-Accel-Buffering": "no",
};

function sseEqual(actual: string, expected: string): boolean {
  const a = Buffer.from(actual, "utf8");
  const b = Buffer.from(expected, "utf8");
  return a.length === b.length && timingSafeEqual(a, b);
}

function sseConfig(request: Request) {
  managerRoutingRequired();
  const service = process.env.PLASMA_MANAGER_SSE_SERVICE_TOKEN ?? "";
  const reader = process.env.PLASMA_CONTROLLER_SSE_READ_TOKEN ?? "";
  if (!SSE_TOKEN_PATTERN.test(service) || !SSE_TOKEN_PATTERN.test(reader) || service === reader) {
    throw new Error("SSE credentials are not configured");
  }
  const configured = process.env.PLASMA_CONTROL_STATION_PUBLIC_ORIGIN;
  const origin = new URL(configured ?? new URL(request.url).origin);
  // Remote/browser transport must be HTTPS with explicitly configured
  // origin. Local installations can operate over loopback HTTP, offline.
  if (configured !== undefined) {
    if (origin.protocol !== "https:" || origin.origin !== configured ||
        origin.username || origin.password) throw new Error("Invalid public origin");
  } else if (origin.protocol !== "http:" || !LOOPBACK_HOSTS.has(origin.hostname)) {
    throw new Error("SSE requires a configured public origin or local HTTP");
  }
  return { service, reader, origin: origin.origin, secure: origin.protocol === "https:",
           manager: managerApiBase() };
}

function sseRequestAllowed(request: Request, origin: string): boolean {
  const supplied = request.headers.get("Origin");
  const site = request.headers.get("Sec-Fetch-Site");
  return !new URL(request.url).search &&
    (supplied === null ? request.method === "GET" : supplied === origin) &&
    (site === null || site === "same-origin" || site === "none");
}

function sseSignature(reader: string, payload: string): string {
  return createHmac("sha256", reader).update("plasma-sse-read-v1\n" + payload).digest("base64url");
}

function sseSessionExpiry(request: Request, reader: string): number | null {
  const candidates = (request.headers.get("Cookie") ?? "").split(";")
    .map(field => field.trim()).filter(field => field.startsWith(SSE_COOKIE + "="));
  if (candidates.length !== 1) return null;
  const token = candidates[0].slice(SSE_COOKIE.length + 1);
  const parts = token.split(".");
  if (parts.length !== 3 || !/^\d{1,12}$/.test(parts[0]) ||
      !/^[A-Za-z0-9_-]{32}$/.test(parts[1])) return null;
  const [expires, nonce, signature] = parts;
  const end = Number(expires) * 1000;
  const now = Date.now();
  if (!Number.isSafeInteger(end) || end <= now || end > now + SSE_SESSION_SECONDS * 1000 ||
      !sseEqual(signature, sseSignature(reader, expires + "." + nonce))) return null;
  return end;
}

/** Establish a read-only browser SSE capability, not a maintenance session. */
export function issueManagerEventsSession(request: Request): Response {
  let config: ReturnType<typeof sseConfig>;
  try { config = sseConfig(request); }
  catch { return json(503, { ok: false, error: { message: "SSE is not configured" } }); }
  if (request.method !== "POST" || !sseRequestAllowed(request, config.origin)) {
    return json(403, { ok: false, error: { message: "SSE request denied" } });
  }
  if (!sseEqual(request.headers.get("Authorization") ?? "", "Bearer " + config.reader)) {
    return json(401, { ok: false, error: { message: "SSE authorization required" } });
  }
  const expires = Math.floor(Date.now() / 1000) + SSE_SESSION_SECONDS;
  const payload = expires + "." + randomBytes(24).toString("base64url");
  const cookie = SSE_COOKIE + "=" + payload + "." + sseSignature(config.reader, payload) +
    "; Path=/api/manager/events; Max-Age=" + SSE_SESSION_SECONDS + "; HttpOnly; SameSite=Strict" +
    (config.secure ? "; Secure" : "");
  return new Response(null, { status: 204, headers: { ...SSE_HEADERS, "Set-Cookie": cookie } });
}

/** Relay only the fixed SSE endpoint. No buffering, redirect or write authority. */
export async function relayManagerEvents(request: Request): Promise<Response> {
  let config: ReturnType<typeof sseConfig>;
  try { config = sseConfig(request); }
  catch { return json(503, { ok: false, error: { message: "SSE is not configured" } }); }
  if (request.method !== "GET" || !sseRequestAllowed(request, config.origin)) {
    return json(403, { ok: false, error: { message: "SSE request denied" } });
  }
  const expires = sseSessionExpiry(request, config.reader);
  if (expires === null) return json(401, { ok: false, error: { message: "SSE authorization required" } });

  const upstream = new AbortController();
  const abort = () => upstream.abort();
  if (request.signal.aborted) abort();
  else request.signal.addEventListener("abort", abort, { once: true });
  // Bound only the initial response and the credential lifetime, not the
  // normal 130s REST timeout. Streaming must continue across heartbeats.
  const headerTimer = setTimeout(abort, MANAGER_SELECTION_TIMEOUT_MS);
  const expiryTimer = setTimeout(abort, Math.max(0, expires - Date.now()));
  const cleanup = () => {
    clearTimeout(headerTimer);
    clearTimeout(expiryTimer);
    request.signal.removeEventListener("abort", abort);
  };
  try {
    const response = await fetch(config.manager + "/api/events", {
      headers: { Accept: "text/event-stream", Authorization: "Bearer " + config.service },
      cache: "no-store", redirect: "manual", signal: upstream.signal,
    });
    clearTimeout(headerTimer);
    if (!response.ok || responseMediaType(response) !== "text/event-stream" || !response.body) {
      abort();
      cleanup();
      return json(response.status === 503 ? 503 : 502,
                  { ok: false, error: { message: "Manager SSE unavailable" } });
    }
    const reader = response.body.getReader();
    const stream = new ReadableStream<Uint8Array>({
      async pull(controller) {
        try {
          const next = await reader.read();
          if (next.done) { cleanup(); controller.close(); }
          else controller.enqueue(next.value);
        } catch (error) {
          abort(); cleanup(); controller.error(error);
        }
      },
      async cancel() {
        abort(); cleanup();
        try { await reader.cancel(); } catch { /* upstream already aborted */ }
      },
    });
    return new Response(stream, { headers: { ...SSE_HEADERS, "Content-Type": "text/event-stream; charset=utf-8" } });
  } catch {
    abort(); cleanup();
    return json(503, { ok: false, error: { message: "Manager SSE unavailable" } });
  }
}
