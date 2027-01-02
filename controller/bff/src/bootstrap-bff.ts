import { managerApiBase, managerRoutingRequired, readManagedBody, validPpuAlias } from "./manager-bff";
import {
  hasMaintenanceCapability,
  issueMaintenanceCapabilityCookie,
  maintenanceCapabilityActor,
  maintenanceCapabilityConfigured,
  maintenanceCapabilityRequired,
  maintenanceMutationOriginAllowed,
} from "./maintenance-capability.mjs";

const MAX_BOOTSTRAP_BROWSER_REQUEST_BYTES = 2 * 1024 * 1024;
const BOOTSTRAP_TIMEOUT_MS = 45_000;
const UPLOAD_ID = "[0-9a-f]{32}";
const RUN_ID = "[0-9a-f]{32}";
const BOOTSTRAP_POST_ACTIONS = [
  // LOM-P2A-2: local enrollment (button or engineering/SD ticket) replaces
  // the retired manual pairing token; explicit recovery actions need the
  // maintenance capability like every other mutation.
  /^enrollment$/,
  /^recovery$/,
  /^ps-loopback$/,
  /^uploads$/,
  /^deployments$/,
  // #2119: only the action that ends an interrupted Bundle installation; see
  // bundleReconciliationOnly.
  /^deployment\/reconcile$/,
  new RegExp(`^uploads/${UPLOAD_ID}/chunks$`),
  new RegExp(`^uploads/${UPLOAD_ID}/commit$`),
  // The OUTCOME_UNKNOWN acknowledgement of one PPU-scoped run.
  new RegExp(`^programming/runs/${RUN_ID}/acknowledge$`),
  // Programming is NOT here: every Job, Read Memory included, belongs to a
  // Manager-owned Batch at /api/manager/programming (PR-C, ADR 5.8).
  // The single plan + run retired in U2.
];
// Read Memory binary of a PASS read run. The Manager re-hashes the bytes
// against the run receipt; the Browser never reads from a PPU.
const READ_OUTPUT_ACTION = new RegExp(`^programming/runs/${RUN_ID}/output$`);
const BOOTSTRAP_GET_ACTIONS = [
  /^$/,
  /^programming\/routes$/,
  new RegExp(`^programming/runs/${RUN_ID}$`),
  READ_OUTPUT_ACTION,
];

// The canonical Manager-owned programming resources. They are not under a
// PPU alias, and they stay under /api/manager so the maintenance capability
// cookie (Path=/api/manager) is still presented with them.
const PROGRAMMING_POST_RESOURCES = [
  /^profiles$/,
  // A Config and Programming Image become the file the user keeps; or what a file is (#2052).
  /^projects(?:\/(?:open|export|import))?$/,
  /^batches$/,
  new RegExp(`^batches/${RUN_ID}/stop$`),
  // Manual Repeat: the operator's Continue of one paused Site (WP-02).
  new RegExp(`^batches/${RUN_ID}/continue$`),
  /^starts$/,
  new RegExp(`^starts/${RUN_ID}/void$`),
  // A person ends the pending evidence ACKs of a removed PPU (#1871).
  /^removed-ppu-acks$/,
];
// Controller-local Programming Profiles (Profile v2 Phase 3): Manager-owned,
// not under a PPU. Create is POST; save is PUT and delete is DELETE of one
// Profile, each naming the revision it was shown.
const PROFILE_RESOURCE = new RegExp(`^profiles/${RUN_ID}$`);
const PROGRAMMING_GET_RESOURCES = [
  /^history$/,
  // The open OUTCOME_UNKNOWN runs, and one with what its PPU recorded (#1857).
  new RegExp(`^unknown-runs(?:/${RUN_ID})?$`),
  /^removed-ppu-acks$/,
  /^profiles$/,
  /^fpga-images$/,
  PROFILE_RESOURCE,
  new RegExp(`^batches/${RUN_ID}$`),
  // Cycle History of one Batch: read-only, cursor-paged (Batch Statistics v1).
  new RegExp(`^batches/${RUN_ID}/cycles$`),
  new RegExp(`^starts/${RUN_ID}$`),
];
const CYCLE_HISTORY_RESOURCE = new RegExp(`^batches/${RUN_ID}/cycles$`);
// PERF-04-01 unified production log: Console events, log files, settings.
// Reads carry no capability, like History; every mutation (new file, delete
// a CLOSED file, settings) needs the maintenance capability of the PPU this
// Console acts for, like a Profile. Clear Console never reaches the Manager.
const LOG_EVENTS = "production-log/events";
const LOG_FILE = /^production-log\/files\/\d{8}_\d{6}(?:_\d{2,})?\.log$/;
const LOG_GET_RESOURCES = [/^production-log\/(?:events|files|settings)$/, LOG_FILE];

/**
 * The only query a programming read forwards: the Cycle History cursor, as
 * plain decimal integers. Anything else is dropped, never passed through.
 */
function programmingReadQuery(request: Request, resource: string): string {
  const params = new URL(request.url).searchParams;
  const kept = new URLSearchParams();
  // Profiles: the exact-ICPN filter of the list, the revision of one Profile.
  if (request.method === "GET" && resource === "profiles") {
    const icpn = params.get("icpn");
    if (icpn != null && /^[A-Za-z0-9][A-Za-z0-9._+/-]{0,95}$/.test(icpn)) kept.set("icpn", icpn);
    // Narrows the built-in Profiles to the Routes this PPU's class may run.
    const alias = params.get("ppu_alias");
    if (alias != null && validPpuAlias(alias.trim())) kept.set("ppu_alias", alias.trim());
    const query = kept.toString();
    return query ? `?${query}` : "";
  }
  if ((request.method === "GET" || request.method === "DELETE") && PROFILE_RESOURCE.test(resource)) {
    const revision = params.get("revision");
    if (revision != null && /^[1-9]\d{0,8}$/.test(revision)) kept.set("revision", revision);
    const query = kept.toString();
    return query ? `?${query}` : "";
  }
  if (request.method === "GET" && (resource === LOG_EVENTS || LOG_FILE.test(resource))) {
    if (resource === LOG_EVENTS) {
      const date = params.get("date");
      if (date != null && /^\d{4}-\d{2}-\d{2}$/.test(date)) kept.set("date", date);
    }
    for (const name of resource === LOG_EVENTS ? ["after", "before", "limit"] : ["offset", "limit"]) {
      const value = params.get(name);
      if (value != null && /^\d{1,12}$/.test(value)) kept.set(name, value);
    }
    const query = kept.toString();
    return query ? `?${query}` : "";
  }
  if (request.method !== "GET" || (!CYCLE_HISTORY_RESOURCE.test(resource) && resource !== "history")) return "";
  if (resource === "history") {
    const date = params.get("date");
    if (date && /^\d{4}-\d{2}-\d{2}$/.test(date)) kept.set("date", date);
  }
  for (const name of ["offset", "limit"]) {
    const value = params.get(name);
    if (value != null && /^\d{1,9}$/.test(value)) kept.set(name, value);
  }
  const query = kept.toString();
  return query ? `?${query}` : "";
}

function json(status: number, payload: object): Response {
  return Response.json(payload, {
    status,
    headers: {
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

function bootstrapActionAllowed(method: string, action: string): boolean {
  if (method === "GET") return BOOTSTRAP_GET_ACTIONS.some(pattern => pattern.test(action));
  if (method !== "POST") return false;
  return BOOTSTRAP_POST_ACTIONS.some(pattern => pattern.test(action));
}

/**
 * The Browser may ask only to end an interrupted Bundle installation. Any other
 * reconciliation (the Runtime one has other fields) stays outside the Console.
 */
function bundleReconciliationOnly(body: ArrayBuffer): boolean {
  try {
    const value = JSON.parse(new TextDecoder().decode(body)) as Record<string, unknown> | null;
    return value !== null && Object.keys(value).sort().join() === "action,explicit_request,transaction_id"
      && value.action === "bundle.install.reconcile" && value.explicit_request === true
      && typeof value.transaction_id === "string" && /^[0-9a-f]{32}$/.test(value.transaction_id);
  } catch {
    return false;
  }
}

function programmingResourceAllowed(method: string, resource: string): boolean {
  if (method === "GET") {
    return PROGRAMMING_GET_RESOURCES.some(pattern => pattern.test(resource))
      || LOG_GET_RESOURCES.some(pattern => pattern.test(resource));
  }
  if (method === "PUT") return PROFILE_RESOURCE.test(resource) || resource === "production-log/settings";
  if (method === "DELETE") return PROFILE_RESOURCE.test(resource);
  if (method !== "POST") return false;
  return resource === "production-log/rotate" || resource === "production-log/operator-events"
    || PROGRAMMING_POST_RESOURCES.some(pattern => pattern.test(resource));
}

/** The PPUs a Batch request would operate, or null when it names none. */
function targetAliases(body: Uint8Array): string[] | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(new TextDecoder().decode(body));
  } catch {
    return null;
  }
  if (parsed == null || typeof parsed !== "object" || Array.isArray(parsed)) return null;
  const targets = (parsed as { targets?: unknown }).targets;
  if (!Array.isArray(targets) || targets.length === 0) return null;
  const aliases: string[] = [];
  for (const target of targets) {
    if (target == null || typeof target !== "object" || Array.isArray(target)) return null;
    const alias = (target as { ppu_alias?: unknown }).ppu_alias;
    if (typeof alias !== "string" || !validPpuAlias(alias.trim())) return null;
    aliases.push(alias.trim());
  }
  return aliases;
}

function responseHeaders(response: Response): Headers {
  return new Headers({
    "Cache-Control": response.headers.get("Cache-Control") ?? "no-store",
    "Content-Type": response.headers.get("Content-Type") ?? "application/json",
    "X-Content-Type-Options": "nosniff",
  });
}

function maintenanceCapabilityMisconfigured(): Response {
  return json(503, {
    ok: false,
    error: {
      code: "maintenance_authorization_unavailable",
      message: "Browser maintenance authorization is not configured",
    },
  });
}

export async function relayManagerBootstrapRequest(
  request: Request,
  alias: string,
  action: string,
): Promise<Response> {
  const normalizedAlias = alias.trim();
  const normalizedAction = action.replace(/^\/+|\/+$/g, "");
  if (!validPpuAlias(normalizedAlias)) {
    return json(400, {
      ok: false,
      error: { code: "invalid_alias", message: "PPU registry alias is invalid" },
    });
  }
  if (!bootstrapActionAllowed(request.method, normalizedAction)) {
    return json(404, {
      ok: false,
      error: { code: "bootstrap_route_not_allowed", message: "Bootstrap browser route is not allowlisted" },
    });
  }

  if (request.method === "POST") {
    try {
      maintenanceCapabilityConfigured();
      if (!maintenanceMutationOriginAllowed(request)) return maintenanceCapabilityRequired();
      if (normalizedAction !== "enrollment" && !hasMaintenanceCapability(request, normalizedAlias)) {
        return maintenanceCapabilityRequired();
      }
    } catch {
      return maintenanceCapabilityMisconfigured();
    }
  }

  try {
    managerRoutingRequired();
    const suffix = normalizedAction ? `/${normalizedAction}` : "";
    const target = `${managerApiBase()}/api/registry/${encodeURIComponent(normalizedAlias)}/bootstrap${suffix}`;
    let body: ArrayBuffer | undefined;
    if (request.method === "POST") {
      body = await request.arrayBuffer();
      if (body.byteLength <= 0 || body.byteLength > MAX_BOOTSTRAP_BROWSER_REQUEST_BYTES) {
        return json(413, {
          ok: false,
          error: { code: "bootstrap_request_too_large", message: "Bootstrap browser request exceeds BFF limit" },
        });
      }
      if (normalizedAction === "deployment/reconcile" && !bundleReconciliationOnly(body)) {
        return json(400, {
          ok: false,
          error: { code: "reconciliation_not_allowed", message: "Only an interrupted Bundle installation can be ended here" },
        });
      }
    }
    const response = await fetch(target, {
      method: request.method,
      headers: {
        Accept: "application/json",
        ...(body ? { "Content-Type": "application/json" } : {}),
      },
      body,
      cache: "no-store",
      signal: AbortSignal.timeout(BOOTSTRAP_TIMEOUT_MS),
    });
    const payload = await response.arrayBuffer();
    const mediaType = (response.headers.get("Content-Type") ?? "").toLowerCase();
    if (request.method === "GET" && READ_OUTPUT_ACTION.test(normalizedAction)
      && response.status === 200 && mediaType.includes("application/octet-stream")) {
      // Only this one route relays a binary, always as a download.
      const digest = response.headers.get("X-Plasma-Read-Sha256") ?? "";
      const disposition = response.headers.get("Content-Disposition") ?? "";
      return new Response(payload, {
        status: 200,
        headers: {
          "Cache-Control": "no-store",
          "Content-Type": "application/octet-stream",
          "Content-Disposition": /^attachment; filename="[A-Za-z0-9._+-]{1,160}"$/.test(disposition)
            ? disposition : 'attachment; filename="read-memory.bin"',
          "X-Content-Type-Options": "nosniff",
          ...(/^[0-9a-f]{64}$/.test(digest) ? { "X-Plasma-Read-Sha256": digest } : {}),
        },
      });
    }
    if (!mediaType.includes("application/json")) {
      return json(response.status >= 400 ? response.status : 502, {
        ok: false,
        error: {
          code: "bootstrap_upstream_non_json",
          message: "Manager Bootstrap route returned a non-JSON response",
          upstream_status: response.status,
        },
      });
    }
    const headers = responseHeaders(response);
    if (request.method === "POST" && normalizedAction === "enrollment" && response.ok) {
      const cookie = issueMaintenanceCapabilityCookie(normalizedAlias);
      if (cookie) headers.set("Set-Cookie", cookie);
    }
    return new Response(payload, { status: response.status, headers });
  } catch {
    return json(503, {
      ok: false,
      error: { code: "manager_unavailable", message: "Manager Bootstrap path is unavailable" },
    });
  }
}

/** One Manager programming resource, read for authorisation only. */
async function managerProgrammingRead(resource: string): Promise<unknown | null> {
  try {
    const response = await fetch(`${managerApiBase()}/api/programming/${resource}`, {
      method: "GET",
      headers: { Accept: "application/json" },
      cache: "no-store",
      signal: AbortSignal.timeout(BOOTSTRAP_TIMEOUT_MS),
    });
    if (!response.ok) return null;
    return await response.json();
  } catch {
    return null;
  }
}

function aliasesOfTargets(targets: unknown): string[] {
  if (!Array.isArray(targets)) return [];
  const aliases: string[] = [];
  for (const target of targets) {
    if (target == null || typeof target !== "object") return [];
    const alias = (target as { ppu_alias?: unknown }).ppu_alias;
    if (typeof alias !== "string" || !validPpuAlias(alias.trim())) return [];
    aliases.push(alias.trim());
  }
  return aliases;
}

/**
 * The PPUs a canonical mutation acts on, or null when they cannot be proven.
 *
 * Every one of these changes transaction or scheduling state, so each is
 * authorised exactly as the alias-scoped route it replaces was: by the
 * maintenance capability of the PPU it concerns. Where the Manager knows that
 * PPU - a Batch's Target Set, an admitted start's record - the Manager's
 * record decides, so a caller's claim can never widen anything. Only where no
 * PPU exists yet (a start that was issued and never admitted) does the caller
 * declare the PPU it is acting for, which is the same boundary the old
 * alias-scoped `programming/starts` route enforced through its path.
 */
async function authorizedAliases(
  resource: string, body: Uint8Array | undefined, declared: string | null,
): Promise<string[] | null | "unreadable"> {
  if (resource === "batches") return body ? targetAliases(body) : null;
  // A Profile belongs to this Controller, not to a PPU. Its editor acts for
  // the PPU selected in EMode, whose maintenance capability it must hold:
  // the same declared-PPU boundary as issuing a start.
  if (resource === "profiles" || PROFILE_RESOURCE.test(resource)) return declared ? [declared] : null;
  // Making or opening a Project file belongs to the Controller as well: same boundary.
  if (/^projects(?:\/|$)/.test(resource)) return declared ? [declared] : null;
  // The production log belongs to this Controller too: same boundary.
  if (resource === "production-log/operator-events" || resource === "removed-ppu-acks") {
    // Bind the recorded PPU to the same PPU whose capability is checked.
    if (!declared || !body || body.byteLength > 8192) return null;
    try {
      const event = JSON.parse(new TextDecoder().decode(body)) as { ppu_alias?: unknown } | null;
      return event?.ppu_alias === declared ? [declared] : null;
    } catch {
      return null;
    }
  }
  if (resource.startsWith("production-log/")) return declared ? [declared] : null;
  const stop = /^batches\/([0-9a-f]{32})\/(?:stop|continue)$/.exec(resource);
  if (stop) {
    // Stop queuing and Continue change the Manager's scheduling state for
    // these PPUs; the Manager's own Target Set decides which they are.
    const payload = await managerProgrammingRead(`batches/${stop[1]}`) as
      { batch?: { targets?: unknown } } | null;
    if (payload === null) return "unreadable";
    const aliases = aliasesOfTargets(payload?.batch?.targets);
    return aliases.length ? aliases : null;
  }
  const voided = /^starts\/([0-9a-f]{32})\/void$/.exec(resource);
  if (voided) {
    const payload = await managerProgrammingRead(`starts/${voided[1]}`) as
      { reconciliation?: { ppu_alias?: unknown; identity?: { targets?: unknown } | null } } | null;
    if (payload === null) return "unreadable";
    const view = payload?.reconciliation;
    const recorded = aliasesOfTargets(view?.identity?.targets);
    if (recorded.length) return recorded;
    const single = view?.ppu_alias;
    // An empty string is never a PPU identity (ADR 5.8): only a real alias is.
    if (typeof single === "string" && validPpuAlias(single.trim())) return [single.trim()];
    return declared ? [declared] : null;
  }
  // Issuing a start: nothing is admitted yet, so the caller declares the PPU.
  return declared ? [declared] : null;
}

/**
 * The canonical Manager-owned programming resources: the Batch and the start
 * it is admitted with (ADR 5.8). Neither sits under a PPU alias, because
 * neither is owned by a PPU.
 *
 * A canonical resource is not a lower bar. Every mutation here carries the
 * same-origin check AND the maintenance capability of every PPU it concerns,
 * which is what the alias-scoped routes it replaces required. A read is
 * allowlisted and carries no capability, exactly as the alias-scoped GET did.
 */
export async function relayManagerProgrammingRequest(
  request: Request,
  resource: string,
): Promise<Response> {
  const normalizedResource = resource.replace(/^\/+|\/+$/g, "");
  if (!programmingResourceAllowed(request.method, normalizedResource)) {
    return json(404, {
      ok: false,
      error: {
        code: "programming_route_not_allowed",
        message: "Manager programming browser route is not allowlisted",
      },
    });
  }

  let body: Awaited<ReturnType<typeof readManagedBody>>;
  if (request.method !== "GET") {
    try {
      maintenanceCapabilityConfigured();
      if (!maintenanceMutationOriginAllowed(request)) return maintenanceCapabilityRequired();
    } catch {
      return maintenanceCapabilityMisconfigured();
    }
    // Only a Batch and a Project carry a Bundle: they have the Manager's own body limit.
    body = request.method === "DELETE" ? undefined : await readManagedBody(
      request, /^(?:batches|projects(?:\/(?:open|export|import))?)$/.test(normalizedResource) ? undefined : MAX_BOOTSTRAP_BROWSER_REQUEST_BYTES);
    if (request.method !== "DELETE" && !body) {
      return json(413, {
        ok: false,
        error: {
          code: "bootstrap_request_too_large",
          message: "Bootstrap browser request exceeds BFF limit",
        },
      });
    }
    let aliases: string[] | null | "unreadable";
    try {
      // Declared by the caller, never forwarded to the Manager: it is a claim
      // about which PPU this Console acts for, and it only ever narrows.
      const claimed = new URL(request.url).searchParams.get("ppu_alias");
      const declared = claimed != null && validPpuAlias(claimed.trim()) ? claimed.trim() : null;
      aliases = await authorizedAliases(normalizedResource, body, declared);
    } catch {
      return maintenanceCapabilityMisconfigured();
    }
    if (aliases === "unreadable") {
      // The Manager could not be asked whose PPU this is. That is an outage,
      // not a refusal, and nothing was sent to it.
      return json(503, {
        ok: false,
        error: {
          code: "manager_unavailable",
          message: "Manager programming path is unavailable",
        },
      });
    }
    if (aliases === null || aliases.length === 0) {
      // Fail closed: an operation whose PPU cannot be established is refused
      // rather than authorised against nothing.
      return json(400, {
        ok: false,
        error: {
          code: "invalid_request",
          message: "this programming request must name the PPU it acts on",
        },
      });
    }
    try {
      for (const alias of aliases) {
        if (!hasMaintenanceCapability(request, alias)) return maintenanceCapabilityRequired();
      }
    } catch {
      return maintenanceCapabilityMisconfigured();
    }
    if (/^(?:batches\/[0-9a-f]{32}\/continue|removed-ppu-acks)$/.test(normalizedResource)) {
      // The Continue (and closing the ACKs of a removed PPU) is audited under the identity this BFF verified, never
      // one a browser names. The capability is per PPU, so the identity is
      // that of the continued Site's own PPU, which must be in the Batch.
      let parsed: Record<string, unknown>;
      try {
        parsed = JSON.parse(new TextDecoder().decode(body)) as Record<string, unknown>;
      } catch {
        parsed = {};
      }
      if (parsed == null || typeof parsed !== "object" || Array.isArray(parsed) || "actor" in parsed
          || typeof parsed.ppu_alias !== "string" || !aliases.includes(parsed.ppu_alias)) {
        return json(400, {
          ok: false,
          error: {
            code: "invalid_request",
            message: "this request names its PPU and never an actor",
          },
        });
      }
      let actor: string | null;
      try {
        actor = maintenanceCapabilityActor(request, parsed.ppu_alias);
      } catch {
        return maintenanceCapabilityMisconfigured();
      }
      if (!actor) return maintenanceCapabilityRequired();
      body = new TextEncoder().encode(JSON.stringify({ ...parsed, actor }));
    }
  }

  try {
    managerRoutingRequired();
    const query = programmingReadQuery(request, normalizedResource);
    const target = `${managerApiBase()}/api/programming/${normalizedResource}${query}`;
    const response = await fetch(target, {
      method: request.method,
      headers: {
        Accept: "application/json",
        ...(body ? { "Content-Type": "application/json" } : {}),
      },
      body,
      cache: "no-store",
      signal: AbortSignal.timeout(BOOTSTRAP_TIMEOUT_MS),
    });
    const payload = await response.arrayBuffer();
    const mediaType = (response.headers.get("Content-Type") ?? "").toLowerCase();
    if (!mediaType.includes("application/json")) {
      return json(response.status >= 400 ? response.status : 502, {
        ok: false,
        error: {
          code: "bootstrap_upstream_non_json",
          message: "Manager programming route returned a non-JSON response",
          upstream_status: response.status,
        },
      });
    }
    return new Response(payload, { status: response.status, headers: responseHeaders(response) });
  } catch {
    return json(503, {
      ok: false,
      error: { code: "manager_unavailable", message: "Manager programming path is unavailable" },
    });
  }
}
