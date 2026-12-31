"use client";

import { Fragment, useState, useSyncExternalStore } from "react";
import { useI18n } from "../i18n";
import { useWorkspaceSession } from "../workspace-session";
import PpuPage from "./ppu-page";
import DiagnosticsPage from "./diagnostics-page";
import ManagedProgrammingWorkspace from "./managed-programming-workspace";
import ProgrammingHistoryPage from "./programming-history-page";
import "./engineering.css";
import "./engineering-density.css";
import "./engineering-workspace-refresh.css";
import "./engineering-readability.css";
import "./engineering-alignment.css";
import "./engineering-nav-groups.css";
import "./ppu-site-registry-live.css";

const sections = [
  ["programming", "engineering.programming", "▶"],
  ["history", "engineering.history", "≡"],
  ["ppu-sites", "engineering.ppuSites", "▤"],
  ["diagnostics", "engineering.diagnostics", "∿"],
] as const;

const navGroupLabels = {
  programming: { "zh-TW": "主要工作", "en-US": "WORKFLOW" },
  diagnostics: { "zh-TW": "疑難排解", "en-US": "TROUBLESHOOTING" },
} as const;

function subscribeHydration(): () => void {
  return () => {};
}

export default function EngineeringPage() {
  const { locale, t } = useI18n();
  const { emodeSection, setEmodeSection } = useWorkspaceSession();
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const active = emodeSection;
  const hydrated = useSyncExternalStore(subscribeHydration, () => true, () => false);
  const diagnosticsSurfaceActive = active === "diagnostics";
  const ppuSurfaceActive = active === "ppu-sites";

  return (
    <main className={`engineeringPage ${sidebarCollapsed ? "sidebarCollapsed" : ""}`}>
      <section className="engineeringShell">
        <div className="engineeringWorkspace">
          <aside className="engineeringSidebar">
            <header className="engineeringBrand">
              <span className="engineeringBrandMark" aria-hidden="true">⠿</span>
              <div>
                <strong>EMode</strong>
                <span>PLASMA</span>
                <h1>{t("engineering.title")}</h1>
              </div>
            </header>

            <nav aria-label={t("engineering.title")} aria-busy={!hydrated}>
              {sections.map(([id, key, icon]) => {
                const groupLabel = id === "programming" || id === "diagnostics"
                  ? navGroupLabels[id][locale]
                  : null;
                return (
                  <Fragment key={id}>
                    {groupLabel && <div className="engineeringNavGroupLabel" aria-hidden="true">{groupLabel}</div>}
                    <button
                      type="button"
                      disabled={!hydrated}
                      className={active === id ? "active" : ""}
                      aria-pressed={active === id}
                      title={t(key)}
                      onClick={() => setEmodeSection(id)}
                    >
                      <span className="engineeringNavIcon" aria-hidden="true">{icon}</span>
                      <span className="engineeringNavLabel">{t(key)}</span>
                    </button>
                  </Fragment>
                );
              })}
            </nav>

            <button
              type="button"
              className="engineeringSidebarCollapse"
              aria-label={sidebarCollapsed ? "Expand Engineering menu" : "Collapse Engineering menu"}
              title={sidebarCollapsed ? "Expand" : "Collapse"}
              onClick={() => setSidebarCollapsed(value => !value)}
            >
              <span aria-hidden="true">{sidebarCollapsed ? "»" : "«"}</span>
              <span className="engineeringNavLabel">Collapse</span>
            </button>
          </aside>

          <section className={`engineeringCanvas ${active === "programming" ? "programmingActive" : diagnosticsSurfaceActive ? "diagnosticsActive" : ppuSurfaceActive || active === "history" ? "ppuSitesActive" : ""}`}>
            {active === "programming" ? (
              <ManagedProgrammingWorkspace />
            ) : active === "history" ? (
              <ProgrammingHistoryPage />
            ) : active === "ppu-sites" ? (
              <PpuPage />
            ) : (
              <DiagnosticsPage />
            )}
          </section>
        </div>
      </section>
    </main>
  );
}
