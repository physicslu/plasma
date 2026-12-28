"use client";

import { useCallback, useEffect, useState } from "react";
import { observeManagerEvents } from "../manager-events";
import type { FleetPPUView, FleetWebPayload } from "../fleet/fleet-contract";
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
import { connectivityState, healthState, lifecycleState } from "./ppu-ui-state";
import "./ppu-site-configuration.css";

const ACTIVE_SITE_STATES = new Set(["queued", "submitting", "running", "stopping", "erase", "program", "verify", "read"]);
const FAULT_SITE_STATES = new Set(["error", "fault", "failed"]);

function siteSummary(view: FleetPPUView | null) {
  const summary = { total: view?.topology.site_count ?? 0, ready: 0, busy: 0, fault: 0 };
  for (const site of view?.topology.sites ?? []) {
    const state = site.state.toLowerCase();
    if (site.current_job_id || ACTIVE_SITE_STATES.has(state)) summary.busy += 1;
    else if (FAULT_SITE_STATES.has(state)) summary.fault += 1;
    else if (site.enabled) summary.ready += 1;
  }
  return summary;
}

/** The one PPU page: the known PPUs, then Register, Update and Sites of the chosen one. */
export default function PpuPage() {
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
  const sites = siteSummary(view);
  const activeExecution = sites.busy > 0;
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
    if (!await runMutation("add", () => addManagerPpu(name, endpoint), `${name} added as a known PPU. It is not registered yet.`)) return;
    setSelectedAlias(name);
    setNewAlias("");
    setNewGateway("");
    setShowAddForm(false);
  }

  async function removePpu() {
    await runMutation("remove", () => removeManagerPpu(alias), `${alias} removed from this Console's known PPU inventory.`);
    setRemoveCandidate(null);
  }

  return (
    <section className="ppuSiteConfiguration" aria-label="PPU">
      <header className="ppuSiteHeader">
        <div><small>EMODE</small><h2>PPU</h2><p>Add a PPU, register it for programming, update it and configure its Sites.</p></div>
        <div className="ppuSiteCardHeaderActions">
          <button className="ppuSiteButton" type="button" disabled={loading || busy} onClick={() => { setStatusRequest(value => value + 1); void refresh(); }}>Refresh</button>
          <button className="ppuSiteButton primary" type="button" disabled={!registryMutable || busy} onClick={() => setShowAddForm(value => !value)}>+ Add PPU</button>
        </div>
      </header>

      {registryError && <p className="ppuRegistryMessage error" role="alert">{registryError}</p>}
      {error && <p className="ppuRegistryMessage error" role="alert">{error}</p>}
      {notice && <p className="ppuRegistryMessage success" role="status">{notice}</p>}
      {fleetError && registry && <p className="ppuRegistryMessage warning" role="status">Registry is available, but live Fleet status is unavailable: {fleetError}</p>}

      <section className="ppuSiteCard" aria-label="Known PPUs">
        {showAddForm && (
          <div className="ppuRegistryAddForm" aria-label="Add PPU">
            <label><span>Console Alias</span><input value={newAlias} placeholder="line1-ppu-c" disabled={busy} onChange={event => setNewAlias(event.target.value)} /></label>
            <label><span>Plasma Gateway Endpoint</span><input value={newGateway} placeholder="http://192.168.10.27:18080" disabled={busy} onChange={event => setNewGateway(event.target.value)} /></label>
            <div className="ppuSiteCardHeaderActions">
              <button className="ppuSiteButton primary" type="button" disabled={!newAlias.trim() || !newGateway.trim() || busy} onClick={() => void addPpu()}>{busyAction === "add" ? "Adding..." : "Add Connection"}</button>
              <button className="ppuSiteButton" type="button" disabled={busy} onClick={() => setShowAddForm(false)}>Cancel</button>
            </div>
            <p>This makes the PPU known to the Console. It does not register the PPU for programming.</p>
          </div>
        )}
        <div className="ppuTableWrap">
          <table className="ppuTable">
            <thead><tr><th>Alias</th><th>PPU ID</th><th>Registration</th><th>Connectivity</th><th>Health</th><th>Plasma Gateway</th></tr></thead>
            <tbody>
              {entries.map(item => {
                const itemView = viewOf(item.alias);
                const states = [lifecycleState(item), connectivityState(itemView), healthState(itemView)];
                return (
                  <tr key={item.alias} className={item.alias === alias ? "selected" : ""}>
                    <td>
                      <button className="ppuIdLink" type="button" aria-pressed={item.alias === alias} disabled={busy} onClick={() => setSelectedAlias(item.alias)}>{item.alias}</button>
                      {itemView?.ppu_class === "mock" && <span className="ppuDimensionPill" data-tone="info" data-ppu-class="mock">MOCK PPU</span>}
                    </td>
                    <td>{itemView?.identity.ppu_id ?? "Awaiting probe"}</td>
                    {states.map((state, index) => <td key={index}><span className="ppuDimensionPill" data-tone={state.tone}>{state.label}</span></td>)}
                    <td>{item.endpoint}</td>
                  </tr>
                );
              })}
              {!loading && registry && entries.length === 0 && <tr><td colSpan={6}>No PPU is known yet. Use + Add PPU.</td></tr>}
            </tbody>
          </table>
        </div>
      </section>

      {entry && (
        <>
          <section className="ppuSiteCard" aria-label="Selected PPU">
            <header className="ppuSiteCardHeader">
              <div><small>SELECTED PPU</small><h3>{alias}</h3></div>
              <div className="ppuSiteCardHeaderActions">
                {entry.lifecycle === "commissioned" && <button className="ppuSiteButton" type="button" disabled={!registryMutable || activeExecution || busy} onClick={() => void runMutation("disable", () => setManagerPpuLifecycle(alias, "disabled"), `${alias} programming Registration disabled.`)}>{busyAction === "disable" ? "Disabling..." : "Disable Registration"}</button>}
                <button className="ppuSiteButton danger" type="button" disabled={!registryMutable || activeExecution || busy} onClick={() => setRemoveCandidate(alias)}>Remove Connection</button>
              </div>
            </header>
            {removeCandidate === alias && <div className="ppuRemoveConfirm" role="alert"><div><strong>Remove {alias}?</strong><span>This removes Console inventory/Registration state only. It does not erase or reconfigure the physical PPU.</span></div><div className="ppuSiteCardHeaderActions"><button className="ppuSiteButton danger" type="button" disabled={busy} onClick={() => void removePpu()}>{busyAction === "remove" ? "Removing..." : "Confirm Remove"}</button><button className="ppuSiteButton" type="button" disabled={busy} onClick={() => setRemoveCandidate(null)}>Cancel</button></div></div>}
            <dl className="ppuRegistrationIdentityGrid">
              <div><dt>PPU ID</dt><dd>{view?.identity.ppu_id ?? "Awaiting probe"}</dd></div>
              <div><dt>Display Name</dt><dd>{view?.identity.display_name ?? "—"}</dd></div>
              <div><dt>Facility</dt><dd>{view?.identity.facility_id ?? "—"}</dd></div>
              <div><dt>Class</dt><dd>{view?.ppu_class === "mock" ? "Mock (simulated, not production)" : view?.ppu_class === "physical" ? "Physical" : "Unknown"}</dd></div>
              <div><dt>Sites</dt><dd>{sites.total} reported · {sites.ready} ready · {sites.busy} busy · {sites.fault} fault</dd></div>
              <div><dt>Connectivity</dt><dd>{connectivity.reason}</dd></div>
              <div className="wide"><dt>Health</dt><dd>{health.reason}</dd></div>
            </dl>
          </section>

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
            {/* Sites are read from the PPU only once opened; then they stay, so a Draft survives closing. */}
            <details className="ppuPageDetails" aria-label="PPU Sites" onToggle={event => { if (event.currentTarget.open) setSitesOpened(alias); }}>
              <summary>Sites</summary>
              {entry.lifecycle !== "commissioned" ? (
                <p className="ppuRegistryMessage warning" role="status">Registration required. Register this PPU before changing its Site configuration.</p>
              ) : sitesOpened === alias && (
                <div className="ppuSitesWorkflow"><PpuSiteDesiredConfiguration entry={entry} hasActiveExecution={activeExecution} /></div>
              )}
            </details>
          </PpuRuntimeDeployment>
        </>
      )}
    </section>
  );
}
