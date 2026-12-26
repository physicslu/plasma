"use client";

import { useRef, useState, type ReactNode } from "react";
import { useI18n } from "../i18n";
import { getProductionLogHistory, productionLogEntry } from "./production-log-api";
import { OperatorPanelHeader } from "./operator-panel";
import "./operator-log-panel.css";

export type OperatorLogCategory = "USR" | "NET" | "PPU" | "DAT" | "BAT" | "SYS";
export type OperatorLogLevel = "info" | "warn" | "error";

export type OperatorLogEntry = {
  id: number;
  text: string;
  level: OperatorLogLevel;
  category: OperatorLogCategory;
  /** Epoch ms the line was made: merged Console and Controller lines sort on it. */
  at?: number;
  /** Controller lines only: their sequence, JSON part and exact file line. */
  seq?: number;
  detail?: string;
  line?: string;
  /** PENDING: not fsynced yet; LOST: not in the log after a restart (CR06). */
  durability?: "PENDING" | "LOST";
  /** History: only the permanent record is left; the full JSON is gone. */
  permanentOnly?: boolean;
};

export const OPERATOR_LOG_CATEGORIES: OperatorLogCategory[] = [
  "USR",
  "NET",
  "PPU",
  "DAT",
  "BAT",
  "SYS",
];

export function operatorLogCategoryLabel(category: OperatorLogCategory): string {
  return category.padEnd(3, " ");
}

function logDownloadTimestamp(date: Date): string {
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}-${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}`;
}

export function OperatorLogPanel({
  entries,
  number,
  title,
  clearLabel,
  onClear,
  downloadFilenamePrefix,
  filterAriaLabel,
  filterItemAriaLabelPrefix,
  logAriaLabel,
  emptyText = "No log entries for selected filters.",
  className = "",
  children,
}: {
  entries: OperatorLogEntry[];
  number?: number;
  title: string;
  clearLabel: string;
  onClear: () => void;
  downloadFilenamePrefix: string;
  filterAriaLabel: string;
  filterItemAriaLabelPrefix: string;
  logAriaLabel: string;
  emptyText?: string;
  className?: string;
  /** Below the log body: the Controller's log files (PERF-04-01). */
  children?: ReactNode;
}) {
  const [visibleCategories, setVisibleCategories] = useState<OperatorLogCategory[]>(OPERATOR_LOG_CATEGORIES);
  const { locale } = useI18n();
  const zh = locale === "zh-TW";
  const [history, setHistory] = useState(false);
  const [day, setDay] = useState(() => new Date().toISOString().slice(0, 10));
  const [historyEntries, setHistoryEntries] = useState<OperatorLogEntry[]>([]);
  const [loadedDay, setLoadedDay] = useState<string | null>(null);
  const [before, setBefore] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const requestVersion = useRef(0);
  const displayed = history ? historyEntries : entries;
  const visibleLogs = displayed.filter(log => visibleCategories.includes(log.category));

  function changeView(next: boolean) {
    ++requestVersion.current;
    setHistory(next);
    setBusy(false);
    setFailure(null);
  }
  async function loadHistory(date = day, cursor = 0) {
    if (!date) return;
    const version = ++requestVersion.current;
    setBusy(true);
    setFailure(null);
    try {
      const page = await getProductionLogHistory(date, cursor);
      if (version !== requestVersion.current) return;
      setHistoryEntries(page.events.map(productionLogEntry).reverse());
      setLoadedDay(date);
      setBefore(page.next_before ?? null);
    } catch {
      if (version !== requestVersion.current) return;
      setHistoryEntries([]);
      setLoadedDay(null);
      setBefore(null);
      setFailure(zh ? "歷史紀錄無法讀取" : "Controller production history is unavailable");
    } finally {
      if (version === requestVersion.current) setBusy(false);
    }
  }
  const allVisible = visibleCategories.length === OPERATOR_LOG_CATEGORIES.length;

  function toggleCategory(category: OperatorLogCategory) {
    setVisibleCategories(current => current.includes(category)
      ? current.filter(item => item !== category)
      : OPERATOR_LOG_CATEGORIES.filter(item => current.includes(item) || item === category));
  }

  function downloadLog() {
    if (!displayed.length) return;
    // Controller lines are downloaded exactly as the log file holds them.
    const content = `${displayed.map(entry => entry.line ?? entry.text).join("\n")}\n`;
    const blob = new Blob([content], { type: "text/plain;charset=utf-8" });
    const url = window.URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = `${downloadFilenamePrefix}-${logDownloadTimestamp(new Date())}.log`;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    window.setTimeout(() => window.URL.revokeObjectURL(url), 0);
  }

  const actions = (
    <div className="operatorLogActions">
      <button type="button" aria-pressed={!history} onClick={() => changeView(false)}>{zh ? "即時" : "Live"}</button>
      <button type="button" aria-pressed={history} onClick={() => changeView(true)}>{zh ? "歷史" : "History"}</button>
      <button type="button" onClick={downloadLog} disabled={!displayed.length}>Download .log</button>
      <button type="button" onClick={() => history ? setHistoryEntries([]) : onClear()}>{clearLabel}</button>
    </div>
  );

  return (
    <section className={`logCard operatorLogCard ${className}`.trim()}>
      <OperatorPanelHeader number={number} title={title} actions={actions} />
      {history && <div className="operatorLogHistory" role="group" aria-label="Controller history (UTC)">
        <label>{zh ? "日期 (UTC)" : "Date (UTC)"} <input type="date" value={day} onChange={event => setDay(event.target.value)} /></label>
        <button type="button" disabled={!day || busy} onClick={() => void loadHistory()}>{zh ? "載入歷史" : "Load history"}</button>
        {loadedDay && <>
          <span>{loadedDay} UTC</span>
          <button type="button" disabled={before === null || busy} onClick={() => { if (before !== null) void loadHistory(loadedDay, before); }}>{zh ? "載入更多歷史" : "Load More History"}</button>
        </>}
        {failure && <span role="alert">{failure}</span>}
        {busy && <span role="status">{zh ? "載入中…" : "Loading…"}</span>}
      </div>}
      <div className="operatorLogFilters" role="group" aria-label={filterAriaLabel}>
        <button
          type="button"
          className={allVisible ? "active" : ""}
          aria-pressed={allVisible}
          onClick={() => setVisibleCategories(OPERATOR_LOG_CATEGORIES)}
        >
          ALL
        </button>
        {OPERATOR_LOG_CATEGORIES.map(category => (
          <label key={category} className={visibleCategories.includes(category) ? "active" : ""}>
            <input
              type="checkbox"
              aria-label={`${filterItemAriaLabelPrefix} ${category}`}
              checked={visibleCategories.includes(category)}
              onChange={() => toggleCategory(category)}
            />
            <span>{operatorLogCategoryLabel(category)}</span>
          </label>
        ))}
      </div>
      <pre aria-label={logAriaLabel}>
        {visibleLogs.length
          ? visibleLogs.map(log => (
            <span
              key={`${log.category}-${log.id}`}
              data-level={log.level}
              data-category={log.category}
              data-durability={log.durability}
            >
              {log.durability ? `[${log.durability}] ` : ""}{log.text}
              {log.detail ? <details>
                <summary>JSON</summary>
                {log.permanentOnly ? <em>{zh ? "其餘詳細資料為暫存，未永久保存。" : "Other detail was temporary and is not kept."} </em> : null}
                {log.detail}
              </details> : null}
            </span>
          ))
          : history && !loadedDay ? (zh ? "選擇日期以讀取歷史紀錄。" : "Select a date to load history.") : emptyText}
      </pre>
      {children}
    </section>
  );
}
