"use client";

import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { disableManagerEvents, enableManagerEvents, getManagerEventsStatus, subscribeManagerEventsStatus } from "../manager-events";
import {
  getGatewaySettings,
  updateGatewaySettings,
  type GatewaySettings,
} from "../gateway-settings-api";
import { useI18n } from "../i18n";
import {
  SettingsActions,
  SettingsCard,
  SettingsField,
  SettingsGrid,
  SettingsGuide,
  SettingsMessage,
  SettingsPage,
} from "../operator-ui/settings-ui";
import { useWorkspaceSession } from "../workspace-session";

const pageCopy = {
  "zh-TW": {
    eyebrow: "PLASMA GATEWAY COMMUNICATION CONFIGURATION",
    title: "Plasma Gateway 設定",
    subtitle: "設定 Plasma Gateway 與 PPU 執行端之間的通訊逾時及重試規則；PMode 與 EMode 共用。",
  },
  "en-US": {
    eyebrow: "PLASMA GATEWAY COMMUNICATION CONFIGURATION",
    title: "Plasma Gateway Settings",
    subtitle: "Configure the shared Plasma Gateway-to-PPU communication timeout and retry policy for PMode and EMode.",
  },
} as const;

const guideCopy = {
  "zh-TW": {
    eyebrow: "OPERATOR GUIDE",
    overviewTitle: "Plasma Gateway 設定說明",
    overviewBody: "這組設定控制 Plasma Gateway 與 PPU 執行端之間的共用通訊政策，PMode 與 EMode 使用同一份 server-owned 設定。",
    timeoutTitle: "Request Timeout",
    timeoutBody: "單次 PPU request 最長等待時間。範圍 1–120 秒，預設 10 秒。",
    retryTitle: "Retry Count",
    retryBody: "暫時性通訊錯誤的追加重試次數。範圍 0–10 次，預設 3 次；等待間隔為 1、2、4 秒，之後維持 4 秒。",
    freezeTitle: "Batch Policy Freeze",
    freezeBody: "Batch START 時會凍結當下的 Plasma Gateway policy revision；之後修改只影響下一個 Batch。",
    safetyTitle: "避免重複 Job",
    safetyBody: "Job submission 結果不確定時不會直接重送；取得 Job ID 後的 status observation 才使用通訊 retry。",
    testTitle: "測試方法",
    testIntro: "建議先驗證設定保存，再於受控測試環境驗證 timeout / retry 與單一 PPU 隔離。",
    testSteps: [
      "先設定 Request Timeout = 10 sec、Retry Count = 3，按 Apply Settings，確認 REV 增加。",
      "重新整理頁面，確認 10 sec / 3 retries 仍保留，證明設定由 Plasma Gateway 保存。",
      "在測試環境讓單一 PPU/provider 的 status request 延遲超過 timeout，或暫時中斷該 PPU；使用至少兩個 PPU 啟動 Batch。",
      "確認通訊 retry 依 1、2、4 秒 backoff 執行；retry 用盡後只隔離失敗 PPU，健康 PPU 繼續執行。",
      "檢查 Live Site Status、Batch error 與 Engineering Job Log；通訊基礎設施異常應呈現 ERROR/STOPPED，而不是冒充 IC FAIL。",
    ],
    caution: "注意：Mock 的 E/P/V/R Error Rate 是操作失敗注入，不是 Plasma Gateway 斷線模擬，不能取代上述通訊 fault test。",
  },
  "en-US": {
    eyebrow: "OPERATOR GUIDE",
    overviewTitle: "Plasma Gateway Settings Guide",
    overviewBody: "These settings control the shared server-owned communication policy between the Plasma Gateway and PPU execution endpoint. PMode and EMode use the same policy.",
    timeoutTitle: "Request Timeout",
    timeoutBody: "Maximum wait for one PPU request. Range: 1–120 seconds. Default: 10 seconds.",
    retryTitle: "Retry Count",
    retryBody: "Additional retries for transient communication errors. Range: 0–10. Default: 3. Backoff is 1, 2, then 4 seconds and remains at 4 seconds afterward.",
    freezeTitle: "Batch Policy Freeze",
    freezeBody: "A Batch freezes the current Plasma Gateway policy revision at START. Later edits apply only to the next Batch.",
    safetyTitle: "Avoid duplicate Jobs",
    safetyBody: "An uncertain Job submission is not blindly resent. Communication retry is used for status observation after a Job ID is known.",
    testTitle: "Test Method",
    testIntro: "First verify persistence, then validate timeout, retry, and single-PPU isolation in a controlled test environment.",
    testSteps: [
      "Set Request Timeout to 10 sec and Retry Count to 3, apply the settings, and confirm REV increments.",
      "Reload the page and confirm 10 sec / 3 retries remain, proving the Plasma Gateway persisted the settings.",
      "In a test environment, delay one PPU/provider status request beyond the timeout or temporarily disconnect that PPU; start a Batch spanning at least two PPUs.",
      "Confirm retry follows the 1, 2, 4 second backoff; after exhaustion, only the failed PPU is isolated while healthy PPUs continue.",
      "Inspect Live Site Status, the Batch error, and Engineering Job Log. Infrastructure communication failures should be ERROR/STOPPED rather than IC FAIL.",
    ],
    caution: "Note: Mock E/P/V/R Error Rate injects operation failures, not Plasma Gateway disconnects, so it cannot replace this communication fault test.",
  },
} as const;

export default function GatewaySettingsPanel() {
  const { locale } = useI18n();
  const text = pageCopy[locale];
  const guide = guideCopy[locale];
  const { apiBase, hydrated } = useWorkspaceSession();
  const [applied, setApplied] = useState<GatewaySettings | null>(null);
  const [timeoutSeconds, setTimeoutSeconds] = useState("10");
  const [retryCount, setRetryCount] = useState("3");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const sseStatus = useSyncExternalStore(subscribeManagerEventsStatus, getManagerEventsStatus, () => "polling" as const);
  const sseInput = useRef<HTMLInputElement>(null);
  const [sseBusy, setSseBusy] = useState(false);
  const [sseError, setSseError] = useState(false);

  async function enableSse() {
    const token = sseInput.current?.value.trim() ?? "";
    if (sseInput.current) sseInput.current.value = "";
    setSseBusy(true);
    setSseError(false);
    try { await enableManagerEvents(token); }
    catch { setSseError(true); }
    finally { setSseBusy(false); }
  }

  useEffect(() => {
    if (!hydrated) return;
    let cancelled = false;
    void getGatewaySettings(apiBase)
      .then(settings => {
        if (cancelled) return;
        setApplied(settings);
        setTimeoutSeconds(String(settings.ppu_request_timeout_ms / 1000));
        setRetryCount(String(settings.ppu_retry_count));
        setError(null);
      })
      .catch(loadError => {
        if (!cancelled) setError(loadError instanceof Error ? loadError.message : "Plasma Gateway settings unavailable");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => { cancelled = true; };
  }, [apiBase, hydrated]);

  const parsedTimeout = Number(timeoutSeconds);
  const parsedRetries = Number(retryCount);
  const valid = Number.isInteger(parsedTimeout) && parsedTimeout >= 1 && parsedTimeout <= 120
    && Number.isInteger(parsedRetries) && parsedRetries >= 0 && parsedRetries <= 10;
  const changed = Boolean(applied && (
    parsedTimeout * 1000 !== applied.ppu_request_timeout_ms
    || parsedRetries !== applied.ppu_retry_count
  ));

  async function apply() {
    if (!valid || !changed || saving) return;
    setSaving(true);
    setSaved(false);
    try {
      const next = await updateGatewaySettings(apiBase, {
        ppu_request_timeout_ms: parsedTimeout * 1000,
        ppu_retry_count: parsedRetries,
      });
      setApplied(next);
      setTimeoutSeconds(String(next.ppu_request_timeout_ms / 1000));
      setRetryCount(String(next.ppu_retry_count));
      setError(null);
      setSaved(true);
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : "Plasma Gateway settings update failed");
    } finally {
      setSaving(false);
    }
  }

  return (
    <SettingsPage
      className="engineeringGatewaySettings"
      ariaLabel="Plasma Gateway Settings"
      eyebrow={text.eyebrow}
      title={text.title}
      subtitle={text.subtitle}
      revision={applied?.revision}
    >
      <SettingsCard ariaLabel="Plasma Gateway Communication Settings">
        <SettingsGrid columns={3}>
          <SettingsField label="Request Timeout" hint="1–120 seconds" unit="sec">
            <input
              aria-label="PPU Request Timeout seconds"
              type="number"
              min="1"
              max="120"
              value={timeoutSeconds}
              disabled={loading || saving}
              onChange={event => { setSaved(false); setTimeoutSeconds(event.target.value); }}
            />
          </SettingsField>
          <SettingsField label="Retry Count" hint="0–10 retries" unit="times">
            <input
              aria-label="PPU Retry Count"
              type="number"
              min="0"
              max="10"
              value={retryCount}
              disabled={loading || saving}
              onChange={event => { setSaved(false); setRetryCount(event.target.value); }}
            />
          </SettingsField>
        </SettingsGrid>

        <p className="settingsHint">{locale === "zh-TW"
          ? "重試間隔依序為 1、2、4 秒，後續維持 4 秒。執行中的 Batch 保留開始時的設定；修改只影響下一個 Batch。"
          : "Retry backoff is 1, 2, then 4 seconds. Running Batches retain their frozen settings; changes apply to the next Batch."}</p>

        {error && <SettingsMessage tone="error" role="alert">{error}</SettingsMessage>}
        {saved && <SettingsMessage tone="success" role="status">{locale === "zh-TW" ? "Plasma Gateway 設定已儲存。" : "Plasma Gateway settings saved."}</SettingsMessage>}

        <SettingsActions>
          <button data-variant="primary" type="button" disabled={!valid || !changed || loading || saving} onClick={() => void apply()}>
            {saving ? "Saving..." : "Apply Settings"}
          </button>
        </SettingsActions>
      </SettingsCard>

      <SettingsCard ariaLabel="Controller Live Updates" title="Controller Live Updates"
        description={locale === "zh-TW" ? "SSE 僅通知狀態更新，不授予燒錄權限。未連線時使用原有唯讀輪詢。" : "SSE carries read-only invalidations. REST observation remains available when disconnected."}>
        <SettingsGrid columns={2}>
          <SettingsField label="SSE Read Token">
            <input ref={sseInput} type="password" autoComplete="off" aria-label="SSE Read Token"
              maxLength={128} disabled={sseBusy} />
          </SettingsField>
          <SettingsField label="Observation">
            <span role="status" data-testid="controller-sse-status">{sseStatus === "live" ? "SSE LIVE" : sseStatus === "connecting" ? "SSE CONNECTING" : "REST POLLING"}</span>
          </SettingsField>
        </SettingsGrid>
        {sseError && <SettingsMessage tone="error" role="alert">{locale === "zh-TW" ? "SSE 認證失敗或尚未設定，維持 REST 輪詢。" : "SSE admission unavailable or denied; REST polling remains active."}</SettingsMessage>}
        <SettingsActions>
          <button data-variant="primary" type="button" disabled={sseBusy} onClick={() => void enableSse()}>Enable SSE</button>
          <button type="button" disabled={sseBusy} onClick={() => { disableManagerEvents(); setSseError(false); }}>Use REST polling</button>
        </SettingsActions>
        <p className="settingsHint">{locale === "zh-TW" ? "憑證只保留在目前分頁記憶體用於續期；重新載入可沿用尚未過期的 HttpOnly Cookie。此設定與 PPU 通訊政策無關。" : "The credential is held only in tab memory for renewal. Reload may reuse the unexpired HttpOnly cookie. This does not change PPU communication policy."}</p>
      </SettingsCard>

      <SettingsGuide
        ariaLabel="Plasma Gateway Settings Guide"
        eyebrow={guide.eyebrow}
        title={guide.overviewTitle}
        intro={guide.overviewBody}
        items={[
          { term: guide.timeoutTitle, description: guide.timeoutBody },
          { term: guide.retryTitle, description: guide.retryBody },
          { term: guide.freezeTitle, description: guide.freezeBody },
          { term: guide.safetyTitle, description: guide.safetyBody },
        ]}
        testTitle={guide.testTitle}
        testIntro={guide.testIntro}
        tests={guide.testSteps.map(step => ({ description: step }))}
        caution={guide.caution}
      />
    </SettingsPage>
  );
}
