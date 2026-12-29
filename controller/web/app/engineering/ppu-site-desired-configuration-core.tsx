"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  OperatorActions,
  OperatorButton,
  OperatorCard,
  OperatorMessage,
} from "../operator-ui/operator-surface";
import { useI18n } from "../i18n";
import {
  getManagerPpuSites,
  ManagerApiError,
  saveManagerPpuSite,
  type ManagerRegistryEntry,
  type PPUSiteConfigurationPayload,
  type PPUSiteDesired,
  type PPUSiteReconciliation,
} from "./ppu-registry-api";

const SITE_INTERFACES = ["mock", "openocd", "fpga"] as const;

type Props = {
  entry: ManagerRegistryEntry;
  hasActiveExecution: boolean;
  /** Advances when the page's one timer asks for a quiet read. */
  tick: number;
};

function reconciliationLabel(state: PPUSiteReconciliation): string {
  if (state === "in_sync") return "In sync";
  if (state === "restart_required") return "Restart required";
  if (state === "actual_unavailable") return "Actual unavailable";
  return "Disabled / binding unobservable";
}

function reconciliationTone(state: PPUSiteReconciliation): "healthy" | "warning" | "muted" {
  if (state === "in_sync") return "healthy";
  if (state === "restart_required") return "warning";
  return "muted";
}

function overallLabel(state: PPUSiteConfigurationPayload["site_configuration"]["reconciliation"]): string {
  if (state === "in_sync") return "In Sync";
  if (state === "restart_required") return "Restart Required";
  if (state === "actual_unavailable") return "Actual Unavailable";
  return "Partially Observable";
}

function overallTone(state: PPUSiteConfigurationPayload["site_configuration"]["reconciliation"]): "healthy" | "warning" | "muted" {
  if (state === "in_sync") return "healthy";
  if (state === "restart_required") return "warning";
  return "muted";
}

function sameDesired(left: PPUSiteDesired, right: PPUSiteDesired): boolean {
  return left.enabled === right.enabled
    && left.interface === right.interface;
}

export default function PpuSiteDesiredConfiguration({ entry, hasActiveExecution, tick }: Props) {
  const { t } = useI18n();
  const alias = entry.alias;
  const [payload, setPayload] = useState<PPUSiteConfigurationPayload | null>(null);
  const [drafts, setDrafts] = useState<Record<number, PPUSiteDesired>>({});
  const [baselineRevisions, setBaselineRevisions] = useState<Record<number, string>>({});
  const [dirty, setDirty] = useState<Set<number>>(new Set());
  const dirtyRef = useRef<Set<number>>(new Set());
  const [conflicts, setConflicts] = useState<Set<number>>(new Set());
  const [savingSite, setSavingSite] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const replaceDirty = useCallback((next: Set<number>) => {
    dirtyRef.current = next;
    setDirty(next);
  }, []);

  const clearConflict = useCallback((siteId: number) => {
    setConflicts(current => {
      if (!current.has(siteId)) return current;
      const next = new Set(current);
      next.delete(siteId);
      return next;
    });
  }, []);

  const applyPayload = useCallback((next: PPUSiteConfigurationPayload) => {
    setPayload(next);
    setDrafts(current => {
      const merged = { ...current };
      for (const site of next.site_configuration.sites) {
        if (!dirtyRef.current.has(site.site_id)) merged[site.site_id] = { ...site.desired };
      }
      return merged;
    });
    setBaselineRevisions(current => {
      const merged = { ...current };
      for (const site of next.site_configuration.sites) {
        if (!dirtyRef.current.has(site.site_id)) merged[site.site_id] = site.desired_revision;
      }
      return merged;
    });
  }, []);

  const refresh = useCallback(async (quiet = false) => {
    if (!alias) return;
    if (!quiet) setLoading(true);
    try {
      applyPayload(await getManagerPpuSites(alias));
      setError(null);
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : "Site configuration unavailable");
    } finally {
      if (!quiet) setLoading(false);
    }
  }, [alias, applyPayload]);

  useEffect(() => {
    const initial = window.setTimeout(() => {
      setPayload(null);
      setDrafts({});
      setBaselineRevisions({});
      replaceDirty(new Set());
      setConflicts(new Set());
      setNotice(null);
      setError(null);
      if (alias) void refresh();
    }, 0);
    return () => window.clearTimeout(initial);
  }, [alias, refresh, replaceDirty]);

  useEffect(() => {
    if (!tick) return;
    const timer = window.setTimeout(() => { void refresh(true); }, 0);
    return () => window.clearTimeout(timer);
  }, [tick, refresh]);

  const writeBlockReason = useMemo(() => {
    if (entry.lifecycle !== "commissioned") return "Validate & Enable this PPU before changing Site desired configuration.";
    if (hasActiveExecution) return "Stop or cancel active Jobs before changing Site desired configuration.";
    return null;
  }, [entry.lifecycle, hasActiveExecution]);

  const observedRuntimeSites = useMemo(
    () => payload?.site_configuration.sites.filter(site => site.actual !== null).length ?? 0,
    [payload],
  );

  function markDirty(siteId: number) {
    const next = new Set(dirtyRef.current);
    next.add(siteId);
    replaceDirty(next);
  }

  function clearDirty(siteId: number) {
    const next = new Set(dirtyRef.current);
    next.delete(siteId);
    replaceDirty(next);
  }

  function updateDraft(siteId: number, patch: Partial<PPUSiteDesired>) {
    const persistedSite = payload?.site_configuration.sites.find(site => site.site_id === siteId);
    const persisted = persistedSite?.desired;
    const baseline = drafts[siteId] ?? persisted;
    if (!baseline) return;
    const nextDraft = { ...baseline, ...patch };
    setDrafts(current => ({ ...current, [siteId]: nextDraft }));
    if (persisted && persistedSite && sameDesired(nextDraft, persisted)) {
      clearDirty(siteId);
      clearConflict(siteId);
      setBaselineRevisions(current => ({ ...current, [siteId]: persistedSite.desired_revision }));
    } else {
      if (!dirtyRef.current.has(siteId) && persistedSite) {
        setBaselineRevisions(current => ({ ...current, [siteId]: persistedSite.desired_revision }));
      }
      markDirty(siteId);
    }
    setNotice(null);
  }

  function resetDraft(siteId: number) {
    const site = payload?.site_configuration.sites.find(item => item.site_id === siteId);
    if (!site) return;
    setDrafts(current => ({ ...current, [siteId]: { ...site.desired } }));
    setBaselineRevisions(current => ({ ...current, [siteId]: site.desired_revision }));
    clearDirty(siteId);
    clearConflict(siteId);
    setNotice(t("SITE{site} Draft reset to the latest saved Desired configuration.", { site: siteId }));
  }

  async function saveSite(siteId: number) {
    if (!alias || writeBlockReason || conflicts.has(siteId)) return;
    const desired = drafts[siteId];
    const persistedSite = payload?.site_configuration.sites.find(site => site.site_id === siteId);
    const expectedRevision = baselineRevisions[siteId] ?? persistedSite?.desired_revision;
    if (!desired || !expectedRevision) return;
    setSavingSite(siteId);
    setError(null);
    setNotice(null);
    try {
      const next = await saveManagerPpuSite(alias, siteId, desired, expectedRevision);
      clearDirty(siteId);
      clearConflict(siteId);
      setPayload(next);
      setDrafts(current => {
        const updated = { ...current };
        const saved = next.site_configuration.sites.find(site => site.site_id === siteId);
        if (saved) updated[siteId] = { ...saved.desired };
        return updated;
      });
      const saved = next.site_configuration.sites.find(site => site.site_id === siteId);
      if (saved) {
        setBaselineRevisions(current => ({ ...current, [siteId]: saved.desired_revision }));
      }
      const reconciliation = saved ? reconciliationLabel(saved.reconciliation) : overallLabel(next.site_configuration.reconciliation);
      setNotice(t("SITE{site} desired configuration saved. Runtime reconciliation: {state}.", { site: siteId, state: t(reconciliation) }));
    } catch (requestError) {
      if (
        requestError instanceof ManagerApiError
        && requestError.status === 412
        && requestError.code === "site_desired_conflict"
      ) {
        setConflicts(current => new Set(current).add(siteId));
        setError(t("SITE{site} Desired changed elsewhere after this Draft was created. Reset Draft to the latest Desired state, then reapply and confirm the intended change.", { site: siteId }));
        void refresh(true);
      } else {
        setError(requestError instanceof Error ? requestError.message : t("SITE{site} save failed", { site: siteId }));
      }
    } finally {
      setSavingSite(null);
    }
  }

  return (
    <OperatorCard className="ppuSiteCard" ariaLabel="Programming Site Configuration">
      <header className="ppuSiteCardHeader">
        <div>
          <h3>{t("Programming Site Configuration")}</h3>
          <p className="ppuSiteHeaderNote">{t("Site is the canonical independently controlled programming position inside a PPU. Topology is discovered from the PPU; this UI does not hard-code an eight-Site assumption.")}</p>
        </div>
        <OperatorActions className="ppuSiteCardHeaderActions">
          {payload && (
            <span className="ppuReconciliationBadge" data-tone={overallTone(payload.site_configuration.reconciliation)}>
              {t(overallLabel(payload.site_configuration.reconciliation))}
            </span>
          )}
        </OperatorActions>
      </header>

      {error && <OperatorMessage className="ppuRegistryMessage error" tone="error" role="alert">{t(error)}</OperatorMessage>}
      {notice && <OperatorMessage className="ppuRegistryMessage success" tone="success" role="status">{notice}</OperatorMessage>}
      {writeBlockReason && <OperatorMessage className="ppuRegistryMessage warning" tone="warning" role="status">{t(writeBlockReason)}</OperatorMessage>}

      {payload && (
        <div className="ppuConfigurationStateFlow" aria-label="Draft Desired Runtime configuration state">
          <article className="ppuConfigurationStateStep" data-tone={conflicts.size > 0 ? "danger" : dirty.size > 0 ? "warning" : "healthy"}>
            <small>{t("Draft")}</small>
            <strong>{t(conflicts.size > 0 ? "Conflict" : dirty.size > 0 ? "Modified" : "Clean")}</strong>
            <span>{conflicts.size > 0 ? t("{count} stale Site draft(s) blocked from overwriting newer Desired state", { count: conflicts.size })
              : dirty.size > 0 ? t("{count} Site draft(s) not saved", { count: dirty.size }) : t("Browser edits match saved Desired state")}</span>
          </article>
          <span className="ppuConfigurationStateArrow" aria-hidden="true">→</span>
          <article className="ppuConfigurationStateStep" data-tone="info">
            <small>{t("Desired")}</small>
            <strong>{t("Saved")}</strong>
            <span>{t("{count} canonical Site record(s) persisted on the PPU", { count: payload.site_configuration.sites.length })}</span>
          </article>
          <span className="ppuConfigurationStateArrow" aria-hidden="true">→</span>
          <article className="ppuConfigurationStateStep" data-tone={overallTone(payload.site_configuration.reconciliation)}>
            <small>{t("Runtime")}</small>
            <strong>{t(overallLabel(payload.site_configuration.reconciliation))}</strong>
            <span>{t("{count} of {total} Site runtime state(s) currently observable", { count: observedRuntimeSites, total: payload.site_configuration.sites.length })}</span>
          </article>
        </div>
      )}

      {dirty.size > 0 && (
        <p className="ppuDraftWarning" role="status">
          <strong>{t("{count} unsaved Draft change(s).", { count: dirty.size })}</strong>{" "}
          {t("Saving updates Desired configuration only; Runtime remains separately reconciled.")}
        </p>
      )}

      {conflicts.size > 0 && (
        <OperatorMessage className="ppuRegistryMessage error" tone="error" role="alert">
          <strong>{t("Desired changed elsewhere.")}</strong> {t("Stale Drafts are fail-closed and cannot overwrite the newer saved state. Reset the affected Draft to the latest Desired state before reapplying the intended change.")}
        </OperatorMessage>
      )}

      {payload?.site_configuration.sites.length ? (
        <div className="ppuTableWrap">
          <table className="ppuTable">
            <thead>
              <tr>
                <th>Site</th>
                <th>{t("Desired Enabled")}</th>
                <th>{t("Desired Interface")}</th>
                <th>{t("Runtime")}</th>
                <th>{t("Reconciliation")}</th>
                <th>{t("Action")}</th>
              </tr>
            </thead>
            <tbody>
              {payload.site_configuration.sites.map(site => {
                const draft = drafts[site.site_id] ?? site.desired;
                const isDirty = dirty.has(site.site_id);
                const isConflict = conflicts.has(site.site_id);
                const disabled = Boolean(writeBlockReason) || savingSite !== null;
                return (
                  <tr key={`${alias}-desired-site-${site.site_id}`} className={isDirty ? "ppuSiteDirtyRow" : ""}>
                    <td>
                      <span className="ppuIdLink">SITE{site.site_id}</span>
                      {isDirty && <span className="ppuDirtyBadge">{t("Unsaved Draft")}</span>}
                      {isConflict && <span className="ppuReconciliationBadge" data-tone="danger">{t("Desired changed elsewhere")}</span>}
                    </td>
                    <td>
                      <input
                        className="ppuSiteToggle"
                        type="checkbox"
                        checked={draft.enabled}
                        disabled={disabled}
                        aria-label={`SITE${site.site_id} desired enabled`}
                        onChange={event => updateDraft(site.site_id, { enabled: event.target.checked })}
                      />
                    </td>
                    <td>
                      <select
                        value={draft.interface}
                        disabled={disabled}
                        aria-label={`SITE${site.site_id} desired interface`}
                        onChange={event => updateDraft(site.site_id, { interface: event.target.value })}
                      >
                        {SITE_INTERFACES.map(value => <option value={value} key={value}>{value}</option>)}
                      </select>
                    </td>
                    <td>
                      {site.actual
                        ? `${t(site.actual.enabled ? "Enabled" : "Disabled")} · ${site.actual.interface ?? "—"}`
                        : t("Unavailable")}
                    </td>
                    <td>
                      <span className="ppuReconciliationBadge" data-tone={reconciliationTone(site.reconciliation)}>
                        {t(reconciliationLabel(site.reconciliation))}
                      </span>
                    </td>
                    <td>
                      <OperatorActions className="ppuSiteCardHeaderActions">
                        <OperatorButton
                          className="ppuSiteButton primary"
                          variant="primary"
                          type="button"
                          disabled={disabled || !isDirty || isConflict}
                          title={isConflict ? t("Reset Draft to the latest Desired state before saving") : undefined}
                          onClick={() => void saveSite(site.site_id)}
                        >
                          {t(savingSite === site.site_id ? "Saving..." : "Save Desired")}
                        </OperatorButton>
                        <OperatorButton className="ppuSiteButton" type="button" disabled={disabled || !isDirty} onClick={() => resetDraft(site.site_id)}>
                          {t("Reset Draft")}
                        </OperatorButton>
                      </OperatorActions>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="ppuSiteNote">{t(loading ? "Loading PPU-owned Site desired configuration..." : "Site desired configuration is unavailable.")}</p>
      )}

      <p className="ppuSiteNote">
        <strong>{t("Configuration boundary:")}</strong> {t("Draft is browser-local, Desired is persisted in canonical PPU configuration, and Runtime is observed separately. Each Draft keeps the exact desired_revision it was based on and Save Desired sends it with If-Match; a stale Draft receives HTTP 412 and is blocked from silently overwriting newer Desired state. Save Desired persists configuration only; when Desired and Runtime differ, the API reports restart_required. Runtime application is a separate PPU-level controlled activation and is exposed only when the deployment reports runtime_apply_supported=true. The selected ICPN belongs to each Programming Job, not Site Desired configuration. Protocol v3.3 cannot observe a disabled Site's dormant interface binding.")}
      </p>
    </OperatorCard>
  );
}
