"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { acknowledgeProgrammingRun, getUnknownRun, getUnknownRuns, type UnknownRun } from "../engineering/bundle-programming-api";
import { useI18n } from "../i18n";
import { managerEventRevision, waitForManagerEvents } from "../manager-events";

const REFRESH_MS = 10_000;

/**
 * Every Site blocked by an UNKNOWN result, whoever started its Batch (#1857).
 *
 * The PPU's record is shown for the operator's decision only: the result stays
 * OUTCOME_UNKNOWN, and one button releases exactly one Site.
 */
export function UnknownRuns({ mockOnly, onAllAcknowledged }: { mockOnly: boolean; onAllAcknowledged: () => void }) {
  const { t } = useI18n();
  const [runs, setRuns] = useState<UnknownRun[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const asked = useRef(new Set<string>());

  const load = useCallback(async (signal?: AbortSignal) => {
    const listed = (await getUnknownRuns()).filter(run => (run.ppu_class === "mock") === mockOnly);
    if (signal?.aborted) return listed;
    setRuns(current => listed.map(run => ({
      ...run, ppu_record: run.ppu_record ?? current.find(old => old.run_id === run.run_id)?.ppu_record ?? null })));
    return listed;
  }, [mockOnly]);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    void (async () => {
      while (!signal.aborted) {
        const observed = managerEventRevision();
        try {
          const unread = new Set<string>();
          for (const run of await load(signal)) {
            // Once for each Run while this page is open; a PPU that did not answer is not asked for its other Sites.
            if (signal.aborted || run.ppu_record?.state === "RECORDED" || asked.current.has(run.run_id)
                || unread.has(run.ppu_alias)) continue;
            asked.current.add(run.run_id);
            const read = await getUnknownRun(run.run_id).catch(() => null);
            if (signal.aborted || !read) continue;
            if (read.ppu_record?.state === "NOT_READ") unread.add(run.ppu_alias);
            setRuns(current => current.map(row => row.run_id === read.run_id ? { ...row, ppu_record: read.ppu_record } : row));
          }
        } catch { /* The page itself reports an unreachable Manager. */ }
        await waitForManagerEvents(["batch"], observed, REFRESH_MS, signal);
      }
    })();
    return () => controller.abort();
  }, [load]);

  async function acknowledge(run: UnknownRun) {
    setBusy(run.run_id);
    setFailed(null);
    try {
      await acknowledgeProgrammingRun(run.ppu_alias, run.run_id);
      if ((await load()).length === 0) onAllAcknowledged();
    } catch (reason) {
      setFailed(reason instanceof Error ? reason.message : "request failed");
    } finally {
      setBusy(null);
    }
  }

  function record(run: UnknownRun): string {
    const found = run.ppu_record;
    if (!found || found.state === "NOT_READ") return t("programming.unknownNotRead");
    if (found.state !== "RECORDED") return t("programming.unknownNoProof");
    return t("programming.unknownRecorded", {
      result: found.job_state ?? "?",
      safety: t(found.safe_off_state === "VERIFIED" ? "programming.unknownSafeOff"
        : found.safe_off_state === "NOT_TOUCHED" ? "programming.unknownNotTouched" : "programming.unknownNotSafe"),
    });
  }

  if (!runs.length) return null;
  return (
    <section className="factoryConsoleNotice unknownRuns" role="region" aria-label={t("programming.unknownTitle")} data-testid="unknown-runs">
      <b>{t("programming.unknownTitle")} · {runs.length}</b>
      <span>{t("programming.unknownHelp")}</span>
      <ul>
        {runs.map(run => (
          <li key={run.run_id} data-unknown-run={run.run_id}>
            <span>
              <strong>{run.ppu_alias} · SITE{run.site_id}</strong> · {run.job_id ?? "-"} · {run.reason} · {new Date(run.updated_at).toLocaleString()}
              <br />{record(run)}
            </span>
            <button type="button" className="ppuSiteButton" disabled={busy !== null}
              aria-label={`${t("programming.unknownAcknowledge")} ${run.ppu_alias} SITE${run.site_id}`}
              onClick={() => void acknowledge(run)}>{t("programming.unknownAcknowledge")}</button>
          </li>
        ))}
      </ul>
      {failed && <span role="alert">{t("programming.unknownFailed")} {failed}</span>}
    </section>
  );
}
