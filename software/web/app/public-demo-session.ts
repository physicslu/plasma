import { randomUUID } from "node:crypto";

const COOKIE = "plasma-demo-session";
const configuredIdle = Number(process.env.PLASMA_PUBLIC_DEMO_IDLE_MS);
const IDLE_MS = Number.isInteger(configuredIdle) && configuredIdle >= 5_000 && configuredIdle <= 15 * 60 * 1000
  ? configuredIdle : 15 * 60 * 1000;
const RETRY_MS = Math.min(IDLE_MS, 30 * 1000);

type Session = { id: string; touched: number; batches: Set<string>; pendingSubmissions: number; timer?: ReturnType<typeof setTimeout>; rotating: boolean };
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
      if (payload.batch?.state !== "finished" || payload.batch.outcome === "OUTCOME_UNKNOWN") return false;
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
    if (!await batchesSettled(session)) return schedule(session, RETRY_MS);
    session.rotating = true;
    // Exit code 75 makes the supervisor replace the entire Mock-only stack.
    // The Manager and Virtual Flash cannot cross a visitor boundary.
    process.exit(75);
  }, delay);
  session.timer.unref?.();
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

export function admitPublicDemoVisitor(cookie: string | undefined): { allowed: boolean; id?: string; status?: number } {
  const now = Date.now();
  let session = globalSession.__plasmaPublicDemoSession;
  if (!session) {
    session = { id: randomUUID(), touched: now, batches: new Set(), pendingSubmissions: 0, rotating: false };
    globalSession.__plasmaPublicDemoSession = session;
    schedule(session);
    return { allowed: true, id: session.id };
  }
  if (session.rotating) return { allowed: false, status: 503 };
  if (cookie !== session.id) return { allowed: false, status: 423 };
  session.touched = now;
  schedule(session);
  return { allowed: true };
}

export function publicDemoSessionCookie(id: string, secure: boolean): string {
  return `${COOKIE}=${id}; Path=/; HttpOnly; SameSite=Strict; Max-Age=1800${secure ? "; Secure" : ""}`;
}

export const PUBLIC_DEMO_SESSION_COOKIE = COOKIE;
