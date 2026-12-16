"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { OperatorLogEntry } from "./operator-log-panel";
import { getProductionLogEvents, productionLogEntry } from "./production-log-api";

const POLL_MS = 2000;
const KEEP = 1000;

/**
 * The Manager's event-log lines for the Console (EMode and PMode alike).
 *
 * A line is identified by (epoch, seq): the Manager restarts with a new
 * epoch. A line not yet fsynced is shown PENDING until durable_seq passes it;
 * after a restart, a PENDING line beyond the recovered log end is LOST
 * (CR06). `clear` hides what is shown so far and nothing else: the Manager's
 * log files are untouched (Clear Console is never Delete File).
 */
export function useProductionLogEvents(): {
  entries: OperatorLogEntry[];
  available: boolean;
  failure: string | null;
  clear: () => void;
} {
  const [entries, setEntries] = useState<OperatorLogEntry[]>([]);
  const [available, setAvailable] = useState(true);
  const [failure, setFailure] = useState<string | null>(null);
  // Capture the Manager's high-water mark once per mounted Console. Never
  // advance to last_seq on subsequent pages: that would skip queued events.
  const after = useRef<number | null>(null);
  const epoch = useRef<string | null>(null);

  useEffect(() => {
    let stopped = false;
    let timer: number | undefined;
    const poll = async () => {
      try {
        const initializing = after.current === null;
        const page = await getProductionLogEvents(after.current ?? 0, initializing ? 1 : 500,
          epoch.current);
        if (stopped) return;
        setAvailable(true);
        setFailure(page.failure);
        if (initializing) {
          after.current = page.last_seq;
          epoch.current = page.epoch ?? null;
          timer = window.setTimeout(poll, 0);
          return;
        }
        const restarted = page.epoch !== undefined && page.epoch !== epoch.current;
        const recovered = page.recovered_last_seq ?? 0;
        const durable = page.durable_seq ?? page.last_seq;
        epoch.current = page.epoch ?? epoch.current;
        after.current = page.next_after;
        const added = page.events.map(productionLogEntry);
        setEntries(current => {
          const shown = current.map(entry => {
            if (entry.durability !== "PENDING" || entry.seq === undefined) return entry;
            if (restarted) {
              // The earlier Manager's line: LOST unless the restart recovered it.
              return entry.seq > recovered ? { ...entry, durability: "LOST" as const }
                : { ...entry, durability: undefined };
            }
            return entry.seq <= durable ? { ...entry, durability: undefined } : entry;
          });
          return [...shown, ...added].slice(-KEEP);
        });
        timer = window.setTimeout(poll, page.events.length >= 500 ? 0 : POLL_MS);
      } catch {
        if (stopped) return;
        setAvailable(false);
        timer = window.setTimeout(poll, POLL_MS * 5);
      }
    };
    timer = window.setTimeout(poll, 0);
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, []);

  const clear = useCallback(() => setEntries([]), []);
  return { entries, available, failure, clear };
}
