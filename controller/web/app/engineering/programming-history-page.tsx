"use client";

import { useState } from "react";
import { useI18n } from "../i18n";
import { safeOffLabel, type CycleHistoryRecord } from "../programming/batch-statistics";
import { getControllerProgrammingHistory } from "./bundle-programming-api";
import { errorText } from "./programming-profile-editor";
import "./programming-profile-editor.css";

const PAGE = 100;

/** What was programmed, as the Manager recorded it. Read-only; the files are not kept here. */
export default function ProgrammingHistoryPage() {
  const { locale } = useI18n();
  const zh = locale === "zh-TW";
  // The Manager files its history by UTC day.
  const [day, setDay] = useState(() => new Date().toISOString().slice(0, 10));
  const [page, setPage] = useState<{ day: string; records: CycleHistoryRecord[]; next: number; total: number } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function load(offset: number) {
    setBusy(true);
    setError(null);
    try {
      const answer = await getControllerProgrammingHistory(day, offset, PAGE);
      setPage(current => ({ day, next: answer.next_offset, total: answer.total,
        records: [...(offset && current ? current.records : []), ...answer.records] }));
    } catch (reason) {
      setPage(null);
      setError(errorText(reason));
    } finally {
      setBusy(false);
    }
  }

  const shown = page?.records.filter(record => record.outcome) ?? [];
  return (
    <section className="programmingHistoryPage" aria-label="Programming History">
      <h2>{zh ? "燒錄歷史" : "Programming History"}</h2>
      <div className="programmingProjectFiles">
        <label>{zh ? "日期（UTC）" : "Day (UTC)"} <input type="date" aria-label="History day" value={day}
          onChange={event => { setDay(event.target.value); setPage(null); }} /></label>
        <button type="button" disabled={!day || busy} onClick={() => void load(0)}>{zh ? "載入" : "Load"}</button>
        {error && <small className="programmingProfileError" role="alert">{error}</small>}
      </div>
      {page && <>
        <table aria-label="Programming records">
          <thead><tr>{(zh ? ["時間（UTC）", "PPU / Site", "結果", "來源", "資格", "SAFE_OFF", "Batch"]
            : ["Time (UTC)", "PPU / Site", "Result", "Source", "Qualification", "SAFE_OFF", "Batch"])
            .map(title => <th key={title}>{title}</th>)}</tr></thead>
          <tbody>
            {shown.map(record => (
              <tr key={record.seq}>
                <td>{(record.settled_at ?? record.finished_at ?? "—").slice(0, 19).replace("T", " ")}</td>
                <td>{record.ppu_alias} / {record.site_id}{record.cycle_index ? ` · Cycle ${record.cycle_index}` : ""}</td>
                <td><b data-history-result={record.outcome}>{record.outcome}</b>{record.reason ? ` · ${record.reason}` : ""}</td>
                <td>{record.project ? `Project · ${record.project.filename ?? record.project.project_id.slice(0, 12)}`
                  : record.quick_programming ? "Quick Programming" : zh ? "單次燒錄" : "Single Batch"}</td>
                <td>{record.project?.qualification ?? record.quick_programming?.qualification ?? record.customer_route?.qualification ?? "—"}</td>
                <td>{record.receipt ? safeOffLabel(record.receipt.safe_off_state, record.receipt.safe_off) : "—"}</td>
                <td title={record.batch_id}>{record.batch_id?.slice(0, 12) ?? "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
        <p role="status">{shown.length ? `${page.next} / ${page.total}` : zh ? "這一天沒有紀錄。" : "No records on this day."}</p>
        {page.next < page.total && <button type="button" disabled={busy} onClick={() => void load(page.next)}>{zh ? "載入更多" : "Load more"}</button>}
      </>}
    </section>
  );
}
