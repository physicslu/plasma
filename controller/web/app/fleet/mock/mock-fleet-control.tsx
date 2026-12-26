"use client";

import { useCallback, useEffect, useState } from "react";
import { useI18n } from "../../i18n";
import { SettingsActions, SettingsCard, SettingsMessage } from "../../operator-ui/settings-ui";
import MockFleetRecovery, { type MockRecovery } from "./mock-fleet-recovery";

export type MockFleetState = "stopped" | "starting" | "running" | "stopping" | "failed" | "unsupported" | "recovery_required";
type MockFleetStatus = {
  state: MockFleetState; ready_ppus: number; expected_ppus: number; error: string | null; recovery?: MockRecovery;
};

const copy = {
  "zh-TW": {
    title: "Mock 機群", start: "啟動 Mock", stop: "停止 Mock", loading: "正在讀取 Mock 狀態…",
    description: "Mock 只用於展示與測試，預設不啟動。不使用時請停止，以釋放記憶體。",
    states: { stopped: "已停止", starting: "啟動中", running: "執行中", stopping: "停止中", failed: "失敗", recovery_required: "需要復原", unsupported: "此平台不支援 Mock" },
    refusals: {
      mock_fleet_busy: "Mock 仍有工作進行中，無法停止。",
      mock_fleet_open_work: "Mock 的執行結果尚未確認，無法停止。若下方列出未知結果，請先確認；否則請稍後再試。",
      mock_fleet_state_unknown: "無法確認 Mock 的狀態，因此拒絕停止。",
      mock_fleet_stopping: "Mock 仍在停止中，請稍後再試。",
    } as Record<string, string>,
  },
  "en-US": {
    title: "Mock Fleet", start: "Start Mock", stop: "Stop Mock", loading: "Reading the Mock state…",
    description: "The Mock is for demos and tests only and does not start by itself. Stop it when not in use to free memory.",
    states: { stopped: "Stopped", starting: "Starting", running: "Running", stopping: "Stopping", failed: "Failed", recovery_required: "Recovery required", unsupported: "Mock is not supported on this platform" },
    refusals: {
      mock_fleet_busy: "The Mock still has work in progress and was not stopped.",
      mock_fleet_open_work: "A Mock result is not confirmed yet. Confirm the unknown results if any are listed below; otherwise try again shortly.",
      mock_fleet_state_unknown: "The Mock state could not be confirmed, so it was not changed.",
      mock_fleet_stopping: "The Mock is still stopping. Try again shortly.",
    } as Record<string, string>,
  },
} as const;

class Refusal extends Error {
  constructor(message: string, readonly code?: string) { super(message); }
}

async function request(action: "" | "/start" | "/stop"): Promise<MockFleetStatus> {
  const response = await fetch(`/api/manager/mock-fleet${action}`, {
    cache: "no-store",
    ...(action ? { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" } : {}),
  });
  const payload = await response.json() as { mock_fleet?: MockFleetStatus; error?: { code?: string; message?: string } };
  if (!response.ok || !payload.mock_fleet) {
    throw new Refusal(payload.error?.message ?? `HTTP ${response.status}`, payload.error?.code);
  }
  return payload.mock_fleet;
}

export default function MockFleetControl({ onState }: { onState: (state: MockFleetState | null) => void }) {
  const text = copy[useI18n().locale];
  const [status, setStatus] = useState<MockFleetStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [refusal, setRefusal] = useState<string | null>(null);
  const [sending, setSending] = useState(false);

  const show = useCallback((next: MockFleetStatus) => {
    setStatus(next);
    setError(null);
    onState(next.state);
  }, [onState]);

  useEffect(() => {
    let cancelled = false;
    let timer = 0;
    const poll = async () => {
      let delay = 5_000;
      try {
        const next = await request("");
        if (cancelled) return;
        show(next);
        if (["starting", "stopping", "recovery_required"].includes(next.state) || next.recovery?.unknown_runs?.length) delay = 1_000;
      } catch (reason) {
        if (cancelled) return;
        setStatus(null);
        setError(reason instanceof Error ? reason.message : String(reason));
        onState(null);
      }
      timer = window.setTimeout(poll, delay);
    };
    void poll();
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [onState, show, sending]);

  async function send(action: "/start" | "/stop") {
    setSending(true);
    setRefusal(null);
    try {
      show(await request(action));
    } catch (reason) {
      const detail = reason instanceof Error ? reason.message : String(reason);
      const known = reason instanceof Refusal && reason.code ? text.refusals[reason.code] : undefined;
      setRefusal(known ? `${known} (${detail})` : detail);
    } finally {
      setSending(false);
    }
  }

  const state = status?.state;
  const canStart = state === "stopped" || state === "failed";
  const canStop = state === "starting" || state === "running" || state === "failed" || state === "recovery_required";
  const problem = refusal ?? error ?? status?.error;
  return (
    <SettingsCard ariaLabel="Mock fleet control" title={text.title} description={text.description}>
      <p role="status" data-mock-fleet-state={state ?? "unknown"}>
        <b>{state ? text.states[state] : text.loading}</b>
        {(state === "starting" || state === "running" || state === "recovery_required") && ` · ${status?.ready_ppus}/${status?.expected_ppus} PPU`}
      </p>
      {problem && <SettingsMessage tone="error" role="alert">{problem}</SettingsMessage>}
      {state !== "unsupported" && <SettingsActions>
        <button type="button" data-variant="primary" disabled={sending || !canStart} onClick={() => void send("/start")}>{text.start}</button>
        <button type="button" disabled={sending || !canStop} onClick={() => void send("/stop")}>{text.stop}</button>
      </SettingsActions>}
      {status?.recovery && <MockFleetRecovery recovery={status.recovery} />}
    </SettingsCard>
  );
}
