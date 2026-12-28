import { json, LOOPBACK_HOSTS, relayManagerRequest } from "./manager-bff";
import { configuredHttpsOrigin } from "./maintenance-capability.mjs";

// The machine API for other hosts (AF-01 PR 2). `/api/machine/<resource>` is
// the Manager's `/api/<resource>`, for these routes only.
const MACHINE_ORIGIN_ENV = "PLASMA_MACHINE_API_ORIGIN";
const HEX_ID = "[0-9a-f]{32}";
const ORDER_ID = "[A-Za-z0-9][A-Za-z0-9._-]{0,63}";
const MACHINE_PREFIX = "/api/machine/";
const MACHINE_ROUTES: Record<string, RegExp> = {
  GET: new RegExp(`^(fleet|devices/search|programming/(history|batches/${HEX_ID}(/cycles)?|starts/${HEX_ID}|work-orders(/${ORDER_ID})?))$`),
  POST: new RegExp(`^programming/(starts(/${HEX_ID}/void)?|batches(/${HEX_ID}/stop)?|work-orders(/${ORDER_ID}/(close|handler-events))?)$`),
};
const MACHINE_BEARER = /^Bearer plasma_mc_[a-z0-9-]{1,32}\.[A-Za-z0-9_-]{43}$/;

const hostName = (url: string): string => new URL(url).hostname.replace(/\.$/, "");

function hostOf(variable: string): string | undefined {
  try {
    return hostName(configuredHttpsOrigin(variable));
  } catch {
    return undefined;
  }
}

function machineRefused(status: number, code: string, message: string): Response {
  return json(status, { ok: false, error: { code, message: `${message}; nothing was done` } });
}

/**
 * The machine host name serves the machine API and nothing else. The Console
 * has no login, so a TLS front that publishes too much, or passes on a path
 * that only becomes an Owner route once it is decoded, must not reach one.
 * A front that also replaces `Host` is known by its `X-Forwarded-Proto`: with
 * the machine API on, that is served only for the Console's own public origin.
 */
export function machineHostGuard(request: Request): Response | undefined {
  // relayMachineRequest judges its own prefix, whatever the host name.
  if (!process.env[MACHINE_ORIGIN_ENV] || new URL(request.url).pathname.startsWith(MACHINE_PREFIX)) return undefined;
  const requested = hostName(request.url);
  const reserved = hostOf(MACHINE_ORIGIN_ENV) ?? requested; // an invalid setting reserves every name
  if (requested !== reserved && (!request.headers.has("X-Forwarded-Proto")
    || requested === hostOf("PLASMA_CONTROL_STATION_PUBLIC_ORIGIN"))) return undefined;
  return machineRefused(404, "machine_host_only", `this host name serves only ${MACHINE_PREFIX}`);
}

/**
 * Relay one machine request. The Manager alone verifies the credential and its
 * scope. A request without one stops here, because the Manager would read it
 * as the local Owner. `X-Forwarded-Proto` can be believed only because this
 * server listens on loopback, where the TLS front is the one remote way in.
 */
export async function relayMachineRequest(request: Request): Promise<Response> {
  const reserved = hostOf(MACHINE_ORIGIN_ENV);
  if (!reserved || !LOOPBACK_HOSTS.has(process.env.HOST ?? "")) { // the Console must listen on loopback
    return machineRefused(503, "machine_api_unavailable", "the machine API is not configured");
  }
  if (hostName(request.url) !== reserved || request.headers.get("X-Forwarded-Proto") !== "https") {
    return machineRefused(403, "machine_https_required", "the machine API is served only over HTTPS on its own host name");
  }
  const { pathname, search } = new URL(request.url);
  const resource = pathname.slice(MACHINE_PREFIX.length);
  if (!MACHINE_ROUTES[request.method]?.test(resource)) {
    return machineRefused(404, "machine_route_not_allowed", "this is not a machine route");
  }
  const write = request.method === "POST";
  if (write && request.headers.has("Origin")) {
    return machineRefused(403, "browser_write_refused", "a browser cannot use the machine API");
  }
  if (!MACHINE_BEARER.test(request.headers.get("Authorization") ?? "")) {
    return machineRefused(401, "machine_credential_refused", "a machine credential is required");
  }
  return await relayManagerRequest(request, `/api/${resource}${search}`, write, true);
}
