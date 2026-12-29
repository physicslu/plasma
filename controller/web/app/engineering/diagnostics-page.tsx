"use client";

import { useEffect, useState } from "react";
import { useI18n } from "../i18n";
import { DiagnosticsTestCard, DiagnosticsTestNotice, DiagnosticsTestPage } from "./diagnostics-test-page";
import LoopbackTest from "./loopback-test";
import OpenOcdControlPlaneTest from "./openocd-control-plane-test";
import PlatformPsLoopTest from "./platform-ps-loop-test";
import { getManagerFleet, getManagerRegistry, type RegistryLifecycle } from "./ppu-registry-api";

type DiagnosticsPpu = { alias: string; ppuId: string | null; lifecycle: RegistryLifecycle };

/**
 * The one Diagnostics entry. The operator chooses the target PPU here and every
 * test names it in its request; nothing is preselected and choosing a PPU only
 * shows its tests.
 */
export default function DiagnosticsPage() {
  const zh = useI18n().locale === "zh-TW";
  const [ppus, setPpus] = useState<DiagnosticsPpu[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [alias, setAlias] = useState("");
  const [running, setRunning] = useState(false);

  useEffect(() => {
    let current = true;
    void Promise.allSettled([getManagerRegistry(), getManagerFleet()]).then(([registry, fleet]) => {
      if (!current) return;
      if (registry.status === "rejected") {
        setError(registry.reason instanceof Error ? registry.reason.message : String(registry.reason));
        return;
      }
      // The PPU ID is only a label: without the Fleet the alias still names the target.
      const ids = new Map(fleet.status === "fulfilled"
        ? fleet.value.ppus.map(ppu => [ppu.alias, ppu.identity.ppu_id] as const) : []);
      setPpus(registry.value.ppus.flatMap(entry => entry.alias
        ? [{ alias: entry.alias, ppuId: ids.get(entry.alias) ?? null, lifecycle: entry.lifecycle }] : []));
    });
    return () => { current = false; };
  }, []);

  const target = ppus?.find(ppu => ppu.alias === alias) ?? null;
  const label = (ppu: DiagnosticsPpu) => ppu.ppuId ? `${ppu.alias} (${ppu.ppuId})` : ppu.alias;

  return (
    <div className="diagnosticsWorkspace">
      <DiagnosticsTestPage
        eyebrow="EMODE / DIAGNOSTICS"
        title="Diagnostics"
        description={zh
          ? "先選擇要測試的 PPU，再按下測試。選擇 PPU 不會啟動任何測試。"
          : "Choose the PPU to test, then start a test. Choosing a PPU starts nothing."}
      >
        <DiagnosticsTestCard title={zh ? "測試的 PPU" : "PPU to test"}>
          <label className="operatorField diagnosticsTarget">
            <span>{zh ? "目標 PPU" : "Target PPU"}</span>
            <select value={target ? alias : ""} disabled={!ppus || running} onChange={event => setAlias(event.target.value)}>
              <option value="">{zh ? "— 請選擇 PPU —" : "— Choose a PPU —"}</option>
              {ppus?.map(ppu => (
                <option key={ppu.alias} value={ppu.alias}>
                  {label(ppu)}{ppu.lifecycle === "commissioned" ? "" : zh ? " — 未註冊" : " — Not registered"}
                </option>
              ))}
            </select>
          </label>
          {error && <p className="openocdControlPlaneError" role="alert">{error}</p>}
          {ppus?.length === 0 && (
            <DiagnosticsTestNotice>{zh ? "目前沒有 PPU，請先到 PPU 頁新增。" : "There is no PPU yet. Add one on the PPU page."}</DiagnosticsTestNotice>
          )}
        </DiagnosticsTestCard>
      </DiagnosticsTestPage>

      {/* `key`: a result never stays on screen under another PPU. */}
      {target && (target.lifecycle === "commissioned" ? (
        <div className="diagnosticsWorkspace" key={target.alias}>
          <LoopbackTest alias={target.alias} busy={running} onRunningChange={setRunning} />
          <OpenOcdControlPlaneTest alias={target.alias} busy={running} onRunningChange={setRunning} />
        </div>
      ) : (
        <PlatformPsLoopTest key={target.alias} alias={target.alias} busy={running} onRunningChange={setRunning} />
      ))}
    </div>
  );
}
