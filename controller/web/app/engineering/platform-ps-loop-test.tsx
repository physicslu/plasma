"use client";

import { useState } from "react";
import { useI18n } from "../i18n";
import type { DiagnosticsTestProps } from "./diagnostics-api";
import { DiagnosticsTestCard, DiagnosticsTestPage } from "./diagnostics-test-page";
import { runManagerPpuPlatformPsLoopback, type PlatformPsLoopbackPayload } from "./ppu-bootstrap-api";

/** The PS test of a PPU that is paired but not registered: the maintenance path admits it. */
export default function PlatformPsLoopTest({ alias, busy, onRunningChange }: DiagnosticsTestProps) {
  const zh = useI18n().locale === "zh-TW";
  const [running, setRunning] = useState(false);
  const [result, setResult] = useState<PlatformPsLoopbackPayload | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function run() {
    if (busy) return;
    setRunning(true);
    onRunningChange(true);
    setResult(null);
    setError(null);
    try {
      const payload = await runManagerPpuPlatformPsLoopback(alias);
      if (payload.manager.ppu_alias !== alias) throw new Error(`The answer is from another PPU: ${payload.manager.ppu_alias}`);
      setResult(payload);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setRunning(false);
      onRunningChange(false);
    }
  }

  return (
    <DiagnosticsTestPage
      eyebrow="EMODE / DIAGNOSTICS / PS LOOP TEST"
      title="PS Loop Test"
      description={zh
        ? "這台 PPU 尚未註冊，只能經由維護授權測試 PS。PPU 必須已配對，且 Runtime 正在執行。其他測試要先註冊。"
        : "This PPU is not registered, so only the PS test through the maintenance authorization is available. The PPU must be paired and its Runtime active. Register it for the other tests."}
    >
      <DiagnosticsTestCard title={`PPU ${alias}`}>
        <div className="diagnosticsFieldStack">
        <button className="operatorButton" data-variant="primary" type="button" disabled={busy} onClick={() => void run()}>
          {running ? (zh ? "執行中…" : "Running…") : "Run PS Loop Test"}
        </button>
        {error && <p className="openocdControlPlaneError" role="alert">{error}</p>}
        {result && (
          <div className="diagnosticsEvidence" role="status" aria-label="PS Loop Test result">
            <div className="diagnosticsEvidenceHeadline" data-result="PASS">
              <div>
                <small>PPU {result.manager.ppu_alias}</small>
                <strong>PS Loop Test</strong>
                <span>PPU RTT {result.loopback.ppu_rtt_ms ?? "—"} ms · Manager RTT {result.manager.manager_rtt_ms} ms · {result.loopback.test_id}</span>
              </div>
              <span className="diagnosticsEvidenceBadge" data-result="PASS">PASS</span>
            </div>
          </div>
        )}
        </div>
      </DiagnosticsTestCard>
    </DiagnosticsTestPage>
  );
}
