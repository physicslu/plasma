/** One read-only invalidation stream per browser tab, shared by all observers.
 * REST snapshots and Cycle History remain authoritative. No programming writes,
 * replay log, third-party dependency or persistent credential is introduced.
 */
export type ManagerEventTopic = "fleet" | "batch" | "cycle";
type WireTopic = ManagerEventTopic | "resync";
export type ManagerEventsStatus = "polling" | "connecting" | "live";

const EVENTS_PATH = "/api/manager/events";
const SESSION_MARKER = "plasma-sse-enabled-v1"; // consent only; never a credential
export const RECONCILE_MS = 30_000;
const RENEW_MS = 12 * 60_000; // server session expires after 15 minutes
const CONNECT_TIMEOUT_MS = 10_000;
const TOPICS = new Set<WireTopic>(["fleet", "batch", "cycle", "resync"]);

let status: ManagerEventsStatus = "polling";
let revision = 0;
const revisions: Record<WireTopic, number> = { fleet: 0, batch: 0, cycle: 0, resync: 0 };
const statusListeners = new Set<() => void>();
const eventListeners = new Set<() => void>();
let generation = 0;
let enabled = false;
let readToken: string | null = null;
let source: EventSource | null = null;
let retry: ReturnType<typeof setTimeout> | undefined;
let renew: ReturnType<typeof setTimeout> | undefined;
let connectTimeout: ReturnType<typeof setTimeout> | undefined;
let admission: AbortController | null = null;
let failures = 0;

function rememberConsent(value: boolean) {
  try {
    if (value) window.sessionStorage.setItem(SESSION_MARKER, "1");
    else window.sessionStorage.removeItem(SESSION_MARKER);
  } catch { /* storage is optional, never an authentication source */ }
}

function notify(topics: readonly WireTopic[]) {
  revision += 1;
  for (const topic of topics) revisions[topic] = revision;
  for (const listener of eventListeners) listener();
}

function setStatus(next: ManagerEventsStatus) {
  if (status === next) return;
  const lostLive = status === "live" && next !== "live";
  status = next;
  for (const listener of statusListeners) listener();
  // Immediately recover through REST when the stream is lost.
  if (lostLive) notify(["resync"]);
}

export function getManagerEventsStatus(): ManagerEventsStatus { return status; }
export function subscribeManagerEventsStatus(listener: () => void): () => void {
  statusListeners.add(listener);
  return () => { statusListeners.delete(listener); };
}
export function managerEventRevision(): number { return revision; }
export function managerTopicRevision(topic: ManagerEventTopic): number {
  return Math.max(revisions[topic], revisions.resync);
}

function closeStream() {
  clearTimeout(connectTimeout);
  clearTimeout(retry);
  connectTimeout = retry = undefined;
  const old = source;
  source = null;
  old?.close();
}

function disconnect(forgetConsent: boolean) {
  generation += 1;
  enabled = false;
  readToken = null;
  failures = 0;
  admission?.abort();
  admission = null;
  clearTimeout(renew);
  renew = undefined;
  closeStream();
  if (forgetConsent) rememberConsent(false);
  setStatus("polling");
}

export function disableManagerEvents(): void { disconnect(true); }

/** Browser root lifecycle. A reload may reuse the HttpOnly cookie, not the token. */
export function restoreManagerEvents(): () => void {
  if (typeof window !== "undefined" && !enabled) {
    let consent = false;
    try { consent = window.sessionStorage.getItem(SESSION_MARKER) === "1"; } catch { /* optional */ }
    if (consent) {
      enabled = true;
      connect(generation);
    }
  }
  return () => disconnect(false);
}

function parseTopics(value: string): WireTopic[] | null {
  try {
    const message = JSON.parse(value) as { v?: unknown; topics?: unknown };
    if (message.v !== 1 || !Array.isArray(message.topics) ||
        message.topics.length === 0 || message.topics.length > TOPICS.size ||
        !message.topics.every(topic => TOPICS.has(topic as WireTopic))) return null;
    return [...new Set(message.topics as WireTopic[])];
  } catch { return null; }
}

function connect(expected: number) {
  if (!enabled || generation !== expected) return;
  closeStream();
  setStatus("connecting");
  if (typeof EventSource === "undefined") { disableManagerEvents(); return; }
  let stream: EventSource;
  try { stream = new EventSource(EVENTS_PATH); }
  catch { disableManagerEvents(); return; }
  source = stream;
  function failed() {
    if (source !== stream || generation !== expected) return;
    closeStream();
    setStatus("polling");
    // Native EventSource does not expose HTTP 401/503. Close it ourselves to
    // prevent an unbounded implicit retry loop on expired/unconfigured sessions.
    failures += 1;
    if (failures >= 5) { disableManagerEvents(); return; }
    retry = setTimeout(() => connect(expected), Math.min(1000 * 2 ** (failures - 1), 16_000));
  }
  connectTimeout = setTimeout(failed, CONNECT_TIMEOUT_MS);
  stream.onerror = failed;
  stream.addEventListener("invalidate", event => {
    if (source !== stream || generation !== expected) return;
    const topics = parseTopics((event as MessageEvent<string>).data);
    if (!topics) return;
    // HTTP open alone is not sufficient: first consume the server's resync
    // marker, then wake every existing read observer for a fresh REST snapshot.
    if (status !== "live") {
      if (!topics.includes("resync")) return;
      clearTimeout(connectTimeout);
      failures = 0;
      setStatus("live");
    }
    notify(topics);
  });
}

async function admit(token: string, expected: number): Promise<boolean> {
  const controller = new AbortController();
  admission = controller;
  const timeout = setTimeout(() => controller.abort(), CONNECT_TIMEOUT_MS);
  try {
    const response = await fetch(EVENTS_PATH, {
      method: "POST", headers: token ? { Authorization: "Bearer " + token } : {},
      credentials: "same-origin", cache: "no-store", redirect: "error", signal: controller.signal,
    });
    return enabled && generation === expected && response.status === 204;
  } catch { return false; }
  finally {
    clearTimeout(timeout);
    if (admission === controller) admission = null;
  }
}

function scheduleRenewal(expected: number) {
  clearTimeout(renew);
  renew = setTimeout(async () => {
    const token = readToken;
    if (!enabled || generation !== expected || token === null) return;
    const accepted = await admit(token, expected);
    if (generation !== expected) return;
    if (!accepted) { disableManagerEvents(); return; }
    connect(expected);
    scheduleRenewal(expected);
  }, RENEW_MS);
}

export async function enableManagerEvents(token: string): Promise<void> {
  if (!/^[A-Za-z0-9_-]{32,128}$/.test(token)) throw new Error("Invalid SSE read credential");
  disconnect(true);
  enabled = true;
  const expected = generation;
  setStatus("connecting");
  const accepted = await admit(token, expected);
  if (generation !== expected) return;
  if (!accepted) {
    disableManagerEvents();
    throw new Error("SSE read session unavailable or denied");
  }
  // Memory only for renewal in this tab. The server sets the HttpOnly cookie.
  readToken = token;
  rememberConsent(true);
  connect(expected);
  scheduleRenewal(expected);
}

/** The public Mock-only BFF grants the same read-only SSE cookie without a
 * browser credential. The server enables this only for its fixed Mock PPU. */
export async function enablePublicMockEvents(): Promise<void> {
  if (enabled && readToken !== null) return;
  if (enabled) disconnect(false);
  enabled = true;
  const expected = generation;
  setStatus("connecting");
  const accepted = await admit("", expected);
  if (generation !== expected) return;
  if (!accepted) { disableManagerEvents(); return; }
  readToken = "";
  rememberConsent(true);
  connect(expected);
  scheduleRenewal(expected);
}

/** Wake for a newer relevant invalidation, or a bounded REST reconciliation.
 * Capture the revision BEFORE the preceding read; events arriving during an
 * in-flight read therefore cannot be lost. No queue grows with event count.
 */
export function waitForManagerEvents(
  topics: readonly ManagerEventTopic[], since: number, fallbackMs: number,
  signal?: AbortSignal, reconcileMs = RECONCILE_MS,
): Promise<void> {
  if (signal?.aborted) return Promise.resolve();
  return new Promise(resolve => {
    let wake: ReturnType<typeof setTimeout> | undefined;
    const timer = setTimeout(done, status === "live" ? reconcileMs : fallbackMs);
    function done() {
      clearTimeout(timer);
      clearTimeout(wake);
      eventListeners.delete(onEvent);
      signal?.removeEventListener("abort", done);
      resolve();
    }
    function onEvent() {
      if (wake !== undefined) return;
      if (revisions.resync > since || topics.some(topic => revisions[topic] > since)) {
        // Coalesce bursts; never start another REST read while the previous one
        // is in flight. The observer reads the latest authoritative snapshot.
        wake = setTimeout(done, Math.min(100, fallbackMs));
      }
    }
    eventListeners.add(onEvent);
    signal?.addEventListener("abort", done, { once: true });
    if (signal?.aborted) done();
    else onEvent();
  });
}

/** Shared serial read observer. A failing REST read retries at its existing
 * interval even if the SSE transport remains connected.
 */
export async function observeManagerEvents(
  topics: readonly ManagerEventTopic[], fallbackMs: number,
  refresh: () => Promise<void>, signal: AbortSignal,
): Promise<void> {
  while (!signal.aborted) {
    const since = managerEventRevision();
    let failed = false;
    try { await refresh(); } catch { failed = true; }
    if (signal.aborted) return;
    await waitForManagerEvents(topics, since, fallbackMs, signal, failed ? fallbackMs : RECONCILE_MS);
  }
}
