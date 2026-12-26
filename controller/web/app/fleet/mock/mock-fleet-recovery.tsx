"use client";

import { useState } from "react";
import { acknowledgeProgrammingRun } from "../../engineering/bundle-programming-api";
import { BootstrapApiError, recoverMockPpuReservation } from "../../engineering/ppu-bootstrap-api";
import { useI18n } from "../../i18n";
import { SettingsActions, SettingsMessage } from "../../operator-ui/settings-ui";

type LockedPpu = {
  ppu_alias: string; operation_state: string | null; reason: string | null; recovery_id: string | null; batch_id: string | null;
};
type UnknownRun = { run_id: string; ppu_alias: string; site_id: number; job_id: string | null; batch_id: string | null };
/** ``unknown_runs`` is null when the Manager could not read them. */
export type MockRecovery = { ppus: LockedPpu[]; unknown_runs: UnknownRun[] | null };

const copy = {
  "zh-TW": {
    locked: "步驟 1：解鎖 Mock PPU",
    lockedWhy: "上次的工作被中斷，或 PPU 的紀錄無法讀取，因此這些 PPU 已鎖住，不接受新工作。系統不會自動解鎖，也不會重新燒錄。",
    lockedConfirm: "我已看過上列原因，知道中斷的 Batch 沒有完成，要解鎖這些 PPU。",
    unlock: "解鎖", noUnlock: "無法從此頁解鎖", batch: "中斷的 Batch",
    unknown: "步驟 2：確認未知結果",
    unknownWhy: "以下工作的結果不明。確認前，相關 PPU 會擋下新的 Batch。確認後仍是 OUTCOME UNKNOWN，不會變成 PASS，也不會重送。",
    unknownConfirm: "我已看過上列結果，確認它們的狀態不明。",
    acknowledge: "確認", unreadable: "無法讀取未知結果，請稍後再試。", working: "處理中…",
    failed: "以下項目沒有完成。請看重新讀取後的狀態，不會自動重試：",
    codes: {
      RESERVATION_RECOVERY_REFUSED: "PPU 拒絕解鎖：狀態已改變，或仍有工作執行中。",
      RESERVATION_RECOVERY_UNCONFIRMED: "沒有收到 PPU 的確認，可能已解鎖。",
      RESERVATION_RECOVERY_MOCK_ONLY: "只有 Mock PPU 可以從此頁解鎖。",
      CONTROLLER_OPERATION_UNCLASSIFIED: "這個 Mock 的版本較舊，不支援從頁面解鎖。",
    } as Record<string, string>,
  },
  "en-US": {
    locked: "Step 1: Unlock the Mock PPUs",
    lockedWhy: "The last work was interrupted, or a PPU record could not be read, so these PPUs are locked and accept no new work. Nothing unlocks by itself and nothing is programmed again.",
    lockedConfirm: "I have seen the reasons above, know that an interrupted Batch did not finish, and want to unlock these PPUs.",
    unlock: "Unlock", noUnlock: "cannot be unlocked here", batch: "Interrupted Batch",
    unknown: "Step 2: Confirm the unknown results",
    unknownWhy: "The result of these Runs is not known. Until they are confirmed, their PPUs block new Batches. They stay OUTCOME UNKNOWN: they never become PASS and are not sent again.",
    unknownConfirm: "I have seen the Runs listed above and confirm that their result is unknown.",
    acknowledge: "Confirm", unreadable: "The unknown results could not be read. Try again shortly.", working: "Working…",
    failed: "These were not completed. Check the state that is read again; nothing is retried:",
    codes: {
      RESERVATION_RECOVERY_REFUSED: "The PPU refused: its state has changed, or work is still active.",
      RESERVATION_RECOVERY_UNCONFIRMED: "The PPU did not confirm; it may be unlocked.",
      RESERVATION_RECOVERY_MOCK_ONLY: "Only a Mock PPU can be unlocked here.",
      CONTROLLER_OPERATION_UNCLASSIFIED: "This Mock is an older version and cannot be unlocked here.",
    } as Record<string, string>,
  },
} as const;

/** One explicit confirmation for exactly the items shown; a changed list needs a new one. */
function Step({ id, title, why, confirm, action, items, keys, send }: {
  id: string; title: string; why: string; confirm: string; action: string;
  items: Array<{ key: string; label: string }>; keys: string[]; send: (key: string) => Promise<unknown>;
}) {
  const text = copy[useI18n().locale];
  const [confirmed, setConfirmed] = useState("");
  const [busy, setBusy] = useState(false);
  const [failures, setFailures] = useState<string[]>([]);
  const shown = keys.join(" ");
  const ready = keys.length > 0 && confirmed === shown;

  async function run() {
    setBusy(true);
    setFailures([]);
    const failed: string[] = [];
    // One request per item, sent once. A failure never stops or repeats another.
    for (const key of keys) {
      try {
        await send(key);
      } catch (reason) {
        const code = reason instanceof BootstrapApiError ? reason.code : null;
        const label = items.find(item => item.key === key)?.label ?? key;
        failed.push(`${label}: ${(code && text.codes[code]) || (reason instanceof Error ? reason.message : String(reason))}`);
      }
    }
    setFailures(failed);
    setConfirmed("");
    setBusy(false);
  }

  if (!items.length && !failures.length) return null;
  return (
    <section aria-label={title} data-mock-recovery-step={id}>
      <h3><strong>{title} ({items.length})</strong></h3>
      {items.length > 0 && <>
        <p>{why}</p>
        <ul style={{ maxHeight: 220, overflowY: "auto", overflowWrap: "anywhere", border: "1px solid currentColor", borderRadius: 4, padding: 8 }}>
          {items.map(item => <li key={item.key}>{item.label}</li>)}
        </ul>
        {keys.length > 0 && <>
          <label>
            <input type="checkbox" checked={ready} disabled={busy}
              onChange={event => setConfirmed(event.target.checked ? shown : "")} /> {confirm}
          </label>
          <SettingsActions>
            <button type="button" data-variant="primary" disabled={busy || !ready} onClick={() => void run()}>
              {busy ? text.working : `${action} (${keys.length})`}
            </button>
          </SettingsActions>
        </>}
      </>}
      {failures.length > 0 && <SettingsMessage tone="error" role="alert">{text.failed} {failures.join(" ")}</SettingsMessage>}
    </section>
  );
}

export default function MockFleetRecovery({ recovery }: { recovery: MockRecovery }) {
  const text = copy[useI18n().locale];
  const { ppus } = recovery;
  const runs = recovery.unknown_runs && [...recovery.unknown_runs].sort((a, b) =>
    a.ppu_alias.localeCompare(b.ppu_alias) || a.site_id - b.site_id);
  const key = (ppu: LockedPpu) => `${ppu.ppu_alias}/${ppu.recovery_id ?? ""}`;
  return <>
    <Step id="unlock" title={text.locked} why={text.lockedWhy} confirm={text.lockedConfirm} action={text.unlock}
      items={ppus.map(ppu => ({
        key: key(ppu),
        label: `${ppu.ppu_alias} · ${ppu.reason ?? ppu.operation_state}`
          + (ppu.batch_id ? ` · ${text.batch} ${ppu.batch_id}` : "") + (ppu.recovery_id ? "" : ` · ${text.noUnlock}`),
      }))}
      keys={ppus.filter(ppu => ppu.recovery_id).map(key)}
      send={item => recoverMockPpuReservation(...item.split("/") as [string, string])} />
    <Step id="acknowledge" title={text.unknown} why={text.unknownWhy} confirm={text.unknownConfirm} action={text.acknowledge}
      items={(runs ?? []).map(run => ({
        key: `${run.ppu_alias}/${run.run_id}`,
        label: `${run.ppu_alias} · SITE ${run.site_id} · ${run.job_id ?? `Run ${run.run_id}`}`,
      }))}
      keys={(runs ?? []).map(run => `${run.ppu_alias}/${run.run_id}`)}
      send={item => acknowledgeProgrammingRun(...item.split("/") as [string, string])} />
    {runs === null && <SettingsMessage tone="error" role="alert">{text.unreadable}</SettingsMessage>}
  </>;
}
