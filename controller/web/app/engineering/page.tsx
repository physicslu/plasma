"use client";

import { Fragment, useState, useSyncExternalStore } from "react";
import { useI18n } from "../i18n";
import { useWorkspaceSession } from "../workspace-session";
import LoopbackTest from "./loopback-test";
import OpenOcdControlPlaneTest from "./openocd-control-plane-test";
import PpuOverviewPage from "./ppu-overview-page";
import PpuRegistrationPage from "./ppu-registration-page";
import PpuRuntimeDeploymentPage from "./ppu-runtime-deployment-page";
import PpuSitesPage from "./ppu-sites-page";
import ManagedProgrammingWorkspace from "./managed-programming-workspace";
import "./engineering.css";
import "./engineering-density.css";
import "./engineering-workspace-refresh.css";
import "./engineering-readability.css";
import "./engineering-alignment.css";
import "./engineering-nav-groups.css";
import "./ppu-site-registry-live.css";

const sections = [
  ["programming", "engineering.programming", "▶"],
  ["ppu-sites", "engineering.ppuSites", "▤"],
  ["diagnostics", "engineering.diagnostics", "∿"],
] as const;

const navGroupLabels = {
  programming: { "zh-TW": "主要工作", "en-US": "WORKFLOW" },
  diagnostics: { "zh-TW": "疑難排解", "en-US": "TROUBLESHOOTING" },
} as const;

type PpuSection = "overview" | "platform" | "registration" | "sites";
type DiagnosticsSection = "loopback" | "openocd";

function subscribeHydration(): () => void {
  return () => {};
}

export default function EngineeringPage() {
  const { locale, t } = useI18n();
  const { emodeSection, setEmodeSection } = useWorkspaceSession();
  const [ppuSection, setPpuSection] = useState<PpuSection>("overview");
  const [ppuExpanded, setPpuExpanded] = useState(false);
  const [diagnosticsSection, setDiagnosticsSection] = useState<DiagnosticsSection>("loopback");
  const [diagnosticsExpanded, setDiagnosticsExpanded] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const active = emodeSection;
  const hydrated = useSyncExternalStore(subscribeHydration, () => true, () => false);
  const diagnosticsSurfaceActive = active === "diagnostics";
  const ppuSurfaceActive = active === "ppu-sites";

  function selectSection(id: (typeof sections)[number][0]) {
    if (id === "ppu-sites") {
      setEmodeSection("ppu-sites");
      setPpuExpanded(value => active === "ppu-sites" ? !value : true);
      return;
    }
    if (id === "diagnostics") {
      setEmodeSection("diagnostics");
      setDiagnosticsExpanded(value => active === "diagnostics" ? !value : true);
      return;
    }
    setEmodeSection(id);
  }

  function selectPpuSection(id: PpuSection) {
    setPpuSection(id);
    setPpuExpanded(true);
    setEmodeSection("ppu-sites");
  }

  function selectDiagnosticsSection(id: DiagnosticsSection) {
    setDiagnosticsSection(id);
    setDiagnosticsExpanded(true);
    setEmodeSection("diagnostics");
  }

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
                    {id === "ppu-sites" ? (
                      <div className="engineeringNavTreeGroup">
                        <button
                          type="button"
                          disabled={!hydrated}
                          className={active === id ? "active" : ""}
                          aria-pressed={active === id}
                          aria-expanded={ppuExpanded}
                          title={locale === "zh-TW" ? "PPU" : "PPU"}
                          onClick={() => selectSection(id)}
                        >
                          <span className="engineeringNavIcon" aria-hidden="true">{icon}</span>
                          <span className="engineeringNavLabel">PPU</span>
                          <span className="engineeringNavDisclosure" aria-hidden="true">{ppuExpanded ? "⌄" : "›"}</span>
                        </button>
                        {ppuExpanded && (
                          <div className="engineeringNavChildren" role="group" aria-label="PPU Management">
                            <button
                              type="button"
                              disabled={!hydrated}
                              className={ppuSurfaceActive && ppuSection === "overview" ? "active" : ""}
                              aria-pressed={ppuSurfaceActive && ppuSection === "overview"}
                              onClick={() => selectPpuSection("overview")}
                            >
                              <span className="engineeringNavTreeBranch" aria-hidden="true">├</span>
                              <span className="engineeringNavLabel">Overview</span>
                            </button>
                            <button
                              type="button"
                              disabled={!hydrated}
                              className={ppuSurfaceActive && ppuSection === "platform" ? "active" : ""}
                              aria-pressed={ppuSurfaceActive && ppuSection === "platform"}
                              onClick={() => selectPpuSection("platform")}
                            >
                              <span className="engineeringNavTreeBranch" aria-hidden="true">├</span>
                              <span className="engineeringNavLabel">Platform</span>
                            </button>
                            <button
                              type="button"
                              disabled={!hydrated}
                              className={ppuSurfaceActive && ppuSection === "registration" ? "active" : ""}
                              aria-pressed={ppuSurfaceActive && ppuSection === "registration"}
                              onClick={() => selectPpuSection("registration")}
                            >
                              <span className="engineeringNavTreeBranch" aria-hidden="true">├</span>
                              <span className="engineeringNavLabel">Registration</span>
                            </button>
                            <button
                              type="button"
                              disabled={!hydrated}
                              className={ppuSurfaceActive && ppuSection === "sites" ? "active" : ""}
                              aria-pressed={ppuSurfaceActive && ppuSection === "sites"}
                              onClick={() => selectPpuSection("sites")}
                            >
                              <span className="engineeringNavTreeBranch" aria-hidden="true">└</span>
                              <span className="engineeringNavLabel">Sites</span>
                            </button>
                          </div>
                        )}
                      </div>
                    ) : id === "diagnostics" ? (
                      <div className="engineeringNavTreeGroup">
                        <button
                          type="button"
                          disabled={!hydrated}
                          className={active === id ? "active" : ""}
                          aria-pressed={active === id}
                          aria-expanded={diagnosticsExpanded}
                          title={t(key)}
                          onClick={() => selectSection(id)}
                        >
                          <span className="engineeringNavIcon" aria-hidden="true">{icon}</span>
                          <span className="engineeringNavLabel">{t(key)}</span>
                          <span className="engineeringNavDisclosure" aria-hidden="true">{diagnosticsExpanded ? "⌄" : "›"}</span>
                        </button>
                        {diagnosticsExpanded && (
                          <div className="engineeringNavChildren" role="group" aria-label="Diagnostics">
                            <button
                              type="button"
                              disabled={!hydrated}
                              className={diagnosticsSurfaceActive && diagnosticsSection === "loopback" ? "active" : ""}
                              aria-pressed={diagnosticsSurfaceActive && diagnosticsSection === "loopback"}
                              onClick={() => selectDiagnosticsSection("loopback")}
                            >
                              <span className="engineeringNavTreeBranch" aria-hidden="true">├</span>
                              <span className="engineeringNavLabel">{locale === "zh-TW" ? "Loopback 測試" : "Loopback Test"}</span>
                            </button>
                            <button
                              type="button"
                              disabled={!hydrated}
                              className={diagnosticsSurfaceActive && diagnosticsSection === "openocd" ? "active" : ""}
                              aria-pressed={diagnosticsSurfaceActive && diagnosticsSection === "openocd"}
                              onClick={() => selectDiagnosticsSection("openocd")}
                            >
                              <span className="engineeringNavTreeBranch" aria-hidden="true">└</span>
                              <span className="engineeringNavLabel">OpenOCD Control Plane</span>
                            </button>
                          </div>
                        )}
                      </div>
                    ) : (
                      <button
                        type="button"
                        disabled={!hydrated}
                        className={active === id ? "active" : ""}
                        aria-pressed={active === id}
                        title={t(key)}
                        onClick={() => selectSection(id)}
                      >
                        <span className="engineeringNavIcon" aria-hidden="true">{icon}</span>
                        <span className="engineeringNavLabel">{t(key)}</span>
                      </button>
                    )}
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

          <section className={`engineeringCanvas ${active === "programming" ? "programmingActive" : diagnosticsSurfaceActive ? "diagnosticsActive" : ppuSurfaceActive ? "ppuSitesActive" : ""}`}>
            {active === "programming" ? (
              <ManagedProgrammingWorkspace />
            ) : active === "ppu-sites" && ppuSection === "platform" ? (
              <PpuRuntimeDeploymentPage />
            ) : active === "ppu-sites" && ppuSection === "registration" ? (
              <PpuRegistrationPage />
            ) : active === "ppu-sites" && ppuSection === "sites" ? (
              <PpuSitesPage />
            ) : active === "ppu-sites" ? (
              <PpuOverviewPage onNavigate={selectPpuSection} />
            ) : diagnosticsSection === "openocd" ? (
              <OpenOcdControlPlaneTest />
            ) : (
              <LoopbackTest />
            )}
          </section>
        </div>
      </section>
    </main>
  );
}
