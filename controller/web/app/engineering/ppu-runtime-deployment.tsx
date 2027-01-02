"use client";

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { FleetPPUView } from "../fleet/fleet-contract";
import { useI18n } from "../i18n";
import { setManagerPpuLifecycle, type ManagerRegistryEntry } from "./ppu-registry-api";
import {
  connectivityState, fleetRegisterPlan, healthState, reconcileSubmission, registerNeedsOperator, registerPlan, storageWarning, type PendingSubmission,
} from "./ppu-ui-state";
import {
  admitManagerPpuBundle,
  installManagerPpuBundle,
  appendManagerPpuBootstrapChunk,
  bytesToBase64,
  commitManagerPpuBootstrapUpload,
  createManagerPpuBootstrapUpload,
  endInterruptedBundleInstall,
  getManagerPpuBootstrap,
  interruptedBundleInstall,
  isMissingBootstrapCapabilityRoute,
  enrollManagerPpuBootstrap,
  parseSha256Sidecar,
  sha256Hex,
  startManagerPpuBootstrapDeployment,
  BootstrapApiError,
  type AdmittedBundle,
  type BootstrapDeploymentRecord,
  type ManagerBootstrapStatus,
} from "./ppu-bootstrap-api";

const CHUNK_BYTES = 1024 * 1024;
// The PPU repeats its self-test every 30 s in RECOVERY.
const SELF_TEST_WAIT_MS = 120_000;

type Props = {
  entry: ManagerRegistryEntry;
  fleet: FleetPPUView | null;
  registryMutable: boolean;
  /** The Platform status is read again when this changes. */
  statusKey: string;
  // Re-read the authoritative Manager registry after Register.
  onRegistryChanged?: () => Promise<void> | void;
  /** The chosen PPU must not change while an operation runs. */
  onBusyChange: (busy: boolean) => void;
  /** Shown between the primary operations and the maintenance details. */
  children: ReactNode;
};

function stateLabel(value: string | null | undefined): string {
  if (!value) return "Unknown";
  return value.replaceAll("_", " ");
}

function platformReleaseIdentity(status: ManagerBootstrapStatus | null): string {
  if (status?.bootstrap.runtime.release_id) return status.bootstrap.runtime.release_id;
  if (status?.bootstrap.bootstrap.state === "bootstrap_ready") return "Bootstrap only";
  return "Unavailable";
}

export default function PpuRuntimeDeployment({
  entry,
  fleet,
  registryMutable,
  statusKey,
  onRegistryChanged,
  onBusyChange,
  children,
}: Props) {
  const { t } = useI18n();
  const alias = entry.alias ?? "";
  const [status, setStatus] = useState<ManagerBootstrapStatus | null>(null);
  const [platformCapability, setPlatformCapability] = useState<"checking" | "supported" | "unsupported">("checking");
  const [busy, setBusy] = useState<"pair" | "deploy" | "bundle" | "b3" | "register" | "reconcile" | null>(null);
  // An Update whose POST response was lost: UNKNOWN until the PPU's own
  // deployment record resolves it. In-memory only; never a resend authority.
  const [pendingSubmission, setPendingSubmission] = useState<PendingSubmission | null>(null);
  // The transaction a person was asked about; another one asks again.
  const [reconcileCandidate, setReconcileCandidate] = useState<string | null>(null);
  // The ended transaction whose self-test is awaited. Any status other than
  // RECOVERY with this same transaction ends the wait, a lost one too.
  const [awaitingSelfTest, setAwaitingSelfTest] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [checkedAt, setCheckedAt] = useState<string | null>(null);
  const [lastDeployment, setLastDeployment] = useState<BootstrapDeploymentRecord | null>(null);
  const statusRead = useRef<Promise<void> | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [engineeringTicket, setEngineeringTicket] = useState("");
  const [buttonEnrollment, setButtonEnrollment] = useState<"idle" | "awaiting">("idle");
  const [kit, setKit] = useState<File | null>(null);
  const [sidecar, setSidecar] = useState<File | null>(null);
  const [bundleFile, setBundleFile] = useState<File | null>(null);
  const [admitted, setAdmitted] = useState<AdmittedBundle | null>(null);
  const [ppuId, setPpuId] = useState(alias);
  const [facilityId, setFacilityId] = useState("lab");
  const [displayName, setDisplayName] = useState(alias || "Plasma PPU");
  const [uploadProgress, setUploadProgress] = useState<number | null>(null);

  const refresh = useCallback((): Promise<void> => {
    if (!alias) return Promise.resolve();
    // Manual refresh, the operation's follow-up read and polling share one
    // request. A slow older response must not overwrite a newer snapshot.
    if (statusRead.current) return statusRead.current;
    const read = (async () => {
      try {
        const next = await getManagerPpuBootstrap(alias);
        setStatus(next);
        setLastDeployment(next.bootstrap.deployment);
        setAwaitingSelfTest(current => next.bootstrap.operation?.operation_state === "RECOVERY"
          && next.bootstrap.deployment?.transaction_id === current ? current : null);
        setCheckedAt(new Date().toLocaleTimeString());
        setPlatformCapability("supported");
        setStatusError(null);
        const identity = next.bootstrap.identity;
        if (identity.ppu_id) setPpuId(current => current || identity.ppu_id || alias);
        if (identity.facility_id) setFacilityId(current => current || identity.facility_id || "lab");
      } catch (reason) {
        // Keep the last observed transaction for display only. A lost status
        // read is not a failed deployment, and never supplies write authority.
        setStatus(null);
        setAwaitingSelfTest(null);
        if (isMissingBootstrapCapabilityRoute(reason)) {
          setPlatformCapability("unsupported");
          setStatusError(null);
        } else {
          setPlatformCapability("supported");
          setStatusError(reason instanceof Error ? reason.message : "PPU Bootstrap unavailable");
        }
      }
    })();
    statusRead.current = read;
    void read.finally(() => {
      if (statusRead.current === read) statusRead.current = null;
    });
    return read;
  }, [alias]);

  useEffect(() => {
    const initial = window.setTimeout(() => {
      setPlatformCapability("checking");
      setStatus(null);
      setLastDeployment(null);
      setStatusError(null);
      setError(null);
      void refresh();
    }, 0);
    return () => {
      window.clearTimeout(initial);
    };
  }, [refresh]);

  const readKey = useRef(statusKey);
  useEffect(() => {
    if (readKey.current === statusKey) return;
    const timer = window.setTimeout(() => { readKey.current = statusKey; void refresh(); }, 0);
    return () => window.clearTimeout(timer);
  }, [statusKey, refresh]);

  useEffect(() => {
    onBusyChange(busy !== null);
    return () => onBusyChange(false);
  }, [busy, onBusyChange]);

  const bootstrap = status?.bootstrap ?? null;
  const pairing = status?.pairing ?? null;
  const authenticatedIdentity = pairing?.paired === true && pairing.device_match === true && pairing.device_authenticated === true;
  const hardwareTarget = authenticatedIdentity ? bootstrap?.target ?? null : null;
  const runtime = bootstrap?.runtime ?? null;
  const deployment = bootstrap?.deployment ?? null;
  const observedDeployment = status ? deployment : lastDeployment;
  const reconnecting = status === null && statusError !== null;
  const deploymentInFlight = deployment?.state === "queued" || deployment?.state === "running";
  // DPS-01: the PPU's own Operation State decides; the Console only mirrors
  // it (the PPU admits every deployment atomically and may still refuse).
  const operationState = authenticatedIdentity ? bootstrap?.operation?.operation_state ?? null : null;
  const operationIdle = operationState === "IDLE";
  const interruptedInstall = interruptedBundleInstall(operationState, deployment);
  // Every settled status makes the PPU verify all installed Bundles, so a
  // settled PPU is read on open, after an operation and when statusKey changes only.
  const unsettled = statusError !== null || pendingSubmission !== null || deploymentInFlight
    || operationState === "DEPLOYMENT" || operationState === "BOOTING"
    || (awaitingSelfTest !== null && operationState === "RECOVERY");
  useEffect(() => {
    if (!unsettled || busy === "deploy" || busy === "bundle") return;
    const timer = window.setInterval(() => { void refresh(); }, 3000);
    return () => window.clearInterval(timer);
  }, [refresh, busy, unsettled]);
  useEffect(() => {
    if (awaitingSelfTest === null) return;
    const timer = window.setTimeout(() => setAwaitingSelfTest(null), SELF_TEST_WAIT_MS);
    return () => window.clearTimeout(timer);
  }, [awaitingSelfTest]);
  const forceDeployment = operationState === "RECOVERY";
  const recoveryRequired = forceDeployment || deployment?.state === "recovery_required";
  const firstInstall = runtime?.state === "runtime_absent";
  const canEnroll = Boolean(alias && status && !deploymentInFlight && busy === null);
  const canClaimTicket = Boolean(canEnroll && /^[0-9a-f]{64}$/.test(engineeringTicket.trim()));
  const canDeploy = Boolean(
    alias
    && (operationIdle || forceDeployment)
    && pairing?.paired
    && pairing.device_match
    && bootstrap?.capabilities.runtime_deployment
    && kit
    && !pendingSubmission
    && (!firstInstall || (ppuId.trim() && facilityId.trim() && displayName.trim()))
    && busy === null
    && deployment?.state !== "queued"
    && deployment?.state !== "running",
  );
  const canAdmitBundle = Boolean(
    alias && bundleFile && bundleFile.size > 0 && bundleFile.size <= 32 * 1024 * 1024
    && pairing?.paired && pairing.device_match && operationIdle && busy === null
    && deployment?.state !== "queued" && deployment?.state !== "running",
  );
  const canInstallBundle = Boolean(
    alias && admitted
    && deployment?.state === "admitted" && deployment?.upload_id === admitted.uploadId
    && deployment?.transaction_id === admitted.admissionTransactionId
    && pairing?.paired && pairing.device_match
    && operationIdle && busy === null,
  );
  const b3Result = observedDeployment?.result && typeof observedDeployment.result === "object"
    ? observedDeployment.result as Record<string, unknown> : null;
  const b3FpgaLoad = b3Result?.fpga_load && typeof b3Result.fpga_load === "object"
    ? b3Result.fpga_load as Record<string, unknown> : null;
  const deploymentTone = useMemo(() => {
    if (reconnecting) return "warning";
    if (!deployment) return "neutral";
    if (deployment.state === "succeeded") return "success";
    if (deployment.state === "failed" || deployment.state === "recovery_required") return "danger";
    return "warning";
  }, [deployment, reconnecting]);

  useEffect(() => {
    if (!pendingSubmission || !status) return;
    const resolved = reconcileSubmission(pendingSubmission, status.bootstrap.deployment, Date.now());
    if (resolved.outcome === "unknown") return;
    const timer = window.setTimeout(() => {
      setPendingSubmission(null);
      setNotice(resolved.outcome === "accepted"
        ? t("Update submission reconciled: the PPU accepted transaction {id}. Its record is authoritative.", { id: resolved.transactionId ?? "" })
        : "Update submission reconciled: the PPU never accepted it. Nothing was installed; you may start Update again.");
    }, 0);
    return () => window.clearTimeout(timer);
  }, [pendingSubmission, status, t]);

  const inventory = authenticatedIdentity ? bootstrap?.inventory ?? null : null;
  const plan = platformCapability === "unsupported" ? fleetRegisterPlan(entry.lifecycle, fleet, t) : registerPlan({
    lifecycle: entry.lifecycle,
    paired: Boolean(pairing?.paired),
    deviceAuthenticated: authenticatedIdentity,
    inventory,
    recoveryRequired,
    deploymentInFlight,
  }, t);
  const statusKnown = status !== null || platformCapability === "unsupported";
  const registerOpen = registerNeedsOperator(entry.lifecycle, plan, statusKnown);
  const registerState = registerOpen || statusKnown ? plan.next : "registered";
  const connectivity = connectivityState(fleet);
  const health = healthState(fleet, t);
  const storage = storageWarning(fleet);

  async function register() {
    if (busy !== null || !alias) return;
    if (plan.next === "enroll") {
      await enroll({ entry: "button", step: buttonEnrollment === "idle" ? "start" : "claim" });
      return;
    }
    if (plan.next !== "register") return;
    setBusy("register");
    setError(null);
    setNotice(null);
    try {
      // The Manager re-validates live readiness, identity and compatibility.
      await setManagerPpuLifecycle(alias, "commissioned");
      setNotice("PPU registered for managed programming operations. No reinstall was performed.");
      await onRegistryChanged?.();
    } catch (reason) {
      setError(reason instanceof Error ? t("Register refused: {reason}", { reason: t(reason.message) }) : "Register refused");
    } finally {
      setBusy(null);
    }
  }

  async function enroll(request: Parameters<typeof enrollManagerPpuBootstrap>[1]) {
    if (!canEnroll) return;
    setBusy("pair");
    setError(null);
    setNotice(null);
    try {
      const result = await enrollManagerPpuBootstrap(alias, request);
      if (result.state === "AWAITING_BUTTON") {
        setButtonEnrollment("awaiting");
        setNotice("Press and hold the PPU enrollment button for 3 seconds, then select Register — Complete Enrollment.");
        return;
      }
      setButtonEnrollment("idle");
      setEngineeringTicket("");
      setNotice(result.controller_mode === "RECOVERY_ONLY"
        ? t("Enrolled (generation {generation}) in RECOVERY_ONLY: {blockers}. Complete recovery before normal writes.", { generation: result.controller_generation ?? "", blockers: (result.recovery_blockers ?? []).join(", ") })
        : t("This Control Station now controls the PPU (generation {generation}). No token is needed for normal use.", { generation: result.controller_generation ?? "" }));
      await refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "PPU enrollment failed");
    } finally {
      setBusy(null);
    }
  }

  async function deploy() {
    if (!canDeploy || !kit) return;
    setBusy("deploy");
    setError(null);
    setNotice(null);
    setUploadProgress(0);
    try {
      // One package for normal use. The browser digest binds every chunk and
      // the commit; a producer sidecar, when supplied, is still checked.
      const wholeDigest = await sha256Hex(await kit.arrayBuffer());
      const expected = sidecar ? parseSha256Sidecar(await sidecar.text(), kit.name) : wholeDigest;
      if (wholeDigest !== expected) throw new Error("Selected PPU Platform Release package SHA-256 does not match its sidecar");

      const force = forceDeployment;
      const created = await createManagerPpuBootstrapUpload(alias, kit.size, expected, force);
      let offset = 0;
      while (offset < kit.size) {
        const bytes = new Uint8Array(await kit.slice(offset, Math.min(offset + CHUNK_BYTES, kit.size)).arrayBuffer());
        const chunkDigest = await sha256Hex(bytes);
        await appendManagerPpuBootstrapChunk(alias, created.upload.upload_id, offset, bytesToBase64(bytes), chunkDigest);
        offset += bytes.byteLength;
        setUploadProgress(Math.round((offset / kit.size) * 100));
      }
      await commitManagerPpuBootstrapUpload(alias, created.upload.upload_id);
      let receipt;
      try {
        receipt = await startManagerPpuBootstrapDeployment(alias, {
          upload_id: created.upload.upload_id,
          ...(firstInstall ? { ppu_id: ppuId.trim(), facility_id: facilityId.trim(),
            display_name: displayName.trim() } : {}),
          ...(force ? { force: true as const } : {}),
        });
      } catch (reason) {
        // The PPU may have accepted it: reconcile from its record, never resend.
        setPendingSubmission({ uploadId: created.upload.upload_id, failedAtMs: Date.now() });
        throw new Error(t("Update submission outcome UNKNOWN ({reason}). Observing the PPU transaction record; do not resubmit.", { reason: reason instanceof Error ? reason.message : t("no response") }));
      }
      setLastDeployment(receipt.deployment);
      setNotice("PPU Platform Release update accepted by Bootstrap. Observe the deployment status for the final outcome.");
      await refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "PPU Platform Release update failed");
    } finally {
      setUploadProgress(null);
      setBusy(null);
    }
  }

  async function admitBundle() {
    if (!canAdmitBundle || !bundleFile) return;
    setBusy("bundle");
    setError(null);
    setNotice(null);
    setUploadProgress(0);
    try {
      // Browser may send data to Manager/BFF, but NEVER receives PPU token.
      // Admission is strictly non-executing and NOT an install permission.
      const digest = await sha256Hex(await bundleFile.arrayBuffer());
      const created = await createManagerPpuBootstrapUpload(alias, bundleFile.size, digest);
      let offset = 0;
      while (offset < bundleFile.size) {
        const bytes = new Uint8Array(await bundleFile.slice(
          offset, Math.min(offset + CHUNK_BYTES, bundleFile.size),
        ).arrayBuffer());
        await appendManagerPpuBootstrapChunk(
          alias, created.upload.upload_id, offset, bytesToBase64(bytes),
          await sha256Hex(bytes),
        );
        offset += bytes.byteLength;
        setUploadProgress(Math.round((offset / bundleFile.size) * 100));
      }
      await commitManagerPpuBootstrapUpload(alias, created.upload.upload_id);
      const receipt = await admitManagerPpuBundle(alias, created.upload.upload_id, digest);
      setAdmitted({
        uploadId: created.upload.upload_id,
        archiveSha256: digest,
        admissionTransactionId: receipt.deployment.transaction_id,
      });
      setNotice(t("Bundle admitted only (not installed/activated). Transaction: {id}", { id: receipt.deployment.transaction_id }));
      await refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Bundle Admission failed");
    } finally {
      setUploadProgress(null);
      setBusy(null);
    }
  }

  async function installBundle(fpgaLoad: boolean) {
    if (!canInstallBundle || !admitted) return;
    setBusy("b3");
    setError(null);
    setNotice(null);
    try {
      const receipt = await installManagerPpuBundle(alias, admitted, fpgaLoad);
      setAdmitted(null);
      setNotice(fpgaLoad
        ? t("Install and FPGA load queued. Transaction: {id}", { id: receipt.deployment.transaction_id })
        : t("Install queued (no FPGA load). Transaction: {id}", { id: receipt.deployment.transaction_id }));
      await refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Bundle install failed");
    } finally {
      setBusy(null);
    }
  }

  async function clearRecovery() {
    if (busy !== null || !interruptedInstall || reconcileCandidate !== interruptedInstall) return;
    setBusy("reconcile");
    setReconcileCandidate(null);
    setError(null);
    setNotice(null);
    try {
      await endInterruptedBundleInstall(alias, interruptedInstall);
      setAwaitingSelfTest(interruptedInstall);
      setNotice("The interrupted installation was ended as failed; it had changed nothing. The PPU checks itself before it returns to IDLE. Nothing was installed again and no Job was sent.");
    } catch (reason) {
      const text = reason instanceof Error ? reason.message : t("no response");
      // Only an answer below 500 says that the request was refused.
      setError(reason instanceof BootstrapApiError && reason.status < 500
        ? t("RECOVERY was not cleared. This request changed nothing. Reason: {reason}", { reason: text })
        : t("The answer was lost ({reason}). The request is not sent again; the PPU status below is read again and decides.", { reason: text }));
    } finally {
      await refresh();
      setBusy(null);
    }
  }

  const registerSection = (
      <details className="ppuPlatformSection ppuPlatformAdvanced" open={registerOpen}>
        <summary>
          {t("Register")}
          <span className="ppuPlatformStatusPill" data-tone={registerState === "registered" ? "success" : registerState === "blocked" ? "danger" : "warning"}>
            {t(registerState === "registered" ? "Registered" : registerState === "blocked" ? "Not Ready" : "Action Required")}
          </span>
        </summary>
        <p className="ppuPlatformSectionNote">{t("Verifies device identity by physical-presence enrollment, then readiness and compatibility, then registers the PPU with the Manager. A ready PPU is never reinstalled.")}</p>
        <ol className="ppuPlatformSummaryGrid" aria-label="Register steps">
          {plan.steps.map(step => (
            <li key={step.key} className="ppuPlatformMetric" data-state={step.state}>
              <strong>{t(step.label)}: {t(step.state === "done" ? "Done" : step.state === "blocked" ? "Blocked" : "Pending")}</strong>
              <span>{t(step.detail)}</span>
            </li>
          ))}
        </ol>
        <p className="ppuPlatformSectionNote" role="status">{t(plan.reason)}</p>
        <button className="operatorButton" data-variant="primary" type="button"
          disabled={busy !== null || (!status && platformCapability !== "unsupported") || (plan.next === "register" && !registryMutable) || plan.next === "blocked" || plan.next === "registered" || (plan.next === "enroll" && !canEnroll)}
          onClick={() => void register()}>
          {t(busy === "register" || busy === "pair" ? "Registering..."
            : plan.next === "enroll" ? (buttonEnrollment === "idle" ? "Register — Start PPU Button Enrollment" : "Register — Complete Enrollment")
              : "Register")}
        </button>
      </details>
  );

  return (
    <>
    <section className="ppuSiteCard" aria-label="Selected PPU">
      <header className="ppuSiteCardHeader">
        <div><small>{t("SELECTED PPU")}</small><h3>{alias}</h3></div>
        {platformCapability === "supported" && <span className="ppuPlatformSectionNote">{t("Last checked: {time}", { time: checkedAt ?? "—" })}</span>}
      </header>
      <dl className="ppuRegistrationIdentityGrid">
        <div><dt>PPU ID</dt><dd>{fleet?.identity.ppu_id ?? t("Awaiting probe")}</dd></div>
        <div><dt>{t("Display Name")}</dt><dd>{fleet?.identity.display_name ?? "—"}</dd></div>
        <div><dt>{t("Facility")}</dt><dd>{fleet?.identity.facility_id ?? "—"}</dd></div>
        <div><dt>{t("Class")}</dt><dd>{t(fleet?.ppu_class === "mock" ? "Mock (simulated, not production)" : fleet?.ppu_class === "physical" ? "Physical" : "Unknown")}</dd></div>
        {platformCapability === "supported" && <>
          <div><dt>{t("Platform Release")}</dt><dd>{t(platformReleaseIdentity(status))}</dd></div>
          <div><dt>Runtime</dt><dd>{t(stateLabel(runtime?.state))}{runtime?.product_version ? ` · ${runtime.product_version}` : ""}</dd></div>
          <div><dt>Bootstrap</dt><dd>{bootstrap?.bootstrap.version ?? t("Unavailable")}</dd></div>
          <div><dt>{t("Maintenance Authorization")}</dt><dd>{t(pairing?.paired && pairing.device_match ? "Paired"
            : pairing?.authentication === "UNAVAILABLE" ? "Authenticated status unavailable" : status ? "Required" : "Unknown")}</dd></div>
          <div><dt>{t("Operation State")}</dt><dd data-operation-state={operationState ?? undefined}>{operationState ?? t("Unknown")}{bootstrap?.operation?.reason ? ` (${bootstrap.operation.reason})` : ""}</dd></div>
        </>}
      </dl>
      {/* The table above names the states; here only the reason of a state that is not normal. */}
      {connectivity.tone !== "healthy" ? <p className="ppuRegistryMessage warning" role="status">{t(connectivity.reason)}</p>
        : interruptedInstall ? <p className="ppuRegistryMessage warning" role="status">{t("A Bundle installation was interrupted. See Interrupted Bundle Installation below.")}</p>
        // The Fleet still tells RECOVERY for a while: Force Deployment is not the next step here.
        : awaitingSelfTest !== null && operationState === "RECOVERY"
          ? <p className="ppuRegistryMessage warning" role="status">{t("The PPU checks itself now. Wait until it is IDLE; a Force Deployment is not needed for this.")}</p>
          : health.tone !== "healthy" && <p className="ppuRegistryMessage warning" role="status">{t(health.reason)}</p>}
      {storage && <p className={`ppuRegistryMessage ${storage.tone === "danger" ? "error" : "warning"}`} role={storage.tone === "danger" ? "alert" : "status"}>{t(storage.reason)}</p>}
    </section>

    <section className="ppuSiteCard ppuPlatformCard" aria-label="PPU Platform Release">
      {platformCapability !== "supported" ? (
        <>
        <section className="ppuPlatformCapabilityBoundary" aria-label="Platform maintenance capability">
          <div>
            <small>{t("CAPABILITY")}</small>
            <h3>{t("Platform Maintenance")}</h3>
            <p>
              {t(platformCapability === "unsupported"
                ? "This PPU profile does not expose the Bootstrap / Platform maintenance route. It can still be registered for programming on its live Fleet state."
                : "Checking whether the selected PPU exposes the Bootstrap / Platform maintenance route.")}
            </p>
          </div>
          <span className="ppuPlatformStatusPill">{t(platformCapability === "unsupported" ? "Not Supported" : "Checking")}</span>
        </section>
        {platformCapability === "unsupported" && registerSection}
        </>
      ) : (
        <>
      {statusError && (
        <div className="ppuPlatformAlert" data-tone="warning" role="status">
          <strong>{t("Reconnecting — current Platform status unavailable")}</strong>
          <span>{t(statusError)}. {t("Waiting for the authoritative status; do not resubmit an unknown operation.")}</span>
        </div>
      )}
      {error && (
        <div className="ppuPlatformAlert" data-tone="danger" role="alert">
          <strong>{t("Platform operation error")}</strong>
          <span>{t(error)}</span>
        </div>
      )}
      {notice && (
        <div className="ppuPlatformAlert" data-tone="neutral" role="status">
          <strong>{t("Platform workflow updated")}</strong>
          <span>{t(notice)}</span>
        </div>
      )}
      {interruptedInstall && (
        <section className="ppuPlatformSection" aria-labelledby="interrupted-install-heading">
          <header className="ppuPlatformSectionHeader">
            <div>
              <h4 id="interrupted-install-heading">{t("Interrupted Bundle Installation")}</h4>
              <p>{t("The PPU is in RECOVERY because the result of a Bundle installation is not known. The PPU can check its own records and clear this if they prove that the installation changed nothing.")}</p>
            </div>
          </header>
          {reconcileCandidate === interruptedInstall ? (
            <div className="ppuPlatformAlert" data-tone="warning" role="alertdialog" aria-label={t("Try to clear RECOVERY?")}>
              <strong>{t("Try to clear RECOVERY?")}</strong>
              <span>{t("The Bundle is not installed again and no Job is sent again. The interrupted installation is recorded as failed. If the PPU cannot prove that nothing was changed, it stays in RECOVERY.")}</span>
              <div className="ppuSiteCardHeaderActions">
                <button className="operatorButton" data-variant="primary" type="button" disabled={busy !== null} onClick={() => void clearRecovery()}>{t("Confirm: Try to Clear RECOVERY")}</button>
                <button className="operatorButton" type="button" disabled={busy !== null} onClick={() => setReconcileCandidate(null)}>{t("Cancel")}</button>
              </div>
            </div>
          ) : (
            <button className="operatorButton" type="button" disabled={busy !== null} onClick={() => setReconcileCandidate(interruptedInstall)}>
              {t(busy === "reconcile" ? "Checking the PPU records..." : "Try to Clear RECOVERY")}
            </button>
          )}
        </section>
      )}
      {registerSection}

      <section className="ppuPlatformSection ppuPlatformRuntimeDeployment" aria-labelledby="platform-runtime-deployment-heading">
        <header className="ppuPlatformSectionHeader">
          <div>
            <small>{t("PRIMARY OPERATION")}</small>
            <h4 id="platform-runtime-deployment-heading">{t("Update")}</h4>
            <p>{t("One PPU Release package installs, updates or repairs the Platform. Identical components are reused; only differing or damaged ones change.")}</p>
          </div>
        </header>
        {(operationState === "PROGRAMMING" || operationState === "DEPLOYMENT" || operationState === "BOOTING") && <p className="ppuRegistryMessage warning" role="status">{t("Platform Release update waits until this PPU is IDLE.")}</p>}
        {forceDeployment && <p className="ppuRegistryMessage error" role="alert">{t("PPU is in RECOVERY. Update performs an explicit Force Deployment: the same verified installer repairs the Runtime even if it is absent or broken. Seals, unresolved outcomes and hardware safety are never cleared by it.")}</p>}
        <div className="ppuPlatformDeploymentForm">
          <label className="operatorField ppuPlatformFileField">
            <span>{t("PPU Release Package")} (plasma-z2-ps-kit-*.tar.gz)</span>
            <input type="file" disabled={busy !== null} onChange={event => setKit(event.target.files?.[0] ?? null)} />
          </label>
          {firstInstall && <><label className="operatorField">
            <span>PPU ID</span>
            <input value={ppuId} disabled={busy !== null} onChange={event => setPpuId(event.target.value)} />
          </label>
          <label className="operatorField">
            <span>{t("Facility ID")}</span>
            <input value={facilityId} disabled={busy !== null} onChange={event => setFacilityId(event.target.value)} />
          </label>
          <label className="operatorField ppuPlatformDisplayNameField">
            <span>{t("Display Name")}</span>
            <input value={displayName} disabled={busy !== null} onChange={event => setDisplayName(event.target.value)} />
          </label></>}
          <button className="operatorButton ppuPlatformDeployButton" data-variant="primary" type="button" disabled={!canDeploy} onClick={() => void deploy()}>
            {busy === "deploy" ? `${t("Updating")}${uploadProgress == null ? "" : ` ${uploadProgress}%`}` : t(forceDeployment ? "Force Deployment" : "Update")}
          </button>
        </div>
        {status && !(pairing?.paired && pairing.device_match) && <p className="ppuRegistryMessage warning" role="status">{t("Update needs a paired PPU. Start with Register.")}</p>}
        {firstInstall && <p className="ppuPlatformSectionNote">{t("First install: PPU ID, Facility ID and Display Name are required and are written to the PPU.")}</p>}
        {pendingSubmission && <p className="ppuRegistryMessage warning" role="status">{t("Submission outcome UNKNOWN for upload {id}. Update stays blocked until the PPU deployment record resolves it.", { id: pendingSubmission.uploadId })}</p>}
        <p className="ppuPlatformSectionNote">
          {t("Accepted is not Successful: the PPU transaction record below is authoritative. The current update authority deploys the verified PS Kit through the installed Bootstrap, including its release-owned control plane, and preserves existing rollback/recovery gates. Programming Logic, including FPGA bitstreams and ICPN-selected Python logic, is a separate lifecycle.")}
        </p>
      </section>

      <section className="ppuPlatformDeploymentStatus" aria-label="Platform deployment status" data-tone={deploymentTone}>
        <div>
          <small>{t("PLATFORM DEPLOYMENT")}</small>
          <strong>{t(reconnecting ? "Reconnecting" : status && !deployment ? "No deployment transaction" : stateLabel(deployment?.state))}</strong>
          {reconnecting && observedDeployment && <span>{t("Last observed: {state} (not current)", { state: t(stateLabel(observedDeployment.state)) })}</span>}
        </div>
        {observedDeployment && (
          <details className="ppuTransactionDetails">
            <summary>{t("Transaction details")}</summary>
            <span className="ppuPlatformMonoValue">{observedDeployment.transaction_id}</span>
          </details>
        )}
        {b3FpgaLoad?.requested === true && (
          <div>
            <small>{t("FPGA LOAD")}</small>
            <span className="ppuPlatformMonoValue">
              {String(b3FpgaLoad.result)} · {String(b3FpgaLoad.fpga_image_id)} · {String(b3FpgaLoad.identity)}
            </span>
          </div>
        )}
        {b3Result?.runtime_site_readmission === "REQUIRED" && (
          <p className="ppuRegistryMessage">{t("Runtime Site re-admission is required after the FPGA reload.")}</p>
        )}
        {observedDeployment?.error_code && <p className="ppuRegistryMessage error">{observedDeployment.error_code}</p>}
        {observedDeployment?.error && <p className="ppuRegistryMessage error">{observedDeployment.error}</p>}
      </section>
        </>
      )}
    </section>

    {children}

    {platformCapability === "supported" && (
    <section className="ppuSiteCard ppuPlatformCard" aria-label="PPU maintenance details">
      <details className="ppuPlatformSection ppuPlatformAdvanced">
        <summary>{t("Component Inventory")}</summary>
      <section className="ppuPlatformSection" aria-labelledby="platform-inventory-heading">
        <header className="ppuPlatformSectionHeader">
          <div>
            <small>{t("OBSERVATION")}</small>
            <h4 id="platform-inventory-heading">{t("Platform Inventory")}</h4>
            <p>{t("Installed, Integrity, Running, Active and Qualified are separate claims. Qualification is never inferred from installation.")}</p>
          </div>
        </header>
        <dl className="ppuPlatformSummaryGrid">
          <div className="ppuPlatformMetric">
            <dt>{t("Bootstrap State")}</dt>
            <dd>{t(stateLabel(bootstrap?.bootstrap.state))}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>{t("Runtime Commit")}</dt>
            <dd className="ppuPlatformMonoValue">{runtime?.git_sha ?? "—"}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>{t("Device ID")}</dt>
            <dd className="ppuPlatformMonoValue">{bootstrap?.identity.device_id ?? t("Unavailable")}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>{t("Hardware Profile")}</dt>
            <dd>{t(hardwareTarget ? "Authenticated device declaration" : "Not verified")}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>{t("Board")}</dt>
            <dd>{hardwareTarget?.board ?? t("Unknown")}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>{t("FPGA Part")}</dt>
            <dd>{hardwareTarget?.fpga_part ?? t("Unknown")}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>{t("Package Target")}</dt>
            <dd>{hardwareTarget?.platform ?? t("Unknown")}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>{t("Hardware Revision")}</dt>
            <dd>{(authenticatedIdentity ? bootstrap?.identity.hardware_revision : null) ?? t("Unknown")}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>{t("Installed Runtime Target")}</dt>
            <dd>{runtime?.target ?? t("Unknown")}</dd>
          </div>
        </dl>
        <p className="ppuPlatformSectionNote">{t("Hardware Profile is the authenticated device-local target declaration, not a measurement of fitted Site hardware. Installed Runtime identity comes from the release manifest; it does not by itself prove running-service readiness or FPGA qualification.")}</p>
        {!inventory ? (
          <p className="ppuPlatformSectionNote">{t("Inventory is shown only for a MAC-authenticated status of the enrolled PPU.")}</p>
        ) : inventory.state === "UNAVAILABLE" ? (
          <p className="ppuRegistryMessage warning">{t("Inventory unavailable: {reason}", { reason: inventory.detail ?? "" })}</p>
        ) : (
          <>
            <div className="ppuTableWrap"><table className="ppuTable" aria-label="Platform component inventory">
              <thead><tr>{["Component", "Version", "Installed", "Integrity", "Running", "Active", "Qualified"].map(name => <th key={name}>{t(name)}</th>)}</tr></thead>
              <tbody>
                {(inventory.components ?? []).map(item => (
                  <tr key={item.id}>
                    <td>{item.id}</td>
                    <td className="ppuPlatformMonoValue">{item.version ?? "—"}</td>
                    <td>{t(item.installed ? "Yes" : "No")}</td>
                    <td>{item.integrity}</td>
                    <td>{typeof item.running === "boolean" ? t(item.running ? "Yes" : "No") : item.running}</td>
                    <td>{item.id === "fpga-image" ? `${t(item.active ? "Yes" : "No")} · ${t("loaded")} ${String(item.loaded ?? "UNKNOWN")}` : t(item.active ? "Yes" : "No")}</td>
                    <td>{item.qualification}</td>
                  </tr>
                ))}
              </tbody>
            </table></div>
            <ul className="ppuPlatformCompatibility" aria-label="Compatibility checks">
              {(inventory.compatibility ?? []).map(item => (
                <li key={item.check}>{item.check}: <strong>{item.result}</strong></li>
              ))}
            </ul>
            <p className="ppuPlatformSectionNote">
              {t("Declared target {target}; observed CPU {cpu}; Sites: design capacity {capacity}, physically installed {installed}.", {
                target: inventory.hardware?.declared.target ? `${inventory.hardware.declared.target.board} / ${inventory.hardware.declared.target.fpga_part}` : t("Unknown"),
                cpu: inventory.hardware?.observed.cpu_architecture ?? t("Unknown"),
                capacity: inventory.hardware?.sites.design_capacity ?? 8,
                installed: String(inventory.hardware?.sites.physically_installed ?? "UNKNOWN"),
              })}
            </p>
          </>
        )}
      </section>
      </details>

      <details className="ppuPlatformSection ppuPlatformAdvanced">
        <summary>{t("Advanced Engineering Diagnostics")}</summary>
        <section className="ppuPlatformSection" aria-label="Update inputs (advanced)">
          <p className="ppuPlatformSectionNote">{t("Optional producer SHA-256 sidecar for Update.")}</p>
          <div className="ppuPlatformDeploymentForm">
          <label className="operatorField ppuPlatformFileField">
            <span>{t("SHA-256 Sidecar")}</span>
            <input type="file" disabled={busy !== null} onChange={event => setSidecar(event.target.files?.[0] ?? null)} />
          </label>
          </div>
        </section>
      <div className="ppuPlatformActionGrid">
        <section className="ppuPlatformSection ppuPlatformMaintenance" aria-labelledby="platform-maintenance-heading">
          <header className="ppuPlatformSectionHeader">
            <div>
              <small>{t("MAINTENANCE")}</small>
              <h4 id="platform-maintenance-heading">{t("Rescue Enrollment")}</h4>
              <p>{t("Pair with a single-use ticket when the PPU button cannot be used. Register pairs with the button.")}</p>
            </div>
          </header>
          <div className="ppuPlatformMaintenanceControls">
            <label className="operatorField">
              <span>{t("Engineering / SD rescue ticket (development)")}</span>
              <input
                type="password"
                autoComplete="off"
                value={engineeringTicket}
                disabled={busy !== null}
                placeholder={t("64-hex ticket from plasma-enroll arm or plasma-enroll.json")}
                onChange={event => setEngineeringTicket(event.target.value)}
              />
            </label>
            <button className="operatorButton" type="button" disabled={!canClaimTicket} onClick={() => void enroll({ entry: "ticket", ticket: engineeringTicket.trim() })}>
              {t("Claim Ticket")}
            </button>
          </div>
          <p className="ppuPlatformSectionNote">{t("Enrollment authorizes Platform maintenance and replaces any previous controller of this PPU. It does not register the PPU for managed programming operations.")}</p>
        </section>
      </div>

      <section className="ppuPlatformSection" aria-labelledby="platform-bundle-admission-heading">
        <header className="ppuPlatformSectionHeader">
          <div>
            <small>{t("BUNDLE ADMISSION ONLY")}</small>
            <h4 id="platform-bundle-admission-heading">{t("User Bundle v3")}</h4>
            <p>{t("Upload your own verified Bundle v3 Packages. Admission does not install, execute or load FPGA.")}</p>
          </div>
        </header>
        <div className="ppuPlatformDeploymentForm">
          <label className="operatorField ppuPlatformFileField">
            <span>{t("Bundle v3 ZIP (max 32 MiB)")}</span>
            <input type="file" accept=".zip" disabled={busy !== null}
              onChange={event => setBundleFile(event.target.files?.[0] ?? null)} />
          </label>
          <button className="operatorButton ppuPlatformDeployButton" type="button"
            disabled={!canAdmitBundle} onClick={() => void admitBundle()}>
            {busy === "bundle" ? `${t("Admitting")}${uploadProgress == null ? "" : ` ${uploadProgress}%`}` : t("Verify & Admit Bundle (No Install)")}
          </button>
        </div>
        <p className="ppuPlatformSectionNote">{t("Each step is authorized by you as the paired owner for this exact file SHA-256; no per-Bundle pre-approval is needed. Admission produces a Receipt only. Format, integrity, Target, FPGA qualification and device locks are still enforced by the PPU.")}</p>
        <div className="ppuPlatformDeploymentForm">
          <button className="operatorButton" type="button"
            disabled={!canInstallBundle} onClick={() => void installBundle(false)}>
            {t(busy === "b3" ? "Submitting" : "Install Only")}
          </button>
          <button className="operatorButton ppuPlatformDeployButton" type="button"
            disabled={!canInstallBundle} onClick={() => void installBundle(true)}>
            {t(busy === "b3" ? "Submitting" : "Install and Load FPGA")}
          </button>
        </div>
        <p className="ppuPlatformSectionNote">{t("Install and Load FPGA reloads the PL through the PPU's protected Root Entry after Runtime Job quiesce, then makes this Bundle the Active Set only if Identity passes. Sites need re-admission afterwards. No DUT operation.")}</p>
      </section>

      </details>
    </section>
    )}
    </>
  );
}
