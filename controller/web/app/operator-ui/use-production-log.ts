"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { OperatorLogEntry } from "./operator-log-panel";
import { getProductionLogEvents, productionLogEntry } from "./production-log-api";

const POLL_MS = 2000;
const KEEP = 1000;

/**
 * The Manager's production-log events for the Console (EMode and PMode alike).
 *
 * `clear` hides what is shown so far and nothing else: the Manager's log files
 * are untouched (Clear Console is never Delete File).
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
  const after = useRef(0);

  useEffect(() => {
    let stopped = false;
    let timer: number | undefined;
    const poll = async () => {
      try {
        const page = await getProductionLogEvents(after.current);
        if (stopped) return;
        after.current = page.next_after;
        setAvailable(true);
        setFailure(page.failure);
        if (page.events.length) {
          const added = page.events.map(productionLogEntry);
          setEntries(current => [...current, ...added].slice(-KEEP));
        }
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
