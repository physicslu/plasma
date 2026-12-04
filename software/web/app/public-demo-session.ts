import { randomUUID } from "node:crypto";

const COOKIE = "plasma-demo-session";
const configuredIdle = Number(process.env.PLASMA_PUBLIC_DEMO_IDLE_MS);
const IDLE_MS = Number.isInteger(configuredIdle) && configuredIdle >= 5_000 && configuredIdle <= 15 * 60 * 1000
  ? configuredIdle : 15 * 60 * 1000;
const RETRY_MS = Math.min(IDLE_MS, 30 * 1000);

type Session = { id: string; touched: number; batches: Set<string>; pendingSubmissions: number; pendingMutations: number; timer?: ReturnType<typeof setTimeout>; rotating: boolean };
const globalSession = globalThis as typeof globalThis & { __plasmaPublicDemoSession?: Session };

async function batchesSettled(session: Session): Promise<boolean> {
  if (session.pendingSubmissions > 0) return false;
  const manager = process.env.PLASMA_MANAGER_API_URL;
  if (!manager || !/^http:\/\/127\.0\.0\.1:\d+$/.test(manager)) return false;
  for (const id of session.batches) {
    try {
      const response = await fetch(`${manager}/api/programming/batches/${id}`, {
        cache: "no-store", signal: AbortSignal.timeout(5_000),
      });
      if (!response.ok) return false;
      const payload = await response.json() as { batch?: { state?: string; outcome?: string } };
      if (payload.batch?.state !== "finished" ||
          !["PASS", "FAIL", "PARTIAL", "BLOCKED"].includes(payload.batch.outcome ?? "")) return false;
    } catch {
      return false;
    }
  }
  return true;
}

function schedule(session: Session, delay = IDLE_MS): void {
  if (session.timer) clearTimeout(session.timer);
  session.timer = setTimeout(async () => {
    if (globalSession.__plasmaPublicDemoSession !== session || session.rotating) return;
    const remaining = session.touched + IDLE_MS - Date.now();
    if (remaining > 0) return schedule(session, remaining);
    if (session.pendingMutations > 0 || session.pendingSubmissions > 0) return schedule(session, RETRY_MS);
    // Close admission BEFORE the first asynchronous Manager lookup. Requests
    // already through the proxy must also acquire a mutation lease before
    // forwarding, so no accepted mutation can cross this boundary.
    session.rotating = true;
    const settled = await batchesSettled(session);
    if (globalSession.__plasmaPublicDemoSession !== session) return;
    if (!settled || session.pendingMutations > 0 || session.pendingSubmissions > 0 ||
        Date.now() < session.touched + IDLE_MS) {
      session.rotating = false;
      return schedule(session, RETRY_MS);
    }
    // Exit code 75 makes the supervisor replace the entire Mock-only stack.
    // The Manager and Virtual Flash cannot cross a visitor boundary.
    process.exit(75);
  }, delay);
  session.timer.unref?.();
}

/** Acquire immediately before forwarding a public write; release after its response is consumed. */
export function beginPublicDemoMutation(request: Request): (() => void) | null {
  const session = globalSession.__plasmaPublicDemoSession;
  const cookies = (request.headers.get("Cookie") ?? "").split(";")
    .map(field => field.trim()).filter(field => field.startsWith(COOKIE + "="));
  if (!session || session.rotating || cookies.length !== 1 ||
      cookies[0].slice(COOKIE.length + 1) !== session.id) return null;
  session.pendingMutations += 1;
  session.touched = Date.now();
  schedule(session);
  let released = false;
  return () => {
    if (released) return;
    released = true;
    session.pendingMutations -= 1;
    if (globalSession.__plasmaPublicDemoSession === session) {
      session.touched = Date.now();
      schedule(session);
    }
  };
}

export function publicDemoMutationDenied(): Response {
  return Response.json({ ok: false, error: {
    code: "public_demo_busy", message: "The Mock Demo is in use or safely resetting. Retry later.",
  } }, { status: 503, headers: { "Cache-Control": "no-store" } });
}

export function recordPublicDemoBatch(id: string): boolean {
  if (!/^[a-f0-9]{32}$/.test(id)) return false;
  const session = globalSession.__plasmaPublicDemoSession;
  if (!session) return false;
  session.batches.add(id);
  return true;
}

export function setPublicDemoSubmissionUncertain(uncertain: boolean): void {
  const session = globalSession.__plasmaPublicDemoSession;
  if (session) session.pendingSubmissions = Math.max(0, session.pendingSubmissions + (uncertain ? 1 : -1));
}

export function admitPublicDemoVisitor(cookie: string | undefined, readOnly = false): { allowed: boolean; id?: string; status?: number } {
  const now = Date.now();
  let session = globalSession.__plasmaPublicDemoSession;
  if (!session) {
    session = { id: randomUUID(), touched: now, batches: new Set(), pendingSubmissions: 0, pendingMutations: 0, rotating: false };
    globalSession.__plasmaPublicDemoSession = session;
    schedule(session);
    return { allowed: true, id: session.id };
  }
  if (session.rotating) {
    if (!readOnly || cookie !== session.id) return { allowed: false, status: 503 };
    // This authenticated read makes the session non-idle. Keep the mutation
    // gate closed until the in-flight settlement lookup returns.
    session.touched = now;
    return { allowed: true, id: session.id };
  }
  if (cookie !== session.id) return { allowed: false, status: 423 };
  session.touched = now;
  schedule(session);
  return { allowed: true };
}

export function publicDemoSessionCookie(id: string, secure: boolean): string {
  return `${COOKIE}=${id}; Path=/; HttpOnly; SameSite=Strict; Max-Age=1800${secure ? "; Secure" : ""}`;
}

export const PUBLIC_DEMO_SESSION_COOKIE = COOKIE;
