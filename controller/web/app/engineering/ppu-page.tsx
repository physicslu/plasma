"use client";

import { useCallback, useEffect, useState } from "react";
import { observeManagerEvents } from "../manager-events";
import type { FleetSiteView, FleetWebPayload } from "../fleet/fleet-contract";
import { useI18n } from "../i18n";
import {
  addManagerPpu,
  getManagerFleet,
  getManagerRegistry,
  removeManagerPpu,
  setManagerPpuLifecycle,
  type ManagerRegistryPayload,
} from "./ppu-registry-api";
import PpuRuntimeDeployment from "./ppu-runtime-deployment";
import PpuSiteDesiredConfiguration from "./ppu-site-desired-configuration";
import { connectivityState, healthState, lifecycleState, storageWarning, type PpuStateTone } from "./ppu-ui-state";
import "./ppu-site-configuration.css";

const ACTIVE_SITE_STATES = new Set(["queued", "submitting", "running", "stopping", "erase", "program", "verify", "read"]);
const FAULT_SITE_STATES = new Set(["error", "fault", "failed"]);

function siteState(site: FleetSiteView): { label: "Busy" | "Fault" | "Ready" | "Disabled"; tone: PpuStateTone } {
  const state = site.state.toLowerCase();
  if (site.current_job_id || ACTIVE_SITE_STATES.has(state)) return { label: "Busy", tone: "info" };
  if (FAULT_SITE_STATES.has(state)) return { label: "Fault", tone: "danger" };
  return site.enabled ? { label: "Ready", tone: "healthy" } : { label: "Disabled", tone: "muted" };
}

/** The one PPU page: the known PPUs, then Register, Update and Sites of the chosen one. */
export default function PpuPage() {
  const { t } = useI18n();
  const [registry, setRegistry] = useState<ManagerRegistryPayload | null>(null);
  const [fleet, setFleet] = useState<FleetWebPayload | null>(null);
  const [selectedAlias, setSelectedAlias] = useState<string | null>(null);
  const [showAddForm, setShowAddForm] = useState(false);
  const [newAlias, setNewAlias] = useState("");
  const [newGateway, setNewGateway] = useState("");
  const [removeCandidate, setRemoveCandidate] = useState<string | null>(null);
  const [sitesOpened, setSitesOpened] = useState<string | null>(null);
  const [statusRequest, setStatusRequest] = useState(0);
  const [loading, setLoading] = useState(true);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [maintenanceBusy, setMaintenanceBusy] = useState(false);
  const [error, setError] = useState<string | null>(null); // of the last operation; a read never clears it
  const [registryError, setRegistryError] = useState<string | null>(null);
  const [fleetError, setFleetError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const refresh = useCallback(async (quiet = false) => {
    if (!quiet) setLoading(true);
    const [registryResult, fleetResult] = await Promise.allSettled([getManagerRegistry(), getManagerFleet()]);
    if (registryResult.status === "fulfilled") {
      setRegistry(registryResult.value);
      setRegistryError(null);
    } else {
      setRegistryError(registryResult.reason instanceof Error ? registryResult.reason.message : "Manager registry unavailable");
    }
    if (fleetResult.status === "fulfilled") {
      setFleet(fleetResult.value);
      setFleetError(null);
    } else {
      setFleetError(fleetResult.reason instanceof Error ? fleetResult.reason.message : "Fleet snapshot unavailable");
    }
    if (!quiet) setLoading(false);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    let first = true;
    const initial = window.setTimeout(() => {
      void observeManagerEvents(["fleet"], 2500, async () => { const quiet = !first; first = false; await refresh(quiet); }, controller.signal);
    }, 0);
    return () => {
      window.clearTimeout(initial);
      controller.abort();
    };
  }, [refresh]);

  const entries = (registry?.ppus ?? []).filter(entry => entry.alias);
  const entry = entries.find(item => item.alias === selectedAlias) ?? entries[0] ?? null;
  const alias = entry?.alias ?? "";
  const viewOf = (name: string | null) => fleet?.ppus.find(ppu => ppu.alias === name) ?? null;
  const view = entry ? viewOf(alias) : null;
  const connectivity = connectivityState(view);
  const health = healthState(view);
  const sites = (view?.topology.sites ?? []).map(site => ({ id: site.site_id, ...siteState(site) }));
  const siteCount = (label: string) => sites.filter(site => site.label === label).length;
  const activeExecution = siteCount("Busy") > 0;
  const registryMutable = registry?.mutable === true;
  const busy = busyAction !== null || maintenanceBusy;

  async function runMutation(label: string, action: () => Promise<unknown>, success: string): Promise<boolean> {
    setBusyAction(label);
    setError(null);
    setNotice(null);
    try {
      await action();
      setNotice(success);
      await refresh(true);
      return true;
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : `${label} failed`);
      return false;
    } finally {
      setBusyAction(null);
    }
  }

  async function addPpu() {
    const name = newAlias.trim();
    const endpoint = newGateway.trim();
    if (!name || !endpoint) return;
    if (!await runMutation("add", () => addManagerPpu(name, endpoint), t("{alias} added as a known PPU. It is not registered yet.", { alias: name }))) return;
    setSelectedAlias(name);
    setNewAlias("");
    setNewGateway("");
    setShowAddForm(false);
  }

  async function removePpu() {
    await runMutation("remove", () => removeManagerPpu(alias), t("{alias} removed from this Console's known PPU inventory.", { alias }));
    setRemoveCandidate(null);
  }

  return (
    <section className="ppuSiteConfiguration" aria-label="PPU">
      <header className="ppuSiteHeader">
        <div><small>EMODE</small><h2>PPU</h2><p>{t("Add a PPU, register it for programming, update it and configure its Sites.")}</p></div>
        <div className="ppuSiteCardHeaderActions">
          <button className="ppuSiteButton" type="button" disabled={loading || busy} onClick={() => { setStatusRequest(value => value + 1); void refresh(); }}>{t("Refresh")}</button>
          <button className="ppuSiteButton primary" type="button" disabled={!registryMutable || busy} onClick={() => setShowAddForm(value => !value)}>{t("+ Add PPU")}</button>
        </div>
      </header>

      {registryError && <p className="ppuRegistryMessage error" role="alert">{t(registryError)}</p>}
      {error && <p className="ppuRegistryMessage error" role="alert">{t(error)}</p>}
      {notice && <p className="ppuRegistryMessage success" role="status">{notice}</p>}
      {fleetError && registry && <p className="ppuRegistryMessage warning" role="status">{t("Registry is available, but live Fleet status is unavailable: {reason}", { reason: t(fleetError) })}</p>}

      <section className="ppuSiteCard" aria-label="Known PPUs">
        {showAddForm && (
          <div className="ppuRegistryAddForm" aria-label="Add PPU">
            <label><span>{t("Console Alias")}</span><input value={newAlias} placeholder="line1-ppu-c" disabled={busy} onChange={event => setNewAlias(event.target.value)} /></label>
            <label><span>{t("Plasma Gateway Endpoint")}</span><input value={newGateway} placeholder="http://192.168.10.27:18080" disabled={busy} onChange={event => setNewGateway(event.target.value)} /></label>
            <div className="ppuSiteCardHeaderActions">
              <button className="ppuSiteButton primary" type="button" disabled={!newAlias.trim() || !newGateway.trim() || busy} onClick={() => void addPpu()}>{t(busyAction === "add" ? "Adding..." : "Add Connection")}</button>
              <button className="ppuSiteButton" type="button" disabled={busy} onClick={() => setShowAddForm(false)}>{t("Cancel")}</button>
            </div>
            <p>{t("This makes the PPU known to the Console. It does not register the PPU for programming.")}</p>
          </div>
        )}
        <div className="ppuTableWrap">
          <table className="ppuTable">
            <thead><tr>{["Alias", "PPU ID", "Registration", "Connectivity", "Health", "Plasma Gateway"].map(name => <th key={name}>{t(name)}</th>)}</tr></thead>
            <tbody>
              {entries.map(item => {
                const itemView = viewOf(item.alias);
                const states = [lifecycleState(item), connectivityState(itemView), healthState(itemView)];
                const storage = storageWarning(itemView);
                return (
                  <tr key={item.alias} className={item.alias === alias ? "selected" : ""}>
                    <td>
                      <button className="ppuIdLink" type="button" aria-pressed={item.alias === alias} disabled={busy} onClick={() => setSelectedAlias(item.alias)}>{item.alias}</button>
                      {itemView?.ppu_class === "mock" && <span className="ppuDimensionPill" data-tone="info" data-ppu-class="mock">MOCK PPU</span>}
                    </td>
                    <td>{itemView?.identity.ppu_id ?? t("Awaiting probe")}</td>
                    {states.map((state, index) => <td key={index}><span className="ppuDimensionPill" data-tone={state.tone}>{t(state.label)}</span>
                      {storage && index === states.length - 1 && <>{" "}<span className="ppuDimensionPill" data-tone={storage.tone} data-storage-state={itemView?.storage_state}>{t(storage.label)}</span></>}</td>)}
                    <td>{item.endpoint}</td>
                  </tr>
                );
              })}
              {!loading && registry && entries.length === 0 && <tr><td colSpan={6}>{t("No PPU is known yet. Use + Add PPU.")}</td></tr>}
            </tbody>
          </table>
        </div>
      </section>

      {entry && (
        <>
          <PpuRuntimeDeployment
            key={alias}
            entry={entry}
            fleet={view}
            registryMutable={registryMutable && busyAction === null}
            // A manual Refresh or a changed PPU state reads the Platform status again; a timer never does.
            statusKey={`${statusRequest}:${connectivity.label}:${health.label}`}
            onRegistryChanged={() => refresh(true)}
            onBusyChange={setMaintenanceBusy}
          >
            <section className="ppuSiteCard" aria-label="PPU Sites">
              <header className="ppuSiteCardHeader">
                <div>
                  <h3>Sites</h3>
                  <p className="ppuSiteHeaderNote">{t("{total} reported · {ready} ready · {busy} busy · {fault} fault", {
                    total: view?.topology.site_count ?? 0, ready: siteCount("Ready"), busy: siteCount("Busy"), fault: siteCount("Fault") })}</p>
                </div>
              </header>
              {view && view.observation.state !== "current" && <p className="ppuRegistryMessage warning" role="status">{t("Last known Site states, not current.")}</p>}
              <ul className="ppuSiteStates" aria-label="Site states">
                {sites.map(site => <li key={site.id}><strong>SITE{site.id}</strong><span className="ppuDimensionPill" data-tone={site.tone}>{t(site.label)}</span></li>)}
              </ul>
              {/* The configuration is read from the PPU only once opened; then it stays, so a Draft survives closing. */}
              <details className="ppuPageDetails" aria-label="Site Configuration" onToggle={event => { if (event.currentTarget.open) setSitesOpened(alias); }}>
                <summary>{t("Site Configuration")}</summary>
                {entry.lifecycle !== "commissioned" ? (
                  <p className="ppuRegistryMessage warning" role="status">{t("Registration required. Register this PPU before changing its Site configuration.")}</p>
                ) : sitesOpened === alias && (
                  <div className="ppuSitesWorkflow"><PpuSiteDesiredConfiguration entry={entry} hasActiveExecution={activeExecution} /></div>
                )}
              </details>
            </section>
          </PpuRuntimeDeployment>

          <details key={`connection-${alias}`} className="ppuSiteCard ppuPageDetails" aria-label="Connection Management">
            <summary>{t("Connection Management")}</summary>
            {activeExecution && <p className="ppuRegistryMessage warning" role="status">{t("A Site is running a Job. Wait until it is finished.")}</p>}
            {entry.lifecycle === "commissioned" && (
              <div className="ppuConnectionAction">
                <span>{t("Stops managed programming on this PPU. It stays in the list and can be registered again.")}</span>
                <button className="ppuSiteButton" type="button" disabled={!registryMutable || activeExecution || busy} onClick={() => void runMutation("disable", () => setManagerPpuLifecycle(alias, "disabled"), t("{alias} programming Registration disabled.", { alias }))}>{t(busyAction === "disable" ? "Disabling..." : "Disable Registration")}</button>
              </div>
            )}
            <div className="ppuConnectionAction">
              <span>{t("Removes this PPU from the Console. The physical PPU is not erased or changed.")}</span>
              <button className="ppuSiteButton danger" type="button" disabled={!registryMutable || activeExecution || busy} onClick={() => setRemoveCandidate(alias)}>{t("Remove Connection")}</button>
            </div>
            {removeCandidate === alias && (
              <div className="ppuRemoveConfirm" role="alert">
                <div><strong>{t("Remove {alias}?", { alias })}</strong><span>{t("This removes Console inventory/Registration state only. It does not erase or reconfigure the physical PPU.")}</span></div>
                <div className="ppuSiteCardHeaderActions">
                  <button className="ppuSiteButton danger" type="button" disabled={busy} onClick={() => void removePpu()}>{t(busyAction === "remove" ? "Removing..." : "Confirm Remove")}</button>
                  <button className="ppuSiteButton" type="button" disabled={busy} onClick={() => setRemoveCandidate(null)}>{t("Cancel")}</button>
                </div>
              </div>
            )}
          </details>
        </>
      )}
    </section>
  );
}
