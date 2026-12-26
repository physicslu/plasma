// UEL-01: the Controller's unified event log, as the EMode and PMode Console
// read it. Browser -> same-origin BFF -> Manager. The Manager formats every
// line once; the Console shows that same line (summary, then its JSON on
// demand) and never composes a production record of its own. Files are only
// read or rotated here: the user manages them on the Control Station (D10).
// Clear Console is view-only and never reaches this module.

import type { OperatorLogCategory, OperatorLogEntry, OperatorLogLevel } from "./operator-log-panel";

const LOG = "/api/manager/programming/production-log";
const CHUNK_BYTES = 4 * 1024 * 1024;

export type ProductionLogEvent = {
  seq: number;
  at: string;
  category: OperatorLogCategory;
  severity: "INFO" | "WARN" | "ERROR";
  event: string;
  /** The exact line of the log file (without its newline). */
  line: string;
  /** False until the line is fsynced: shown PENDING (CR06). */
  durable: boolean;
  /** History: read from the permanent record; the full JSON is gone (#1957). */
  permanent_only?: boolean;
};

export type ProductionLogEvents = {
  events: ProductionLogEvent[];
  epoch?: string;
  last_seq: number;
  durable_seq?: number;
  recovered_last_seq?: number;
  oldest_pending_age_s?: number | null;
  next_after: number;
  next_before?: number | null;
  active_file: string | null;
  failure: string | null;
};

export type ProductionLogFileState = "ACTIVE" | "HISTORY";
export type ProductionLogFile = {
  name: string;
  size: number;
  state: ProductionLogFileState;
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

export function getProductionLogEvents(after: number, limit = 500,
  epoch: string | null = null): Promise<ProductionLogEvents> {
  return call(`events?after=${after}&limit=${limit}${epoch ? `&epoch=${encodeURIComponent(epoch)}` : ""}`);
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

/** The whole file, read in bounded chunks (the file may grow while read). */
export async function downloadProductionLogFile(name: string): Promise<Blob> {
  const parts: string[] = [];
  let offset = 0;
  let source: string | null = null;
  for (;;) {
    const chunk = await call<{ data: string; next_offset: number; eof: boolean; file_id: string }>(
      `files/${encodeURIComponent(name)}?offset=${offset}&limit=${CHUNK_BYTES}`);
    // Never join parts of two different files.
    if (source !== null && chunk.file_id !== source) {
      throw new Error(`${name} changed during the download; download it again`);
    }
    source = chunk.file_id;
    parts.push(chunk.data);
    if (chunk.eof || chunk.next_offset <= offset) break;
    offset = chunk.next_offset;
  }
  return new Blob(parts, { type: "text/plain;charset=utf-8" });
}

const LEVEL: Record<ProductionLogEvent["severity"], OperatorLogLevel> = {
  INFO: "info", WARN: "warn", ERROR: "error",
};

/** Above any local Console sequence, so keys and ordering never collide. */
export const PRODUCTION_LOG_ID_BASE = 1_000_000_000;

/** The ASCII summary as the operator reads it: the Manager escapes non-ASCII as \uXXXX. */
const shownSummary = (head: string) =>
  head.replace(/\\u([0-9a-f]{4})/g, (_, code: string) => String.fromCharCode(parseInt(code, 16)));

/** The Manager's line, split once at its single TAB (D1); downloads keep the exact line. */
export function productionLogEntry(event: ProductionLogEvent): OperatorLogEntry {
  const tab = event.line.indexOf("\t");
  return {
    id: PRODUCTION_LOG_ID_BASE + event.seq,
    seq: event.seq,
    at: Date.parse(event.at),
    text: shownSummary(tab < 0 ? event.line : event.line.slice(0, tab)),
    detail: tab < 0 ? undefined : event.line.slice(tab + 1),
    line: event.line,
    permanentOnly: event.permanent_only,
    durability: event.durable ? undefined : "PENDING",
    level: LEVEL[event.severity] ?? "info",
    category: event.category,
  };
}
