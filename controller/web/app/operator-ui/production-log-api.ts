// PERF-04-01: the Controller's unified production log, as the EMode and
// PMode Console read and manage it. Browser -> same-origin BFF -> Manager.
// The Manager's append-only JSONL files are the single authoritative record;
// the Console only ever reads them, starts a new file, or deletes a file the
// Manager reports CLOSED (no Recovery dependency). Clear Console is view-only
// and never reaches this module.

import type { OperatorLogCategory, OperatorLogEntry, OperatorLogLevel } from "./operator-log-panel";

const LOG = "/api/manager/programming/production-log";
const CHUNK_BYTES = 4 * 1024 * 1024;

export type ProductionLogEvent = {
  seq: number;
  at: string;
  category: OperatorLogCategory;
  severity: "INFO" | "WARN" | "ERROR";
  message: string;
};

export type ProductionLogEvents = {
  events: ProductionLogEvent[];
  last_seq: number;
  next_after: number;
  next_before?: number | null;
  active_file: string | null;
  failure: string | null;
};

export type ProductionLogFileState = "ACTIVE" | "PROTECTED" | "CLOSED";
export type ProductionLogFile = {
  name: string;
  size: number;
  state: ProductionLogFileState;
  deletable: boolean;
  reason: string | null;
};

export class ProductionLogError extends Error {
  constructor(readonly status: number, readonly code: string | null, message: string) {
    super(message);
  }
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${LOG}/${path}`, {
    cache: "no-store",
    ...init,
    headers: { Accept: "application/json", ...(init?.body ? { "Content-Type": "application/json" } : {}) },
  });
  const payload = await response.json().catch(() => null) as
    | (T & { error?: { code?: string; message?: string } }) | null;
  if (!response.ok || payload == null) {
    throw new ProductionLogError(response.status, payload?.error?.code ?? null,
      payload?.error?.message ?? `Production log request failed with HTTP ${response.status}`);
  }
  return payload;
}

/** `alias`: the PPU this Console acts for, for the BFF capability check only. */
function acting(alias: string): string {
  return `ppu_alias=${encodeURIComponent(alias)}`;
}

export type ConsoleEvent = "TARGET_SELECTED" | "IC_SELECTED" | "SOURCE_SELECTED"
  | "IMAGE_SELECTED" | "OPERATIONS_SELECTED" | "SITES_SELECTED" | "PRODUCTION_SET"
  | "STATUS_LOST" | "STATUS_RESTORED" | "READ_SAVED" | "READ_SAVE_FAILED";

/** Browser observations only. The Manager assigns severity and timestamps.
 * Show an explicit local-only fallback on failure; do not blindly retry an
 * ambiguous append or persist rendered Job/Receipt projections. */
export function recordConsoleEvent(alias: string | null, mode: "EMode" | "PMode",
  event: ConsoleEvent, detail: string, notSaved: () => void): void {
  if (!alias) {
    notSaved();
    return;
  }
  void call<{ seq: number }>(`operator-events?${acting(alias)}`, {
    method: "POST",
    body: JSON.stringify({ mode, event, ppu_alias: alias,
      detail: Array.from(detail).map(char => {
        const code = char.charCodeAt(0);
        return code < 32 || code === 127 ? " " : char;
      }).slice(0, 400).join("") }),
  }).catch(notSaved);
}

export function getProductionLogEvents(after: number, limit = 500): Promise<ProductionLogEvents> {
  return call(`events?after=${after}&limit=${limit}`);
}

export function getProductionLogHistory(date: string, before = 0, limit = 500): Promise<ProductionLogEvents> {
  return call(`events?date=${encodeURIComponent(date)}&before=${before}&limit=${limit}`);
}

export async function listProductionLogFiles(): Promise<ProductionLogFile[]> {
  return (await call<{ files: ProductionLogFile[] }>("files")).files;
}

export async function startNewProductionLogFile(alias: string): Promise<string> {
  return (await call<{ file: string }>(`rotate?${acting(alias)}`, { method: "POST", body: "{}" })).file;
}

export async function deleteProductionLogFile(name: string, alias: string): Promise<void> {
  await call(`files/${encodeURIComponent(name)}?${acting(alias)}`, { method: "DELETE" });
}

/** The whole file, read in bounded chunks (the file may grow while read). */
export async function downloadProductionLogFile(name: string): Promise<Blob> {
  const parts: string[] = [];
  let offset = 0;
  for (;;) {
    const chunk = await call<{ data: string; next_offset: number; eof: boolean }>(
      `files/${encodeURIComponent(name)}?offset=${offset}&limit=${CHUNK_BYTES}`);
    parts.push(chunk.data);
    if (chunk.eof || chunk.next_offset <= offset) break;
    offset = chunk.next_offset;
  }
  return new Blob(parts, { type: "application/x-ndjson" });
}

const LEVEL: Record<ProductionLogEvent["severity"], OperatorLogLevel> = {
  INFO: "info", WARN: "warn", ERROR: "error",
};

/** Above any local Console sequence, so keys and ordering never collide. */
export const PRODUCTION_LOG_ID_BASE = 1_000_000_000;

export function productionLogEntry(event: ProductionLogEvent): OperatorLogEntry {
  const time = new Date(event.at).toLocaleTimeString("en-GB", { hour12: false });
  return {
    id: PRODUCTION_LOG_ID_BASE + event.seq,
    text: `${time}  [${event.category.padEnd(3, " ")}] ${event.message}`,
    level: LEVEL[event.severity] ?? "info",
    category: event.category,
  };
}
